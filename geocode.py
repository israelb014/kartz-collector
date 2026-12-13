#!/usr/bin/env python3
"""Kartz — coordinates for every store, once, and the national index.

Nominatim (OpenStreetMap), one request per second, results cached for good in
geocache.json (committed back to the repo by the workflow) — so a store is looked
up once in its life, not every day. Within a run there is a time budget: what is
not done today gets the city centre and is refined on the next runs.

How a store is located (v2), best first:
  p  the shop itself in OSM: the city's supermarkets / convenience / fuel / pharmacies,
     matched by chain name (+ street or branch name when the chain has several there)
  h  house-level address match (structured street + number, then free text)
  u  community fix (3 users reporting from the same spot, see fixes.py)
  a  v1 address match (kept as is)
  r  street-level only (the street, not the house) — approximate
  c  city centre — approximate
  f  found without a known city — approximate
Approximate stores get "approx": true in the index (reports allowed within 3 km).

  out/stores.json + geocache.json  →  out/index.json + geocache.json
"""
import json, math, os, re, sys, time, hashlib
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.environ.get("KARTZ_OUT") or os.path.join(HERE, "out")
CACHE_F = os.path.join(HERE, "geocache.json")
BUDGET = float(os.environ.get("GEO_BUDGET", "1500"))         # שניות לבקשות חדשות בהרצה אחת
URL = "https://nominatim.openstreetmap.org/search"
UA = {"User-Agent": "Kartz-collector/0.2 (supermarket price map experiment)", "Accept-Language": "he"}
IL_BOX = (29.4, 33.4, 34.2, 35.95)                            # lat min/max, lng min/max
V = 2                                                         # גרסת שיטת האיתור — תוצאה ישנה (v1) שלא נמצאה מנוסה שוב
EXACT = {"p", "h", "u", "a"}

# שמות הרשת כפי שהם מופיעים ב-OSM (שם החנות / המותג). כולל את התחנות שבהן יושבות חנויות הנוחות.
NAMES = {
    "shufersal": ["שופרסל", "shufersal"], "ramilevi": ["רמי לוי", "rami levy", "rami levi"],
    "yohananof": ["יוחננוף", "yochananof", "yohananof"], "osherad": ["אושר עד", "osher ad"],
    "tivtaam": ["טיב טעם", "tiv taam"], "doralon": ["דור אלון", "dor alon", "אלונית", "alonit", "am:pm", "am-pm", "am pm", "ampm"],
    "yellow": ["יילו", "ילו", "yellow", "פז", "paz"], "goodpharm": ["גוד פארם", "good pharm", "goodpharm"],
    "supersapir": ["סופר ספיר", "נטו", "neto"], "citymarket": ["סיטי מרקט", "city market"],
    "maayan2000": ["מעיין 2000", "מעיין אלפיים", "maayan"], "freshmarket": ["פרש מרקט", "fresh market", "freshmarket"],
    "kingstore": ["קינג סטור", "king store"], "zolvebegadol": ["זול ובגדול", "zol vebegadol"],
    "superyuda": ["סופר יודה", "super yuda"], "shukhair": ["שוק העיר"], "shefa": ["שפע ברכת השם", "שפע"],
    "bareket": ["סופר ברקת", "ברקת"], "keshet": ["קשת טעמים", "keshet"], "ktshivuk": ["קשת שיווק"],
    "salachd": ["סאלח דבאח", "salah dabah"], "politzer": ["פוליצר", "politzer"], "stopmarket": ["סטופ מרקט", "stop market"],
}
CATS = {"super": ["supermarket", "convenience"], "convenience": ["convenience", "fuel"], "pharm": ["chemist", "pharmacy"]}

cache = json.load(open(CACHE_F, encoding="utf-8")) if os.path.exists(CACHE_F) else {}
t_start = time.time()
last = [0.0]
calls = [0]


def km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def in_israel(lat, lng):
    return IL_BOX[0] <= lat <= IL_BOX[1] and IL_BOX[2] <= lng <= IL_BOX[3]


def over_budget():
    return time.time() - t_start > BUDGET


def nominatim_rows(params, limit=1):
    """One polite request (≥1.1s apart). None when out of budget / failed, else a list of rows in Israel."""
    if over_budget():
        return None
    wait = 1.1 - (time.time() - last[0])
    if wait > 0:
        time.sleep(wait)
    last[0] = time.time()
    calls[0] += 1
    try:
        r = requests.get(URL, params=dict(params, format="jsonv2", limit=limit, countrycodes="il", addressdetails=1, extratags=1),
                         headers=UA, timeout=30)
        if r.status_code == 429:
            time.sleep(30)
            return None
        rows = r.json() if r.status_code == 200 else None
    except Exception:
        return None
    if rows is None:
        return None
    return [x for x in rows if in_israel(float(x["lat"]), float(x["lon"]))]


def nominatim(params):
    rows = nominatim_rows(params)
    if rows is None:
        return None
    return [float(rows[0]["lat"]), float(rows[0]["lon"])] if rows else []


def city_point(city):
    if not city:
        return None
    k = "city:" + city
    if k in cache:
        return cache[k] or None
    q = city.replace(" - ", "-")
    p = nominatim({"city": q})
    if p is None:
        return None                       # לא בתקציב — ננסה בהרצה הבאה
    if not p:
        p = nominatim({"q": city}) or []
    cache[k] = p
    return p or None


# ---------- ניקוי כתובות ----------
NOISE = [
    r"\bסניף\b", r"\bקומ[הת]\s*\S+", r"\bק\.\s*\S+", r"\bק'\s*\S+", r"\bמפלס\s*\S+",
    r"מרכז\s+מסחרי", r"\bמ\.\s?מסחרי", r"\bמרכז\s+קניות", r"\bמרכז\s+ה?מסחר\S*", r"\bמתחם\s+\S+",
    r"\bקניון\s+\S+(\s+\S+)?", r"\bקריון\b", r"\bהקניון\b", r"\bבית\s+קנית\S*",
    r"\bת\.?ד\.?\s*\d+", r"\bד\.?נ\.?\s*\S+", r"\bunknown\b", r"\(.*?\)", r"\bכניסה\s+\S+", r"\bחנות\s*\d+",
]


# חלקי כתובת שלא מצביעים על נקודה (כביש בין-עירוני, צומת, קיבוץ כמילה בודדת)
GENERIC = r"\bכביש\b|\bצומת\b|\bמחלף\b|\bק\.?מ\b|^(קיבוץ|מושב|כפר|מרכז|שכונה|שכ|יישוב|ישוב|מועצה.*)$|אזורית"


def clean_addr(a, city=""):
    a = re.sub(r"\s+", " ", a or "").strip(" ,.-")
    for rx in NOISE:
        a = re.sub(rx, " ", a)
    if city:
        for c in {city, city.replace(" - ", "-"), city.split(" - ")[0], city.split("-")[0]}:
            if len(c) > 2:
                a = a.replace(c, " ")
    a = re.sub(r"(^|[\s,])(רחוב:|רחוב|רח'|רח\.|רח)\s+", r"\1", a)
    a = re.sub(r"([א-ת])(\d)", r"\1 \2", a)
    a = re.sub(r"(^|[\s,])שד'\s*", r"\1שדרות ", a)
    a = re.sub(r"\s+", " ", a).strip(" ,.-")
    return a


def addr_parts(a):
    """(street, number) candidates from a cleaned address: '7 דרך הערבה' / 'הרצל 91, ...' / 'X פינת Y'."""
    out = []
    for part in re.split(r",|\bפינת\b|\bפ\.\s|\bליד\b|\bמול\b|\bלפני\b|\bאחרי\b|\bבכניסה\b|/|;", a):
        part = re.sub(r"\s+", " ", part).strip(" .-")
        if len(part) < 3 or not re.search(r"[א-תA-Za-z]", part) or re.search(GENERIC, part):
            continue
        m = re.match(r"^(\d+)[א-ת]?\s+(.+)$", part) or None
        if m:
            out.append((m.group(2).strip(), m.group(1)))
            continue
        m = re.match(r"^(.+?)\s+(\d+)[א-ת]?(\s.*)?$", part)
        if m and re.search(r"[א-תA-Za-z]{2}", m.group(1)):
            out.append((m.group(1).strip(), m.group(2)))
            continue
        out.append((part, None))
    seen, res = set(), []
    for s, n in out:
        if (s, n) not in seen:
            seen.add((s, n)); res.append((s, n))
    return res[:3]


def norm(s):
    return re.sub(r"[\"'׳״`.,\-()]", " ", (s or "").lower()).replace("  ", " ").strip()


def has_name(txt, chain):
    t = " " + norm(txt) + " "
    return any((" " + norm(n) + " ") in t or (len(n) > 4 and norm(n) in t) for n in NAMES.get(chain, []))


def row_kind(x):
    """'shop' for a POI, 'house' for a building/house, 'road' for a street, else None."""
    cat, typ, at = x.get("category"), x.get("type"), x.get("addresstype")
    if cat in ("shop", "amenity") or typ in ("fuel", "supermarket", "convenience", "chemist", "pharmacy"):
        return "shop"
    if cat == "building" or at in ("building", "house") or (x.get("address") or {}).get("house_number"):
        return "house"
    if cat == "highway" or at == "road":
        return "road"
    return None


# ---------- החנויות של העיר ב-OSM ----------
def city_pois(city, cat, cpt):
    k = f"poi:{city}:{cat}"
    if k in cache:
        return cache[k]
    rows = nominatim_rows({"q": f"{cat} in {city.replace(' - ', '-')}"}, limit=50)
    if rows is None:
        return None
    pois = []
    for x in rows:
        p = [float(x["lat"]), float(x["lon"])]
        if cpt and km(p, cpt) > 15:
            continue
        ad = x.get("address") or {}
        et = x.get("extratags") or {}
        pois.append({"p": [round(p[0], 6), round(p[1], 6)], "n": x.get("name") or "", "b": et.get("brand") or et.get("operator") or "",
                     "r": ad.get("road") or "", "h": ad.get("house_number") or ""})
    cache[k] = pois
    return pois


def branch_words(s, chain):
    """Words of the branch name that are not the chain or the city — 'BE שבעת הכוכבים אילת' → {'שבעת','הכוכבים'}."""
    t = norm(s["n"])
    for n in NAMES.get(chain, []):
        t = t.replace(norm(n), " ")
    for c in (s.get("city") or "").replace("-", " ").split():
        t = t.replace(norm(c), " ")
    stop = {"דיל", "אקספרס", "שלי", "be", "יש", "סופר", "מרקט", "am", "pm", "זכיין", "ת", "נטו", "החדש", "חדש", "סניף", "מתחם", "צומת"}
    return {w for w in t.split() if len(w) > 2 and w not in stop and not w.isdigit()}


def match_poi(s, pois, chain_count):
    # תחנות גז (LPG) אינן חנויות — לא מתאימים אליהן
    cands = [p for p in pois if has_name(p["n"] + " " + p["b"], s["c"]) and not re.search(r"lpg|גפ\"?מ|\bגז\b", p["n"], re.I)]
    if not cands:
        return None
    # עדיפות: אותו רחוב
    streets = {norm(st) for st, _ in addr_parts(clean_addr(s.get("a"), s.get("city")))}
    by_street = [p for p in cands if p["r"] and any(st and (st in norm(p["r"]) or norm(p["r"]) in st) for st in streets)]
    if len(by_street) == 1:
        return by_street[0]["p"]
    bw = branch_words(s, s["c"])
    by_name = [p for p in cands if bw and any(w in norm(p["n"]) for w in bw)]
    if len(by_name) == 1:
        return by_name[0]["p"]
    if len(cands) == 1 and chain_count == 1:
        return cands[0]["p"]
    return None


# ---------- סניף ----------
def sig_of(s):
    # אותה חתימה כמו ב-v1 (ניקוי מינימלי), כדי שתוצאות קיימות לא יאבדו — משתנה רק כשהכתובת עצמה משתנה
    a = re.sub(r"\s+", " ", s.get("a") or "").strip(" ,.-")
    a = re.sub(r"^(רח'|רחוב|שד'|שדרות)\s*", "", a)
    return hashlib.sha1(f"{a}|{s.get('city','')}".encode()).hexdigest()[:10]


def store_point(s, cpt, pois_by_cat, chain_count):
    """{'p': [lat,lng] or [], 'g': code, 'v': V} — cached. None = out of budget, try next run."""
    sig = sig_of(s)
    k = "s:" + s["id"]
    hit = cache.get(k)
    if hit and hit.get("sig") == sig:
        g = hit.get("g") or ("a" if hit.get("p") else None)
        if g in EXACT or hit.get("v") == V:
            return dict(hit, g=g)
    city = s.get("city") or ""
    addr = clean_addr(s.get("a"), city)
    parts = addr_parts(addr)
    road = None

    def ok(p):
        return p and (not cpt or km(p, cpt) <= 15)

    def done(p, g):
        cache[k] = {"sig": sig, "p": [round(p[0], 6), round(p[1], 6)] if p else [], "g": g if p else None, "v": V}
        return cache[k]

    # 1. החנות עצמה מתוך רשימת החנויות של העיר
    for cat in CATS.get(s.get("k") or "super", ["supermarket"]):
        pois = pois_by_cat.get(cat)
        if pois:
            p = match_poi(s, pois, chain_count)
            if ok(p):
                return done(p, "p")
    if city:
        # 2. שם הרשת בעיר (חיפוש מובנה של שם מקום)
        heb = NAMES.get(s["c"], [None])[0]
        if heb:
            rows = nominatim_rows({"amenity": heb, "city": city.replace(" - ", "-")}, limit=3)
            if rows is None:
                return None
            shops = [x for x in rows if row_kind(x) == "shop" and has_name((x.get("name") or "") + " " + (x.get("display_name") or ""), s["c"])
                     and ok([float(x["lat"]), float(x["lon"])])]
            if len(shops) == 1 and chain_count == 1:
                return done([float(shops[0]["lat"]), float(shops[0]["lon"])], "p")
        # 3. כתובת: רחוב + מספר (מובנה, ואז טקסט חופשי), ואז רחוב בלבד
        for street, num in parts:
            if not num:
                continue
            for params in ({"street": f"{num} {street}", "city": city.replace(" - ", "-")}, {"q": f"{street} {num}, {city}"}):
                rows = nominatim_rows(params, limit=1)
                if rows is None:
                    return None
                for x in rows:
                    p = [float(x["lat"]), float(x["lon"])]
                    if not ok(p):
                        continue
                    kind = row_kind(x)
                    if kind in ("house", "shop"):
                        return done(p, "h")
                    if kind == "road" and not road:
                        road = p
                if road:
                    break
            if road:
                break
        if not road:
            for street, _ in parts[:2]:
                rows = nominatim_rows({"street": street, "city": city.replace(" - ", "-")}, limit=1)
                if rows is None:
                    return None
                if rows and ok([float(rows[0]["lat"]), float(rows[0]["lon"])]):
                    road = [float(rows[0]["lat"]), float(rows[0]["lon"])]
                    break
        if road:
            return done(road, "r")
        return done(None, None)
    # 4. בלי עיר ידועה: טקסט חופשי של הכתובת / שם הסניף — רק כמיקום משוער
    for q in ([f"{st} {n}" if n else st for st, n in parts[:1]] + [s["n"]]):
        if not q or len(q) < 3:
            continue
        rows = nominatim_rows({"q": q}, limit=1)
        if rows is None:
            return None
        if rows:
            x = rows[0]
            if row_kind(x) == "shop" and has_name((x.get("name") or "") + " " + (x.get("display_name") or ""), s["c"]):
                return done([float(x["lat"]), float(x["lon"])], "p")
            if row_kind(x) in ("house", "shop", "road"):
                return done([float(x["lat"]), float(x["lon"])], "f")
    return done(None, None)


def main():
    stores = json.load(open(os.path.join(OUT, "stores.json"), encoding="utf-8"))
    run = json.load(open(os.path.join(OUT, "run.json"), encoding="utf-8"))
    cities = sorted({s["city"] for s in stores if s["city"]})
    cpts = {c: city_point(c) for c in cities}
    chain_city = {}
    for s in stores:
        chain_city[(s["c"], s["city"])] = chain_city.get((s["c"], s["city"]), 0) + 1

    # סדר: קודם הסניפים שעוד לא נוסו בשיטה הנוכחית, עיר אחרי עיר (כדי לנצל את רשימות החנויות של העיר)
    def needs(s):
        h = cache.get("s:" + s["id"])
        return not (h and h.get("sig") == sig_of(s) and ((h.get("g") or ("a" if h.get("p") else None)) in EXACT or h.get("v") == V))
    pending_cities = {s["city"] for s in stores if needs(s) and s["city"]}
    pois = {}
    for c in sorted(pending_cities):
        kinds = {s.get("k") or "super" for s in stores if s["city"] == c and needs(s)}
        for cat in sorted({cat for k in kinds for cat in CATS.get(k, [])}):
            r = city_pois(c, cat, cpts.get(c))
            if r is not None:
                pois[(c, cat)] = r

    stats = {}
    out = []
    for s in sorted(stores, key=lambda s: (s["city"] or "~", s["id"])):
        cpt = cpts.get(s["city"])
        hit = store_point(s, cpt, {cat: pois.get((s["city"], cat)) for cat in ("supermarket", "convenience", "fuel", "chemist", "pharmacy")},
                          chain_city.get((s["c"], s["city"]), 0))
        fix = cache.get("u:" + s["id"])
        if fix:
            lat, lng, g = fix["p"][0], fix["p"][1], "u"
        elif hit and hit.get("p"):
            lat, lng, g = hit["p"][0], hit["p"][1], hit.get("g") or "a"
        elif cpt:
            lat, lng, g = cpt[0], cpt[1], "c"
        else:
            lat = lng = g = None
        stats[g] = stats.get(g, 0) + 1
        e = {"id": s["id"], "c": s["c"], "n": s["n"], "city": s["city"], "a": s["a"],
             "lat": round(lat, 5) if lat else None, "lng": round(lng, 5) if lng else None,
             "g": g, "k": s["k"], "i": s["i"], "t": s["t"]}
        if g not in EXACT and lat:
            # משוער: הכללים מתירים דיווח עד 3 ק"מ ממרכז העיר (clat/clng). בלי עיר — מהנקודה המשוערת עצמה.
            c0 = cpt or [lat, lng]
            e.update(approx=True, clat=round(c0[0], 4), clng=round(c0[1], 4))
        out.append(e)
    city_list = []
    for c in cities:
        n = sum(1 for s in out if s["city"] == c)
        if cpts.get(c):
            city_list.append({"n": c, "lat": round(cpts[c][0], 4), "lng": round(cpts[c][1], 4), "s": n})
    chains = {r["chain"]: {"heb": r["heb"], "kind": r["kind"], "n": r["with_prices"]} for r in run["chains"] if r["ok"]}
    index = {"v": 2, "generated": run["generated"], "chains": chains, "stores": out, "cities": city_list}
    json.dump(index, open(os.path.join(OUT, "index.json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    json.dump(cache, open(CACHE_F, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
    exact = sum(v for k, v in stats.items() if k in EXACT)
    print(f"geocode: {len(out)} stores — exact {exact}, approx {len(out) - exact - stats.get(None, 0)}, none {stats.get(None, 0)} "
          f"{json.dumps(stats, ensure_ascii=False)}; {len(cities)} cities; {calls[0]} Nominatim calls in {time.time() - t_start:.0f}s")
    json.dump({"stats": stats, "exact": exact, "calls": calls[0]}, open(os.path.join(OUT, "geo.json"), "w"))


if __name__ == "__main__":
    main()
