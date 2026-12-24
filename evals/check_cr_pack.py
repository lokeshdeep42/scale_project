"""Check that the app's OCR + extraction + assembly (not the rules) reads every evals/cr_pack claim exactly.

Run:  python evals/check_cr_pack.py [scratch_dir]
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

from copilot.assemble import assemble, dedupe_docs  # noqa: E402
from copilot.config import Settings  # noqa: E402
from copilot.extract import extract_page  # noqa: E402
from copilot.ocr import ocr_file, sha256_file  # noqa: E402

from make_cr_pack import CASES, GOLD, KEYS, PACK  # noqa: E402


def main() -> int:
    data_dir = Path(sys.argv[1] if len(sys.argv) > 1 else tempfile.mkdtemp(prefix="crpack_"))
    (data_dir / "ocr_cache").mkdir(parents=True, exist_ok=True)
    dpi = Settings().ocr_dpi
    gold = {g["claim_id"]: g for g in json.loads(GOLD.read_text(encoding="utf-8"))}
    cases = {r[0]: dict(zip(KEYS, r)) for r in CASES}
    core = json.loads((HERE / "fixtures" / "policies.json").read_text(encoding="utf-8"))
    failed = 0
    for entry in json.loads((PACK / "claims_index.json").read_text(encoding="utf-8")):
        cid, g, c = entry["claim_id"], gold[entry["claim_id"]], cases[entry["claim_id"]]
        docs, hashes, daycare_lines, any_daycare = [], {}, [], False
        for name in entry["files"]:
            path = PACK / "claims" / cid / name
            hashes[name] = sha256_file(path)
            for page in ocr_file(path, data_dir=data_dir, engine="rapidocr", dpi=dpi):
                keys = [re.sub(r"[^a-z]", "", l.text.lower()) for l in page.lines]
                any_daycare |= any("daycare" in k for k in keys)
                d = extract_page(page)
                if d.doc_type == "discharge":
                    daycare_lines += [k for k in keys if "daycare" in k]
                docs.append(d)
        docs, dropped = dedupe_docs(docs, hashes)
        ex = assemble(docs, core[entry["policy_number"]])
        F = ex["fields"]
        bad = []

        def check(label, got, want):
            if got != want:
                bad.append(f"{label}: got {got!r}, want {want!r}")

        check("doc types", sorted(ex["doc_types"]), ["bill", "discharge"])
        check("dropped", dropped, [])
        for k in ("patient_name", "admission_date", "discharge_date", "diagnosis", "total_billed"):
            check(k, F.get(k, {}).get("value"), g[k])
        items = [(li["description"], li["amount"]) for li in ex["line_items"]]
        check("line items", items, [(d, float(a)) for d, a in c["lines"]])
        check("printed total", [p["value"] for p in ex["printed_totals"]], [float(g["total_billed"])])
        check("room rate/days", (ex["room"].get("rate"), ex["room"].get("days"), ex["room"].get("type")),
              (float(c["rate"]), c["days"], "normal"))
        check("conflicts", ex["conflicts"], {})
        check("day-care marker", bool(daycare_lines) if c["daycare"] else any_daycare, c["daycare"])
        for d in docs:
            f = lambda k: d.fields.get(k, {}).get("value")
            check(f"{d.doc_type} age", f("age"), c["age"])
            if d.doc_type == "bill":
                check("policy no", f("policy_number"), c["policy"])
                check("bill no", f("bill_no"), c["bill_no"])
            else:
                check("IP no", f("ip_no"), c["ip_no"])

        failed += bool(bad)
        print(f"{cid} {'FAIL' if bad else 'OK'}  {F.get('patient_name', {}).get('value')} | "
              f"{F.get('admission_date', {}).get('value')} -> {F.get('discharge_date', {}).get('value')} | "
              f"{F.get('diagnosis', {}).get('value')} | total {F['total_billed']['value']:,.0f} | "
              f"room {ex['room'].get('rate')} x {ex['room'].get('days')} | day-care line: {bool(daycare_lines)}")
        print("      lines:", "; ".join(f"{d} {a:,.0f}" for d, a in items))
        print("      min conf:", round(min(li["conf"] for li in ex["line_items"]), 3),
              "| doc conf:", [round(d.confidence, 3) for d in docs])
        for b in bad:
            print("      !", b)
    print(f"{len(cases) - failed}/{len(cases)} claims read exactly (dpi {dpi})")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
