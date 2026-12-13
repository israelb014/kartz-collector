#!/usr/bin/env python3
"""Kartz — store locations in Firestore (project kartz-il-3534), both ways.

  python fixes.py pull   community fixes (stores/{key} with fixed=true) → geocache.json "u:<id>"
                         — run before geocode.py, so the index uses the fixed location
  python fixes.py push   out/index.json → stores/{key} {lat, lng, approx, clat, clng}
                         — what the Security Rules check a report's distance against

No Google credentials: the collector signs in anonymously (like the app) and proves it is
the collector with KARTZ_INGEST_KEY, written once to ingest/{uid}. The rules hold only the
SHA-256 of that key, and nobody can read ingest/. A store fixed by the community is never
overwritten (the rules refuse it too).
"""
import json, os, sys, time
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("KARTZ_OUT") or os.path.join(HERE, "out")
CACHE_F = os.path.join(HERE, "geocache.json")
PROJECT = os.environ.get("KARTZ_FB_PROJECT", "kartz-il-3534")
API_KEY = os.environ.get("KARTZ_FB_API_KEY", "AIzaSyCnQKofAoxxmRiZCGnngFCn46LLDEOhihA")   # מפתח Web ציבורי
FS = os.environ.get("KARTZ_FS_URL", "https://firestore.googleapis.com/v1")
AUTH = os.environ.get("KARTZ_AUTH_URL", "https://identitytoolkit.googleapis.com/v1")
DOCS = f"projects/{PROJECT}/databases/(default)/documents"


def sign_in():
    r = requests.post(f"{AUTH}/accounts:signUp?key={API_KEY}", json={"returnSecureToken": True}, timeout=30)
    r.raise_for_status()
    j = r.json()
    return j["idToken"], j["localId"]


def H(tok):
    return {"Authorization": f"Bearer {tok}"}


def val(v):
    if "doubleValue" in v: return float(v["doubleValue"])
    if "integerValue" in v: return int(v["integerValue"])
    if "booleanValue" in v: return v["booleanValue"]
    if "stringValue" in v: return v["stringValue"]
    return None


def fields(d):
    return {k: val(v) for k, v in (d.get("fields") or {}).items()}


def enc(v):
    if isinstance(v, bool): return {"booleanValue": v}
    if isinstance(v, (int, float)): return {"doubleValue": float(v)}
    return {"stringValue": str(v)}


def list_stores(tok):
    out, page = {}, None
    while True:
        p = {"pageSize": 1000}
        if page: p["pageToken"] = page
        r = requests.get(f"{FS}/{DOCS}/stores", headers=H(tok), params=p, timeout=60)
        r.raise_for_status()
        j = r.json()
        for d in j.get("documents", []):
            out[d["name"].rsplit("/", 1)[1]] = fields(d)
        page = j.get("nextPageToken")
        if not page:
            return out


def to_id(key):          # chain_sid → chain-sid (כמו באינדקס)
    c, s = key.split("_", 1)
    return f"{c}-{s}"


def pull():
    tok, _ = sign_in()
    docs = list_stores(tok)
    cache = json.load(open(CACHE_F, encoding="utf-8")) if os.path.exists(CACHE_F) else {}
    n = 0
    for key, d in docs.items():
        if d.get("fixed") is True and d.get("lat") is not None:
            cache["u:" + to_id(key)] = {"p": [round(d["lat"], 6), round(d["lng"], 6)]}
            n += 1
    json.dump(cache, open(CACHE_F, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
    print(f"fixes pull: {len(docs)} store docs, {n} fixed by the community")
    json.dump({"docs": len(docs), "fixed": n}, open(os.path.join(OUT, "fixes.json"), "w"))


def push():
    key = os.environ["KARTZ_INGEST_KEY"].strip()
    tok, uid = sign_in()
    r = requests.patch(f"{FS}/{DOCS}/ingest/{uid}", headers=H(tok), json={"fields": {"k": {"stringValue": key}}}, timeout=30)
    if r.status_code != 200:
        sys.exit(f"ingest key refused: {r.status_code} {r.text[:200]}")
    idx = json.load(open(os.path.join(OUT, "index.json"), encoding="utf-8"))
    have = list_stores(tok)
    writes, skipped_fixed = [], 0
    for s in idx["stores"]:
        if s.get("lat") is None:
            continue
        k = s["id"].replace("-", "_", 1)
        cur = have.get(k)
        if cur and cur.get("fixed") is True:
            skipped_fixed += 1
            continue
        want = {"lat": s["lat"], "lng": s["lng"], "approx": bool(s.get("approx")),
                "clat": s.get("clat", s["lat"]), "clng": s.get("clng", s["lng"])}
        if cur and all(cur.get(f) == want[f] for f in want) and set(cur) == set(want):
            continue
        writes.append({"update": {"name": f"{DOCS}/stores/{k}", "fields": {f: enc(v) for f, v in want.items()}}})
    done = 0
    for i in range(0, len(writes), 400):
        r = requests.post(f"{FS}/{DOCS}:commit", headers=H(tok), json={"writes": writes[i:i + 400]}, timeout=120)
        if r.status_code != 200:
            sys.exit(f"commit failed at {i}: {r.status_code} {r.text[:300]}")
        done += len(writes[i:i + 400])
        time.sleep(0.5)
    print(f"fixes push: {len(idx['stores'])} stores, {done} written, {skipped_fixed} kept (community fix)")


if __name__ == "__main__":
    {"pull": pull, "push": push}[sys.argv[1] if len(sys.argv) > 1 else "pull"]()
