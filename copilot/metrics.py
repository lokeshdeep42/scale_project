"""Turnaround and quality metrics for the workbench dashboard (and the pilot success metrics in docs/ROLLOUT.md)."""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict

from .store import Store


def _pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    k = (len(vals) - 1) * p
    f, c = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[f] + (vals[c] - vals[f]) * (k - f)


def compute(store: Store) -> dict:
    c = store.conn()
    claims = [dict(r) for r in c.execute("SELECT claim_id,status,decision,payable,review_status,final_decision,final_payable,submitted_at,decided_at,cost_inr,fraud_json,source FROM claims")]
    ready = [x for x in claims if x["status"] == "ready"]
    proc = [x["decided_at"] - x["submitted_at"] for x in ready if x["decided_at"] and x["submitted_at"]]
    # human review time: first officer action after the copilot proposed a decision
    first_action: dict[str, float] = {}
    for r in c.execute("SELECT claim_id, MIN(ts) ts FROM audit WHERE action IN ('officer_approved','officer_overridden') GROUP BY claim_id"):
        first_action[r["claim_id"]] = r["ts"]
    review = [first_action[x["claim_id"]] - x["decided_at"] for x in ready if x["claim_id"] in first_action and x["decided_at"]]
    end_to_end = [first_action[x["claim_id"]] - x["submitted_at"] for x in ready if x["claim_id"] in first_action and x["submitted_at"]]
    by_decision = Counter(x["decision"] for x in ready)
    by_review = Counter(x["review_status"] for x in ready)
    reviewed = [x for x in ready if x["review_status"] in ("approved", "overridden")]
    overridden = [x for x in ready if x["review_status"] == "overridden"]
    flags: Counter = Counter()
    import json
    for x in ready:
        for f in (json.loads(x["fraud_json"]).get("flags", []) if x["fraud_json"] else []):
            flags[f["flag"]] += 1
    steps = defaultdict(list)
    for r in c.execute("SELECT step, ms FROM steps WHERE status='ok'"):
        steps[r["step"]].append(r["ms"])
    pushes = [dict(r) for r in c.execute("SELECT status, reconciled FROM core_pushes")]
    # straight-through = proposed decision accepted by the officer without a change
    stp = len([x for x in reviewed if x["review_status"] == "approved"])
    return {
        "claims_total": len(claims),
        "by_status": dict(Counter(x["status"] for x in claims)),
        "by_decision": dict(by_decision),
        "by_review_status": dict(by_review),
        "pending_officer_review": by_review.get("pending", 0),
        "processing_seconds": {"median": _pct(proc, .5), "p90": _pct(proc, .9), "n": len(proc)},
        "officer_review_seconds": {"median": _pct(review, .5), "p90": _pct(review, .9), "n": len(review)},
        "end_to_end_seconds": {"median": _pct(end_to_end, .5), "p90": _pct(end_to_end, .9), "n": len(end_to_end)},
        "override_rate": (len(overridden) / len(reviewed)) if reviewed else None,
        "accept_rate": (stp / len(reviewed)) if reviewed else None,
        "fraud_flag_counts": dict(flags),
        "cost_inr_per_claim": statistics.mean([x["cost_inr"] or 0 for x in ready]) if ready else None,
        "step_latency_ms": {k: {"mean": statistics.mean(v), "p90": _pct(v, .9), "n": len(v)} for k, v in steps.items()},
        "core_pushes": {"submitted": len([p for p in pushes if p["status"] == "submitted"]),
                        "failed": len([p for p in pushes if p["status"] == "failed"]),
                        "reconciled_matched": len([p for p in pushes if p["reconciled"] == "matched"]),
                        "reconciled_mismatch": len([p for p in pushes if p["reconciled"] == "mismatch"])},
        "baseline_turnaround_days": 4,
    }
