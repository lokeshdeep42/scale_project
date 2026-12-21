"""Build data/seed_fingerprints.json from an eval run's database.

Seeds the cross-claim duplicate memory with the bills of the sample pack so that a *new* claim re-using one of those bills is
caught from the very first request.  Only the first occurrence of a bill is seeded (a claim that was itself flagged as a
duplicate is skipped), so the original claim is never flagged against its own copy.

    python scripts/build_seed.py var/evals/eval.db
"""
import json
import sqlite3
import sys
from pathlib import Path

db = sqlite3.connect(sys.argv[1])
db.row_factory = sqlite3.Row
dup_claims = set()
for r in db.execute("SELECT claim_id, fraud_json FROM claims"):
    fj = json.loads(r["fraud_json"] or "{}")
    if any(f["flag"] == "duplicate_bill" for f in fj.get("flags", [])):
        dup_claims.add(r["claim_id"])
rows = []
for r in db.execute("SELECT claim_id, kind, key, meta FROM fingerprints WHERE kind IN ('bill_no','bill_content') ORDER BY id"):
    if r["claim_id"] in dup_claims:
        continue
    rows.append({"claim_id": r["claim_id"], "kind": r["kind"], "key": r["key"], "meta": json.loads(r["meta"])})
out = Path(__file__).resolve().parent.parent / "data" / "seed_fingerprints.json"
out.write_text(json.dumps(rows, indent=0), encoding="utf-8")
print(f"{len(rows)} fingerprints from {len({r['claim_id'] for r in rows})} claims; skipped duplicate claims: {sorted(dup_claims)}")
