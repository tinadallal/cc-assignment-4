#!/usr/bin/env python3
"""Read the tickets container directly with your az login (Cosmos DB data role), for evidence.

    COSMOS_ENDPOINT=... python3 tools/db.py status            # counts by ai_status
    COSMOS_ENDPOINT=... python3 tools/db.py item c-0008 T-00001
    COSMOS_ENDPOINT=... python3 tools/db.py sql "SELECT ..."  [partition]
"""
import json
import sys

sys.path.insert(0, ".")
from pipeline import store  # noqa: E402

cmd = sys.argv[1]
if cmd == "status":
    rows, ru = store.query("SELECT c.ai_status AS s, c.aiAttempts AS a, c.aiTries AS t FROM c", [], limit=10000)
    out = {}
    for r in rows:
        out.setdefault(r["s"], {"tickets": 0, "attempts>1": 0, "retried_by_timer": 0})
        out[r["s"]]["tickets"] += 1
        out[r["s"]]["attempts>1"] += (r.get("a") or 0) > 1
        out[r["s"]]["retried_by_timer"] += (r.get("t") or 0) > 1
    print(json.dumps(out, indent=2))
elif cmd == "item":
    item, ru = store.get(sys.argv[2], sys.argv[3])
    print(json.dumps({k: v for k, v in (item or {}).items() if not k.startswith("_") or k == "_ts"}, indent=2))
    print(f"(point read: {ru:.2f} RU)")
elif cmd == "sql":
    rows, ru = store.query(sys.argv[2], [], partition=(sys.argv[3] if len(sys.argv) > 3 else None), limit=10000)
    print(json.dumps(rows, indent=2))
    print(f"({len(rows)} rows, {ru:.2f} RU on the last page, "
          f"{'single-partition' if len(sys.argv) > 3 else 'cross-partition'})")
