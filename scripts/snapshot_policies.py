"""Snapshot GetPolicy for every policy in the sample pack into evals/fixtures/policies.json.

Lets the evals run offline and reproducibly (the live sandbox is slow and sessions expire).  Uses the production
CoreClient, so it doubles as a live exercise of session handling and retries.

    CORE_USER=sandbox CORE_PASSWORD=... python scripts/snapshot_policies.py <pack_dir>
"""
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from copilot.config import get_settings  # noqa: E402
from copilot.core_soap import CoreClient  # noqa: E402

pack = Path(sys.argv[1])
s = get_settings()
idx = json.loads((pack / "claims_index.json").read_text(encoding="utf-8"))
out_path = Path(__file__).resolve().parent.parent / "evals" / "fixtures" / "policies.json"
out = json.loads(out_path.read_text()) if out_path.exists() else {}
todo = [c["policy_number"] for c in idx if c["policy_number"] not in out]
clients = [CoreClient(s.core_url, s.core_user, s.core_password, http_auth=(s.core_user, s.core_password), timeout=s.core_timeout_s) for _ in range(4)]
lock = threading.Lock()


def work(i_pn):
    i, pn = i_pn
    c = clients[i % len(clients)]
    rec = c.get_policy(pn).to_dict()
    with lock:
        out[pn] = rec
        out_path.write_text(json.dumps(out, indent=1, sort_keys=True))
    print(pn, rec["plan"], rec["member_name"], flush=True)


t = time.time()
with ThreadPoolExecutor(4) as ex:
    list(ex.map(work, list(enumerate(todo))))
print(f"{len(todo)} policies in {time.time() - t:.0f}s; metrics: {[c.metrics for c in clients]}")
