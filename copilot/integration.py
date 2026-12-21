"""Push decisions to the core system and reconcile status.

Outbox pattern:
  1. compute a deterministic ``RequestId`` from (claim, decision, payable, decision-version) and persist a push row
     *before* any network call;
  2. call SubmitClaimDecision (core de-duplicates on RequestId, so a retry after an ambiguous timeout is safe);
  3. record ReferenceNumber/Status, or the error for the next retry;
  4. ``reconcile`` asks the core (GetClaimStatus) what it holds and compares it with what we decided.

If an officer later overrides the decision, the decision-version increments -> a *new* RequestId -> the core receives a
fresh, intentional submission instead of silently returning the stale first result.
"""
from __future__ import annotations

import logging
from typing import Any

from .core_soap import DECISION_MAP, CoreClient, CoreError, make_request_id
from .store import Store

log = logging.getLogger("copilot.integration")


def _remarks(claim: dict, decision: str, payable: int) -> str:
    res = claim.get("result") or {}
    reasons = "; ".join(res.get("reasons", []))[:300]
    clauses = ",".join(res.get("clauses", []))
    flags = ",".join(res.get("fraud_flags", []))
    who = f"officer {claim['reviewer']}" if claim.get("review_status") in ("approved", "overridden") and claim.get("reviewer") else "copilot"
    return f"[{who}] {decision.upper()} INR {payable}. {reasons} | clauses {clauses}" + (f" | flags {flags}" if flags else "")


def current_decision(claim: dict) -> tuple[str, int, int]:
    """(decision, payable, version): the officer's final decision wins over the copilot's proposal."""
    if claim.get("final_decision"):
        return claim["final_decision"], int(claim["final_payable"] or 0), claim.get("version") or 1
    return claim["decision"], int(claim["payable"] or 0), 1


def push_decision(store: Store, core: CoreClient, claim_id: str, *, actor: str = "system") -> dict[str, Any]:
    claim = store.get_claim(claim_id)
    if not claim or claim["status"] != "ready":
        raise ValueError(f"claim {claim_id} is not ready to push")
    decision, payable, version = current_decision(claim)
    rid = make_request_id(claim_id, decision, payable, version)
    existing = store.get_push(rid)
    if existing and existing["status"] == "submitted":
        return {"request_id": rid, "status": "submitted", "reference": existing["reference"], "idempotent_replay": True}
    remarks = _remarks(claim, decision, payable)
    store.upsert_push(rid, claim_id=claim_id, decision=decision, payable=payable, remarks=remarks, status="pending")
    store.audit(claim_id, actor, "system" if actor == "system" else "officer", "core_push_attempt",
                {"request_id": rid, "decision": decision, "payable": payable})
    try:
        res = core.submit_decision(claim_id, decision, payable, remarks, rid)
    except CoreError as e:
        store.upsert_push(rid, status="failed", last_error=f"{e.code}: {e.message}", attempts=(existing or {}).get("attempts", 0) + 1)
        store.audit(claim_id, "system", "system", "core_push_failed", {"request_id": rid, "error": f"{e.code}: {e.message}"})
        raise
    store.upsert_push(rid, status="submitted", reference=res.reference_number, last_error=None,
                      attempts=(existing or {}).get("attempts", 0) + 1, core_status=res.status)
    store.audit(claim_id, "system", "system", "core_push_ok", {"request_id": rid, "reference": res.reference_number, "core_status": res.status})
    return {"request_id": rid, "status": "submitted", "reference": res.reference_number, "core_status": res.status, "idempotent_replay": False}


def reconcile(store: Store, core: CoreClient, claim_id: str) -> dict[str, Any]:
    """Compare what the core holds with our final decision."""
    claim = store.get_claim(claim_id)
    if not claim or claim["status"] != "ready":
        raise ValueError(f"claim {claim_id} is not ready")
    decision, payable, version = current_decision(claim)
    rid = make_request_id(claim_id, decision, payable, version)
    push = store.get_push(rid)
    remote = core.get_claim_status(claim_id)
    problems = []
    if not push or push["status"] != "submitted":
        problems.append("decision not yet accepted by the core")
    else:
        if push["reference"] and remote["reference_number"] and push["reference"] != remote["reference_number"]:
            problems.append(f"reference differs (ours {push['reference']}, core {remote['reference_number']})")
        if remote["payable_amount"] is not None and abs(float(remote["payable_amount"]) - payable) > 0.5:
            problems.append(f"payable differs (ours {payable}, core {remote['payable_amount']:g})")
    verdict = "matched" if not problems else "mismatch"
    if push:
        store.upsert_push(rid, reconciled=verdict, core_status=remote["status"], core_payable=remote["payable_amount"])
    store.audit(claim_id, "system", "system", "core_reconciled", {"verdict": verdict, "problems": problems, "remote": remote, "request_id": rid})
    return {"verdict": verdict, "problems": problems, "remote": remote, "request_id": rid, "decision": DECISION_MAP[decision], "payable": payable}


def retry_failed_pushes(store: Store, core: CoreClient) -> list[dict]:
    """Sweep: re-attempt pushes that failed (e.g. core was down).  Safe to run on a schedule - RequestId makes it idempotent."""
    out = []
    for p in store.pushes():
        if p["status"] in ("failed", "pending"):
            try:
                out.append(push_decision(store, core, p["claim_id"]))
            except Exception as e:
                out.append({"claim_id": p["claim_id"], "error": str(e)})
    return out
