#!/usr/bin/env python3
"""Kartz — coordinates for every store, once, and the national index.

Nominatim (OpenStreetMap), one request per second, results cached for good in
geocache.json (committed back to the repo by the workflow) — so a store is looked
up once in its life, not every day. Within a run there is a time budget: what is
not done today gets the city centre (g="c") and is refined on the next runs.

  out/stores.json + geocache.json  →  out/index.json + geocache.json
"""
import json, math, os, re, sys, time, hashlib
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
CACHE_F = os.path.join(HERE, "geocache.json")
BUDGET = float(os.environ.get("GEO_BUDGET", "1500"))         # שניות לבקשות חדשות בהרצה אחת
URL = "https://nominatim.openstreetmap.org/search"
UA = {"User-Agent": "Kartz-collector/0.1 (supermarket price map experiment)", "Accept-Language": "he"}
IL_BOX = (29.4, 33.4, 34.2, 35.95)                            # lat min/max, lng min/max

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


def nominatim(params):
    """One polite request (≥1.1s apart). None when out of budget or nothing found."""
    if time.time() - t_start > BUDGET:
        return None
    wait = 1.1 - (time.time() - last[0])
    if wait > 0:
        time.sleep(wait)
    last[0] = time.time()
    calls[0] += 1
    try:
        r = requests.get(URL, params=dict(params, format="jsonv2", limit=1, countrycodes="il"), headers=UA, timeout=20)
        if r.status_code == 429:
            time.sleep(30)
            return None
        rows = r.json() if r.status_code == 200 else []
    except Exception:
        return None
    if not rows:
        return []
    lat, lng = float(rows[0]["lat"]), float(rows[0]["lon"])
    return [lat, lng] if in_israel(lat, lng) else []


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


def clean_addr(a):
    a = re.sub(r"\s+", " ", a or "").strip(" ,.-")
    a = re.sub(r"^(רח'|רחוב|שד'|שדרות)\s*", "", a)
    return a


def store_point(s, cpt):
    addr = clean_addr(s.get("a"))
    sig = hashlib.sha1(f"{addr}|{s.get('city','')}".encode()).hexdigest()[:10]
    k = "s:" + s["id"]
    hit = cache.get(k)
    if hit and hit.get("sig") == sig:
        return hit
    if not addr or not s.get("city"):
        return None
    p = nominatim({"q": f"{addr}, {s['city']}"})
    if p is None:
        return None
    # תוצאה שרחוקה מהעיר עצמה היא כנראה רחוב באותו שם בעיר אחרת
    if p and cpt and km(p, cpt) > 15:
        p = []
    cache[k] = {"sig": sig, "p": p}
    return cache[k]


def main():
    stores = json.load(open(os.path.join(OUT, "stores.json"), encoding="utf-8"))
    run = json.load(open(os.path.join(OUT, "run.json"), encoding="utf-8"))
    cities = sorted({s["city"] for s in stores if s["city"]})
    cpts = {c: city_point(c) for c in cities}
    exact = approx = none = 0
    out = []
    for s in stores:
        cpt = cpts.get(s["city"])
        hit = store_point(s, cpt)
        if hit and hit.get("p"):
            lat, lng, g = hit["p"][0], hit["p"][1], "a"; exact += 1
        elif cpt:
            lat, lng, g = cpt[0], cpt[1], "c"; approx += 1
        else:
            lat = lng = g = None; none += 1
        out.append({"id": s["id"], "c": s["c"], "n": s["n"], "city": s["city"], "a": s["a"],
                    "lat": round(lat, 5) if lat else None, "lng": round(lng, 5) if lng else None,
                    "g": g, "k": s["k"], "i": s["i"], "t": s["t"]})
    city_list = []
    for c in cities:
        n = sum(1 for s in out if s["city"] == c)
        if cpts.get(c):
            city_list.append({"n": c, "lat": round(cpts[c][0], 4), "lng": round(cpts[c][1], 4), "s": n})
    chains = {r["chain"]: {"heb": r["heb"], "kind": r["kind"], "n": r["with_prices"]} for r in run["chains"] if r["ok"]}
    index = {"v": 1, "generated": run["generated"], "chains": chains, "stores": out, "cities": city_list}
    json.dump(index, open(os.path.join(OUT, "index.json"), "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    json.dump(cache, open(CACHE_F, "w", encoding="utf-8"), ensure_ascii=False, indent=0, sort_keys=True)
    print(f"geocode: {len(out)} stores — address {exact}, city centre {approx}, none {none}; "
          f"{len(cities)} cities; {calls[0]} Nominatim calls in {time.time() - t_start:.0f}s")


if __name__ == "__main__":
    main()
