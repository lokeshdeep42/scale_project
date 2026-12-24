from datetime import date

from copilot.assemble import assemble, dedupe_docs
from copilot.extract import DocResult
from copilot.fraud import detect
from copilot.store import Store

SRC = {"page_id": "p", "file": "f", "page_no": 1, "bbox": [0, 0, 1, 1], "text": ""}


def F(v, conf=0.9):
    return {"value": v, "conf": conf, "src": SRC}


def bill(no="B1", name="Asha Rao", adm="2026-10-01", dis="2026-10-03", lines=((("Pharmacy", 1000.0),)), total=None, age=40, days=2, file="b.pdf"):
    items = [{"description": d, "amount": a, "conf": 0.9, "src": SRC} for d, a in lines[0]] if isinstance(lines[0][0], tuple) else \
            [{"description": d, "amount": a, "conf": 0.9, "src": SRC} for d, a in lines]
    s = sum(i["amount"] for i in items)
    return DocResult("bill", f"{no}-1", file, 1, {"bill_no": F(no), "patient_name": F(name), "admission_date": F(adm), "discharge_date": F(dis),
                                                   "bill_date": F(dis), "age": F(age), "hospital": F("H"), "room": F({"text": "x", "days": days, "rate": 1000}),
                                                   "printed_total": F(total if total is not None else s)}, items, 0.9, 1.0, [])


def discharge(name="Asha Rao", adm="2026-10-01", dis="2026-10-03", age=40):
    return DocResult("discharge", "d-1", "d.pdf", 1, {"patient_name": F(name), "admission_date": F(adm), "discharge_date": F(dis), "age": F(age),
                                                       "diagnosis": F("Pneumonia"), "ip_no": F("IP1")}, [], 0.9, 1.0, [])


CORE = {"member_name": "Asha Rao", "dob": "1986-03-02", "age": 40, "plan": "SMART", "sum_insured": 500000, "first_policy_start": "2020-01-01"}


def run(docs, store, cid="C1", core=CORE):
    ex = assemble(docs, core)
    return detect(docs, ex, core, store, cid, date(2026, 12, 21), {})


def flags(res):
    return sorted(f["flag"] for f in res["flags"])


def test_clean_claim_has_no_flags(tmp_path):
    assert flags(run([bill(), discharge()], Store(tmp_path / "a.db"))) == []


def test_total_mismatch(tmp_path):
    assert flags(run([bill(total=1500.0), discharge()], Store(tmp_path / "a.db"))) == ["total_mismatch"]


def test_impossible_dates(tmp_path):
    r = run([bill(adm="2026-10-05", dis="2026-10-03"), discharge(adm="2026-10-05", dis="2026-10-03")], Store(tmp_path / "a.db"))
    assert "impossible_dates" in flags(r)
    # a date after the processing date is shown to the officer, not flagged as fraud (2027 policy-year claims can arrive
    # before the server's calendar reaches 2027)
    r2 = run([bill(adm="2027-01-01", dis="2027-01-03"), discharge(adm="2027-01-01", dis="2027-01-03")], Store(tmp_path / "b.db"))
    assert "impossible_dates" not in flags(r2)
    assert any(q["type"] == "future_date" for q in r2["quality"])


def test_name_and_age_mismatch(tmp_path):
    assert "name_age_mismatch" in flags(run([bill(), discharge(name="Meera Pillai")], Store(tmp_path / "a.db")))
    assert "name_age_mismatch" in flags(run([bill(), discharge(age=61)], Store(tmp_path / "b.db")))
    # OCR-level noise (spacing, I/l) is NOT a mismatch
    assert flags(run([bill(name="AshaRao"), discharge(name="Asha Rao")], Store(tmp_path / "c.db"))) == []


def test_duplicate_across_claims_but_not_self_or_resent_page(tmp_path):
    from copilot.fraud import bill_fingerprints
    st = Store(tmp_path / "a.db")
    st.replace_fingerprints("C0", [(k, key, m) for k, key, m in bill_fingerprints([bill(no="DUP9")])])
    assert "duplicate_bill" in flags(run([bill(no="DUP9"), discharge()], st, cid="C1"))
    assert "duplicate_bill" not in flags(run([bill(no="DUP9"), discharge()], st, cid="C0"))   # same claim id: not a duplicate of itself
    # a seeded claim is also excluded for its own id
    st.replace_fingerprints("SEED:C7", [(k, key, m) for k, key, m in bill_fingerprints([bill(no="S1", lines=(("Pharmacy", 777.0),))])])
    assert "duplicate_bill" not in flags(run([bill(no="S1", lines=(("Pharmacy", 777.0),)), discharge()], st, cid="C7"))
    # a page sent twice within one claim is dropped, not flagged
    docs, dropped = dedupe_docs([bill(no="X1", file="a.pdf"), bill(no="X1", file="b.pdf"), discharge()], {"a.pdf": "h1", "b.pdf": "h2"})
    assert [d.doc_type for d in docs].count("bill") == 1 and dropped


def test_discharge_date_inferred_from_room_days_when_impossible(tmp_path):
    docs = [bill(adm="2026-10-16", dis="2026-10-14", days=1), discharge(adm="2026-10-16", dis="2026-10-14")]
    ex = assemble(docs, CORE)
    assert ex["fields"]["discharge_date"]["value"] == "2026-10-17" and "inferred" in ex["fields"]["discharge_date"]
