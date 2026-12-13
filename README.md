# Kartz collector

איסוף יומי של מחירי הסופרמרקטים בכל הארץ, מתוך הקבצים שהרשתות מפרסמות לפי חוק
שקיפות המחירים (התשע"ה-2014). הנתונים מוגשים לאפליקציה הניסיונית **Kartz**.

- `collect.py` — לכל רשת: קובץ הסניפים, ו-PriceFull העדכני של כל סניף → קובץ דחוס לסניף (מחירים עדכניים בלבד) + קטלוג שמות לרשת.
- `geocode.py` — קואורדינטות לכל סניף מ-Nominatim (בקשה אחת בשנייה), נשמרות לתמיד ב-`geocache.json`.
- `upload.py` — העלאה ל-Worker של Kartz ב-Cloudflare (D1).
- `probe.py` + `candidates.json` — בדיקת חיווט הפורטל של כל רשת מול הקבצים שלה. `chains.json` = מה שאומת.
- `pricelib.py` — שכבת ה-fetch/parse (Cerberus, Bina, שופרסל, עמודי אינדקס, Nibit).

רשת שחוסמת את שרתי GitHub או שלא מפרסמת קבצים — מדלגים עליה, לא עוקפים. היא מופיעה בסיכום של כל הרצה.
ההרצה הלילית לא רצה בשבת ובחגים.

## The first full run (2026-12-13, GitHub Actions, run 49095337031)
- **23 of 28 chains, 1,530 stores with prices** (out of 1,723 stores in the chains' store files).
- Collection took 13 minutes, the first geocoding run took 30 minutes (1,630 Nominatim requests), and upload took 40 seconds. The whole run took 44 minutes.
  From now on, geocoding only covers new stores, so a nightly run should take about 15 minutes.
- Locations: 818 stores by address, 649 at the city centre, and 63 with no location (no city could be resolved from the file). Stores without a location are not shown on the map.
- Storage: 1,555 files, 47.6 MB in Cloudflare D1.

### Chains that are blocked from GitHub servers (skipped, not bypassed)
| Chain | Portal | What happens from GitHub Actions |
|---|---|---|
| Super-Pharm | prices.super-pharm.co.il | HTTP 247 (blocks the request; works from a home connection) |
| Carrefour | prices.carrefour.co.il | Connection timeout |
| Victory, Mahsanei HaShuk, H. Cohen | laibcatalog.co.il (Nibit) | Connection timeout |

### Chains that do not publish or were not reachable in the check (from `probe.json`)
Hazi Hinam, Cofix, Wolt Market, Quik, Meshmat, Yesh Hesed, Netiv HaHesed: no file portal was found, or the portal does not respond. See `candidates.json`.

Some stores appear in the store file without a recent price file (for example Fresh Market 46/73, Super Sapir 92/123, Salach Dabach 6/12). They are skipped.
Online and dark stores (online, Wolt, warehouse) are filtered out by name.

## Store locations v2 (2026-12-13)
- `geocode.py` v2 first looks for the shop itself in OSM: a list of the city's supermarkets, convenience stores, gas stations and pharmacies, matched by chain name and then by street or branch name. Next it tries a house-level address (structured search, then free text) after cleaning the address ("סניף", floor, shopping centre, mall). If it only finds a street, it uses the street.
- Approximate (`approx: true` + `clat/clng` = city centre): street level (`r`), city centre (`c`), found without a city (`f`).
- `fixes.py pull|push`: community location fixes from Firestore into the cache, and the index into `stores/` in Firestore (which the Security Rules check report ranges against). It authenticates anonymously, using `KARTZ_INGEST_KEY`.
- Retry run of the 712 approximate stores: 148 became exact (133 the shop itself in OSM, 15 by address), 64 were placed on their street, 33 found without a city. 439 are still at the city centre and 28 have no location. 1,859 Nominatim requests in 34 minutes.
