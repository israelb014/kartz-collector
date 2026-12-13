#!/usr/bin/env python3
"""Kartz — push out/ to the Kartz Worker (→ Cloudflare D1).

  KARTZ_URL=https://kartz.<sub>.workers.dev  KARTZ_INGEST_KEY=…  python upload.py

Every file is PUT with the run's generation id; at the end /ingest/commit deletes
what this run did not write (stores that closed, chains that disappeared) — but
only when the run is healthy, so a bad night never wipes good data.
"""
import gzip, json, os, sys, time
from concurrent.futures import ThreadPoolExecutor
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "out")
URL = os.environ["KARTZ_URL"].rstrip("/")
KEY = os.environ["KARTZ_INGEST_KEY"]
GEN = os.environ.get("GITHUB_RUN_ID") or str(int(time.time()))
S = requests.Session()
S.headers.update({"Authorization": "Bearer " + KEY, "X-Gen": GEN, "Content-Type": "application/octet-stream"})


def put(key, body):
    for attempt in range(5):
        try:
            r = S.put(f"{URL}/ingest/blob/{key}", data=body, timeout=60)
            if r.status_code == 200:
                return len(body)
            err = f"HTTP {r.status_code} {r.text[:120]}"
        except Exception as e:
            err = str(e)[:120]
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"{key}: {err}")


def gz(obj):
    return gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 9, mtime=0)


def main():
    t0 = time.time()
    files = []
    for sub in ("s", "n"):
        d = os.path.join(OUT, sub)
        for f in sorted(os.listdir(d)) if os.path.isdir(d) else []:
            files.append((f"{sub}/{f[:-3]}", os.path.join(d, f)))       # x.json.gz → key x.json
    total, failed = 0, []
    with ThreadPoolExecutor(8) as ex:
        futs = {ex.submit(put, k, open(p, "rb").read()): k for k, p in files}
        for fu, k in futs.items():
            try:
                total += fu.result()
            except Exception as e:
                failed.append(str(e))
    index = json.load(open(os.path.join(OUT, "index.json"), encoding="utf-8"))
    run = json.load(open(os.path.join(OUT, "run.json"), encoding="utf-8"))
    ib = gz(index)
    total += put("index.json", ib)
    meta = {"generated": run["generated"], "collect_sec": run["sec"], "stores": len(index["stores"]),
            "chains": [{k: r.get(k) for k in ("chain", "heb", "kind", "ok", "stores", "with_prices", "items", "errors", "sec", "error")}
                       for r in run["chains"]],
            "skipped": run.get("skipped", [])}
    put("meta.json", gz(meta))
    ok_chains = sum(1 for r in run["chains"] if r["ok"])
    healthy = not failed and ok_chains >= max(1, int(0.7 * len(run["chains"])))
    if healthy:
        r = S.post(f"{URL}/ingest/commit", json={"gen": GEN, "prefixes": ["s/", "n/"]}, timeout=120)
        print("commit:", r.text)
    else:
        print(f"!! not committing deletions (failed uploads={len(failed)}, ok chains={ok_chains})")
    print(f"upload: {len(files) + 2} files, {total / 1e6:.1f} MB compressed, index {len(ib) / 1e3:.0f} KB, "
          f"{time.time() - t0:.0f}s" + (f", {len(failed)} FAILED: {failed[:3]}" if failed else ""))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
