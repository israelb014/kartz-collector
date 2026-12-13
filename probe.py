#!/usr/bin/env python3
"""Kartz: probe every candidate chain wiring nationally.

For each candidate: list price files, read the newest StoresFull, and prove the
chain identity from the file itself (ChainId/ChainName). Writes probe.json:
{chain: {ok, wiring, stores, chain_id, chain_name, price_files, error}}.
Run from where the daily collector will run (GitHub Actions) — some publishers
block data-centre IPs, and that is exactly what we need to know.
"""
import json, sys, time, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
from pricelib import PortalError, make_portal, parse_xml, stores_of, chain_identity, file_ts
from datetime import datetime

C = json.load(open(os.path.join(os.path.dirname(__file__), "candidates.json"), encoding="utf-8"))["chains"]
only = set(sys.argv[1].split(",")) if len(sys.argv) > 1 and sys.argv[1] else None
out = {}
for chain, c in C.items():
    if only and chain not in only:
        continue
    res = {"heb": c["heb"], "ok": False, "tried": []}
    for w in c["try"]:
        t0 = time.time()
        cfg = dict(w, chain=chain, stores={})
        try:
            p = make_portal(cfg)
            prices = p.list_files("price")
            if not prices:
                raise PortalError("0 price files")
            snames = p.list_files("stores")
            if not snames:
                raise PortalError(f"{len(prices)} price files but no stores file")
            ranked = sorted(snames, key=lambda n: (file_ts(n) or datetime.min, n.lower().startswith("storesfull"), n), reverse=True)
            err = None
            for n in ranked[:3]:
                try:
                    root = parse_xml(p.download(n)); st = stores_of(root)
                    if st:
                        cid, cname = chain_identity(root)
                        res.update(ok=True, wiring=w, stores=len(st), chain_id=cid, chain_name=cname,
                                   price_files=len(prices), cities=sorted({s["city"] for s in st if s["city"]})[:8])
                        break
                except Exception as e:
                    err = f"{type(e).__name__}: {str(e)[:120]}"
            if res["ok"]:
                break
            raise PortalError(err or "stores file had 0 stores")
        except Exception as e:
            res["tried"].append({"wiring": w, "error": f"{type(e).__name__}: {str(e)[:160]}", "sec": round(time.time() - t0, 1)})
    out[chain] = res
    print(("OK  " if res["ok"] else "--  ") + f"{chain:14} {c['heb']:14} " +
          (f"stores={res['stores']} files={res['price_files']} id={res['chain_id']} name={res['chain_name']}" if res["ok"]
           else (res["tried"][-1]["error"] if res["tried"] else "")), flush=True)
json.dump(out, open("probe.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
