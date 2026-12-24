"""Reproducible evaluation.

    python evals/run_evals.py --pack data_raw [--limit N] [--live-core]

Runs every claim of the pack through the *real* pipeline (OCR -> extraction -> core policy -> fraud -> rules), sequentially
and in pack order against one store (so cross-claim duplicate detection behaves as it will in production), then scores the
gold-set claims:

  * field-level F1 (patient_name, admission_date, discharge_date, diagnosis, total_billed)
  * payable-amount error (MAE, median, within INR 1, within 1%)
  * decision accuracy + confusion matrix
  * fraud-flag precision / recall on the gold claims whose gold reason names a planted problem
  * INR cost per claim, latency per pipeline step and end to end

Core policy data comes from evals/fixtures/policies.json (snapshot of the sandbox; refresh with
scripts/snapshot_policies.py) unless --live-core is given.  No LLM is used: results are deterministic.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from copilot.config import Settings  # noqa: E402
from copilot.fixtures import FixtureCore  # noqa: E402
from copilot.pipeline import Pipeline  # noqa: E402
from copilot.store import Store  # noqa: E402
from copilot.textutil import norm  # noqa: E402

FIELDS = ["patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"]
GOLD_FLAG_HINTS = {"total": "total_mismatch", "discharge date before admission": "impossible_dates", "duplicate": "duplicate_bill",
                   "name": "name_age_mismatch", "age": "name_age_mismatch"}


def eq(field: str, got, want) -> bool:
    if got in (None, ""):
        return False
    if field == "total_billed":
        return abs(float(got) - float(want)) < 0.5
    return norm(str(got)) == norm(str(want))


def pct(vals, p):
    vals = sorted(vals)
    if not vals:
        return None
    k = (len(vals) - 1) * p
    f, c = int(k), min(int(k) + 1, len(vals) - 1)
    return vals[f] + (vals[c] - vals[f]) * (k - f)


def hook_type(res: dict) -> str:
    """claim_type as the eval hook reports it (inpatient | daycare)."""
    if not res:
        return "-"
    return "daycare" if res.get("claim_type") == "daycare" else "inpatient"


def expected_flags(reason: str) -> set[str]:
    r = reason.lower()
    out = set()
    if "bill total does not match" in r:
        out.add("total_mismatch")
    if "date before admission" in r:
        out.add("impossible_dates")
    if "duplicate" in r:
        out.add("duplicate_bill")
    if "name" in r and "mismatch" in r:
        out.add("name_age_mismatch")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pack", required=True)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--out", default=str(ROOT / "evals" / "out"))
    ap.add_argument("--cache", default=str(ROOT / "var" / "evals"), help="persistent data dir (OCR cache, page images)")
    ap.add_argument("--live-core", action="store_true")
    ap.add_argument("--overlay", default=None, help="policy overlay json (change request)")
    ap.add_argument("--tag", default="baseline")
    a = ap.parse_args()

    pack = Path(a.pack)
    idx = json.loads((pack / "claims_index.json").read_text(encoding="utf-8"))
    gold = {g["claim_id"]: g for g in json.loads((ROOT / "evals" / "gold" / "gold_set_20.json").read_text(encoding="utf-8"))}
    extra_gold = ROOT / "evals" / "gold" / "gold_cr.json"      # change-request gold (added with the CR)
    if extra_gold.exists():
        gold.update({g["claim_id"]: g for g in json.loads(extra_gold.read_text(encoding="utf-8"))})
    if a.limit:
        idx = idx[: a.limit]

    out = Path(a.out) / a.tag
    out.mkdir(parents=True, exist_ok=True)
    # persistent data dir: OCR results + page images are cached across runs (OCR is the slow, deterministic part);
    # the database is recreated every run so results never depend on a previous run.
    s = Settings(data_dir=Path(a.cache), policy_overlay=Path(a.overlay) if a.overlay else ROOT / "data" / "policy_overlay.json")
    s.ensure_dirs()
    for f in s.data_dir.glob("eval.db*"):
        f.unlink()
    store = Store(s.data_dir / "eval.db")
    if a.live_core:
        from copilot.core_soap import CoreClient
        core = CoreClient(s.core_url, s.core_user, s.core_password, http_auth=(s.core_user, s.core_password))
    else:
        core = FixtureCore(ROOT / "evals" / "fixtures" / "policies.json")
    pipe = Pipeline(s, store, core)

    rows = []
    t_all = time.time()
    for c in idx:
        cid = c["claim_id"]
        files = [(f, (pack / "claims" / cid / f).read_bytes()) for f in c["files"]]
        t0 = time.perf_counter()
        # "network" (hospital in Starr's network) is sent by the hook with every claim; the original pack has none -> True
        pipe.submit(cid, c["policy_number"], files, source="eval", network=c.get("network", True), enqueue=False)
        pipe.process(cid)
        wall = time.perf_counter() - t0
        rec = store.get_claim(cid)
        res = rec.get("result") or {}
        steps = store.steps(cid)
        # OCR results are cached across runs; replace the (near-zero) cache-hit time with the OCR time recorded when the page was
        # actually processed, so latency and end-to-end figures describe a cold run
        ocr_s = pipe._ocr_seconds.get(cid, 0.0)
        for st in steps:
            if st["step"] == "ingest_ocr":
                wall += ocr_s - st["ms"] / 1000.0
                st["ms"] = ocr_s * 1000.0
        rows.append({"claim_id": cid, "status": rec["status"], "wall_s": wall, "result": res, "steps": steps, "error": rec.get("error")})
        g = gold.get(cid)
        tag = ""
        if g and res:
            tag = "OK " if (res["decision"] == g["decision"] and abs(res["payable_amount"] - g["payable_amount"]) <= 1
                            and ("claim_type" not in g or hook_type(res) == g["claim_type"])) else "DIFF"
        print(f"{cid} {rec['status']:<7} {res.get('decision', '-'):<8} {res.get('payable_amount', '-'):>8} {hook_type(res):<9} "
              f"{','.join(res.get('fraud_flags', [])):<32} {wall:5.1f}s {tag}"
              + (f"  gold {g['decision']} {g['payable_amount']} {g.get('claim_type', '')}" if g and tag == "DIFF" else ""), flush=True)

    # --------------------------------------------------------------- scoring
    scored = [r for r in rows if r["claim_id"] in gold and r["status"] == "ready"]
    per_field = {f: Counter() for f in FIELDS}
    for r in scored:
        g = gold[r["claim_id"]]
        for f in FIELDS:
            got = r["result"]["fields"].get(f)
            if got in (None, ""):
                per_field[f]["fn"] += 1
            elif eq(f, got, g[f]):
                per_field[f]["tp"] += 1
            else:
                per_field[f]["fp"] += 1
                per_field[f]["fn"] += 1

    def f1(c):
        p = c["tp"] / (c["tp"] + c["fp"]) if c["tp"] + c["fp"] else 0.0
        rcl = c["tp"] / (c["tp"] + c["fn"]) if c["tp"] + c["fn"] else 0.0
        return round(2 * p * rcl / (p + rcl), 4) if p + rcl else 0.0
    tot = Counter()
    for c in per_field.values():
        tot.update(c)
    errs = [abs(r["result"]["payable_amount"] - gold[r["claim_id"]]["payable_amount"]) for r in scored]
    rels = [e / max(1, gold[r["claim_id"]]["payable_amount"]) for e, r in zip(errs, scored)]
    dec_ok = [r["result"]["decision"] == gold[r["claim_id"]]["decision"] for r in scored]
    typed = [r for r in scored if "claim_type" in gold[r["claim_id"]]]
    type_ok = [hook_type(r["result"]) == gold[r["claim_id"]]["claim_type"] for r in typed]
    exact = [r["result"]["decision"] == gold[r["claim_id"]]["decision"] and e <= 1 for r, e in zip(scored, errs)]
    conf = Counter((gold[r["claim_id"]]["decision"], r["result"]["decision"]) for r in scored)
    tp = fp = fn = 0
    flag_detail = []
    for r in scored:
        exp = expected_flags(gold[r["claim_id"]]["reason"])
        got = set(r["result"]["fraud_flags"])
        tp += len(exp & got); fp += len(got - exp); fn += len(exp - got)
        if exp != got:
            flag_detail.append({"claim_id": r["claim_id"], "expected": sorted(exp), "got": sorted(got)})
    all_flags = Counter(f for r in rows if r["result"] for f in r["result"].get("fraud_flags", []))
    step_ms = defaultdict(list)
    for r in rows:
        for st in r["steps"]:
            if st["status"] == "ok":
                step_ms[st["step"]].append(st["ms"])
    costs = [r["result"]["cost_inr"] for r in rows if r["result"]]
    walls = [r["wall_s"] for r in rows]
    report = {
        "tag": a.tag, "claims_run": len(rows), "claims_ready": len([r for r in rows if r["status"] == "ready"]), "gold_scored": len(scored),
        "field_f1": {f: f1(per_field[f]) for f in FIELDS} | {"micro_avg": f1(tot)},
        "payable_amount": {"mae_inr": round(statistics.mean(errs), 2) if errs else None, "median_abs_err_inr": statistics.median(errs) if errs else None,
                           "within_1_inr": round(sum(e <= 1 for e in errs) / len(errs), 4) if errs else None,
                           "within_1_pct": round(sum(x <= 0.01 for x in rels) / len(rels), 4) if rels else None},
        "decision_accuracy": round(sum(dec_ok) / len(dec_ok), 4) if dec_ok else None,
        "decision_and_amount_exact": round(sum(exact) / len(exact), 4) if exact else None,
        "claim_type_accuracy": round(sum(type_ok) / len(type_ok), 4) if type_ok else None,
        "decision_confusion": {f"{k[0]}->{k[1]}": v for k, v in sorted(conf.items())},
        "fraud_flags_gold": {"precision": round(tp / (tp + fp), 4) if tp + fp else None, "recall": round(tp / (tp + fn), 4) if tp + fn else None, "mismatches": flag_detail},
        "fraud_flags_all_claims": dict(all_flags),
        "cost_inr_per_claim": {"mean": round(statistics.mean(costs), 4) if costs else None, "max": round(max(costs), 4) if costs else None},
        "latency_ms_per_step": {k: {"mean": round(statistics.mean(v), 1), "p50": round(pct(v, .5), 1), "p90": round(pct(v, .9), 1), "n": len(v)} for k, v in step_ms.items()},
        "end_to_end_s": {"mean": round(statistics.mean(walls), 2), "p50": round(pct(walls, .5), 2), "p90": round(pct(walls, .9), 2)},
        "total_wall_s": round(time.time() - t_all, 1),
        "per_claim": [{"claim_id": r["claim_id"], "decision": r["result"].get("decision"), "payable": r["result"].get("payable_amount"),
                       "claim_type": hook_type(r["result"]), "rules_version": r["result"].get("rules_version"),
                       "flags": r["result"].get("fraud_flags"), "fields": r["result"].get("fields"),
                       "gold": ({k: gold[r["claim_id"]][k] for k in ("decision", "payable_amount")} if r["claim_id"] in gold else None)} for r in rows],
    }
    (out / "report.json").write_text(json.dumps(report, indent=1, default=str), encoding="utf-8")
    md = [f"# Eval report - {a.tag}", "", f"Claims run: {report['claims_run']} (ready {report['claims_ready']}); gold-scored: {report['gold_scored']}", "",
          "## Extraction (field-level F1)", "", "| field | F1 |", "|---|---|"] + [f"| {k} | {v} |" for k, v in report["field_f1"].items()] + [
          "", "## Adjudication", "", f"- decision accuracy: **{report['decision_accuracy']}**",
          f"- decision and amount both right (within INR 1): **{report['decision_and_amount_exact']}**",
          f"- claim_type accuracy (gold claims that state one): {report['claim_type_accuracy']}", f"- payable error: {report['payable_amount']}",
          f"- confusion: {report['decision_confusion']}", "", "## Fraud flags (gold claims)", "", f"- precision {report['fraud_flags_gold']['precision']}, recall {report['fraud_flags_gold']['recall']}",
          f"- mismatches: {report['fraud_flags_gold']['mismatches']}", f"- flags over all {report['claims_run']} claims: {report['fraud_flags_all_claims']}", "",
          "## Cost and latency", "", f"- INR per claim: {report['cost_inr_per_claim']}", f"- end to end (s): {report['end_to_end_s']}", "", "| step | mean ms | p50 | p90 |", "|---|---|---|---|"] + [
          f"| {k} | {v['mean']} | {v['p50']} | {v['p90']} |" for k, v in report["latency_ms_per_step"].items()]
    (out / "report.md").write_text("\n".join(md), encoding="utf-8")
    print("\n" + "\n".join(md))
    return 0


if __name__ == "__main__":
    sys.exit(main())
