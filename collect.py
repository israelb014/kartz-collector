#!/usr/bin/env python3
"""Kartz — daily national price collection.

For every chain in chains.json: read its StoresFull, pick the newest PriceFull of
every store, and write
  out/s/<chain>-<store>.json.gz   {"id", "t", "p": [[code, price], ...]}     current prices only
  out/n/<chain>.json.gz           {"<code>": [name, size], ...}               the chain's product names
  out/stores.json                 every store with its metadata (geocode.py adds coordinates)
  out/run.json                    per-chain result + timings
Then (upload.py) everything goes to the Kartz Worker → Cloudflare D1.

A chain that fails (blocked, no files, broken stores file) is recorded and
skipped; the others carry on. Nothing here bypasses a block.

  python collect.py [--chain a,b] [--max-stores N] [--workers 12]
"""
import gzip, json, os, re, sys, time, threading, traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from pricelib import (PortalError, make_portal, parse_xml, items_of, stores_of, chain_identity,
                      file_ts, pick_latest)

OUT = os.path.join(HERE, "out")
LOC = json.load(open(os.path.join(HERE, "localities.json"), encoding="utf-8"))["localities"]
# שמות יישובים, הארוך קודם — כדי ש"תל אביב - יפו" ינצח את "יפו" בחיפוש בתוך כתובת
LOC_NAMES = sorted(set(LOC.values()), key=len, reverse=True)
ALIASES = {"תל אביב": "תל אביב - יפו", "תל-אביב": "תל אביב - יפו", "ת\"א": "תל אביב - יפו", "יפו": "תל אביב - יפו",
           "פתח תקווה": "פתח תקווה", "פתח-תקווה": "פתח תקווה", "פ\"ת": "פתח תקווה", "ראשל\"צ": "ראשון לציון",
           "קרית": "קריית", "ב\"ש": "באר שבע", "באר-שבע": "באר שבע", "ירושליים": "ירושלים", "י-ם": "ירושלים",
           "נצרת עילית": "נוף הגליל", "יהוד": "יהוד-מונוסון", "מודיעין מכבים רעות": "מודיעין-מכבים-רעות", "מודיעין": "מודיעין-מכבים-רעות*", "מודיעין עילית": "מודיעין עילית"}
ONLINE_RX = re.compile(r"אונליין|און.?ליין|אינטרנט|משלוח|online|virtual|וירטואל|מחסן|וולט|wolt", re.I)
lock = threading.Lock()


def log(*a):
    with lock:
        print(*a, flush=True)


def norm_sid(sid):
    sid = str(sid).strip()
    return str(int(sid)) if sid.isdigit() else re.sub(r"[^A-Za-z0-9]", "", sid)


def city_of(store):
    """CBS code → name; else a name field; else the longest locality name found in address/name."""
    c = (store.get("city") or "").strip()
    if c.isdigit():
        name = LOC.get(str(int(c)))
        if name:
            return name
        c = ""
    if c:
        c = re.sub(r"\s+", " ", c)
        if c in ALIASES and not ALIASES[c].endswith("*"):
            return ALIASES[c]
        for n in LOC_NAMES:
            if n == c or n.replace("-", " ") == c.replace("-", " "):
                return n
        return c
    hay = f" {store.get('address','')} {store.get('name','')} "
    for n in LOC_NAMES:
        if len(n) >= 3 and re.search(r"(?<![א-ת])" + re.escape(n) + r"(?![א-ת])", hay):
            return n
    for a, n in ALIASES.items():
        if not n.endswith("*") and re.search(r"(?<![א-ת])" + re.escape(a) + r"(?![א-ת])", hay):
            return n
    return ""


def gz_write(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with open(path, "wb") as f:
        f.write(gzip.compress(data, 9, mtime=0))
    return len(data)


def stores_file(portal, chain):
    names = portal.list_files("stores")
    if not names:
        raise PortalError("no StoresFull file published")
    ranked = sorted(names, key=lambda n: (file_ts(n) or datetime.min, n.lower().startswith("storesfull"), n), reverse=True)
    problems = []
    for n in ranked[:4]:
        try:
            root = parse_xml(portal.download(n))
            st = stores_of(root)
            if st:
                return st, chain_identity(root)
            problems.append(f"{n}: 0 stores")
        except Exception as e:
            problems.append(f"{n}: {type(e).__name__}: {str(e)[:80]}")
    raise PortalError("no usable stores file — " + " | ".join(problems))


def collect_chain(chain, cfg, max_stores=None, store_workers=4):
    t0 = time.time()
    res = {"chain": chain, "heb": cfg["heb"], "kind": cfg.get("kind", "super"), "ok": False,
           "stores": 0, "with_prices": 0, "items": 0, "errors": 0, "sec": 0}
    try:
        portal = make_portal(dict(cfg["wiring"], chain=chain, stores={}))
        raw_stores, (cid, cname) = stores_file(portal, chain)
        res["chain_id"], res["chain_name"] = cid, cname
        stores = {}
        for s in raw_stores:
            key = norm_sid(s["store_id"])
            if not key or key in stores:
                continue
            if ONLINE_RX.search(f"{s['name']} {s['address']}"):
                continue                                   # אונליין/מחסן — לא סניף פיזי
            stores[key] = s
        if max_stores:
            stores = dict(list(stores.items())[:max_stores])
        names = portal.list_files("price")
        if not names:
            raise PortalError("price listing is empty")
        picks = pick_latest(names, portal.pattern("price"), list(stores), cfg["wiring"].get("store_id_pad", 0), chain)
        catalog, counts, meta = {}, {}, []

        def one(key, fname):
            raw = portal.download(fname)
            items = items_of(parse_xml(raw))
            return key, fname, items

        with ThreadPoolExecutor(store_workers) as ex:
            futs = [ex.submit(one, k, f) for k, f in picks.items()]
            for fu in as_completed(futs):
                try:
                    key, fname, items = fu.result()
                except Exception as e:
                    res["errors"] += 1
                    if res["errors"] <= 3:
                        log(f"   ! {chain}: {type(e).__name__}: {str(e)[:120]}")
                    continue
                if not items:
                    continue
                prices = sorted([[i["barcode"], round(i["price"], 2)] for i in items])
                for i in items:
                    code = i["barcode"]
                    size = " ".join(x for x in (i.get("qty", ""), i.get("unit", "")) if x and x not in ("0", "0.00"))
                    if code not in catalog:
                        catalog[code] = [i["name"], size[:24]]
                    counts[code] = counts.get(code, 0) + 1
                ts = file_ts(fname)
                sid = f"{chain}-{key}"
                gz_write(os.path.join(OUT, "s", sid + ".json.gz"),
                         {"id": sid, "t": ts.isoformat() if ts else None, "p": prices})
                s = stores[key]
                meta.append({"id": sid, "c": chain, "n": (s["name"] or "").strip(), "city": city_of(s),
                             "a": (s["address"] or "").strip(), "rawcity": s.get("city", ""),
                             "k": res["kind"], "i": len(prices), "t": ts.isoformat() if ts else None})
        if catalog:
            gz_write(os.path.join(OUT, "n", chain + ".json.gz"), catalog)
        res.update(ok=bool(meta), stores=len(stores), with_prices=len(meta), items=len(catalog))
        if not meta:
            res["error"] = "no store produced prices"
        res["_meta"] = meta
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {str(e)[:300]}"
    res["sec"] = round(time.time() - t0, 1)
    log(("OK " if res["ok"] else "-- ") + f"{chain:13} stores={res['with_prices']}/{res['stores']} "
        f"products={res['items']} errors={res['errors']} {res['sec']}s" + (f"  {res.get('error','')}" if not res["ok"] else ""))
    return res


def main():
    argv = sys.argv[1:]
    only = set(argv[argv.index("--chain") + 1].split(",")) if "--chain" in argv else None
    max_stores = int(argv[argv.index("--max-stores") + 1]) if "--max-stores" in argv else None
    workers = int(argv[argv.index("--workers") + 1]) if "--workers" in argv else 12
    cfg = json.load(open(os.path.join(HERE, "chains.json"), encoding="utf-8"))
    chains = {k: v for k, v in cfg["chains"].items() if not only or k in only}
    os.makedirs(OUT, exist_ok=True)
    t0 = time.time()
    results = []
    # הרשתות הגדולות קודם, כדי שלא יהיו האחרונות שמתחילות
    order = sorted(chains, key=lambda k: -chains[k].get("size_hint", 0))
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(collect_chain, k, chains[k], max_stores): k for k in order}
        for fu in as_completed(futs):
            results.append(fu.result())
    stores = [m for r in results for m in r.pop("_meta", [])]
    stores.sort(key=lambda s: s["id"])
    json.dump(stores, open(os.path.join(OUT, "stores.json"), "w", encoding="utf-8"), ensure_ascii=False)
    run = {"generated": datetime.utcnow().isoformat() + "Z", "sec": round(time.time() - t0, 1),
           "chains": sorted(results, key=lambda r: r["chain"]),
           "skipped": cfg.get("skipped", [])}
    json.dump(run, open(os.path.join(OUT, "run.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    ok = [r for r in results if r["ok"]]
    log(f"\n== {len(ok)}/{len(results)} chains, {len(stores)} stores with prices, {run['sec']}s total")
    unknown = sum(1 for s in stores if not s["city"])
    log(f"== stores without a resolved city: {unknown}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
