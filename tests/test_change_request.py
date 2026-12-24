"""M7 change request (policy year 2027): day-care claims and the non-network co-pay, versioned by admission date."""
from datetime import date
from pathlib import Path

from copilot.policy import load_rulebook
from copilot.rules import ClaimFacts, LineItem, Member, adjudicate

ROOT = Path(__file__).resolve().parent.parent
BOOK = load_rulebook(str(ROOT / "data" / "policies"), str(ROOT / "data" / "policy_overlay.json"))
CUTOFF = date(2027, 1, 1)
DAY_BEFORE = date(2026, 12, 31)

SENIOR_70 = Member("SENIOR", 300000, date(2022, 7, 27), dob=date(1956, 2, 14))
SMART_66 = Member("SMART", 300000, date(2022, 7, 29), dob=date(1960, 10, 17))
SMART_41 = Member("SMART", 300000, date(2022, 6, 7), dob=date(1985, 12, 10))
FAMILY_37 = Member("FAMILY", 500000, date(2023, 3, 2), dob=date(1989, 3, 9))


def L(*pairs):
    return [LineItem(d, a) for d, a in pairs]


def run(member, admit, discharge, lines, *, network=True, care_note="", diagnosis="Pneumonia", procedure="", room=None):
    rate, days = room if room else (None, None)
    f = ClaimFacts("t", admit, discharge, diagnosis, procedure=procedure, lines=lines, room_text="Single room" if room else "",
                   room_rate_per_day=rate, room_days=days, network=network, care_note=care_note)
    return adjudicate(f, member, BOOK.plans_on(admit)[member.plan])


# ----------------------------------------------------------------------------------------------- versioning

def test_rule_version_is_chosen_by_admission_date():
    assert BOOK.version_on(DAY_BEFORE).id == "2026.0"
    assert BOOK.version_on(CUTOFF).id == "2027.1"
    assert BOOK.version_on(date(2027, 6, 30)).id == "2027.1"
    assert BOOK.version_on(None).id == "2026.0"
    old, new = BOOK.plans_on(DAY_BEFORE)["SENIOR"], BOOK.plans_on(CUTOFF)["SENIOR"]
    assert old.daycare is None and old.copay_cap_pct is None and "CR27.2" not in old.clauses
    assert new.daycare is not None and new.copay_cap_pct == 30 and "CR27.1" in new.clauses
    # building the 2027 rules must not leak into the 2026 ones
    assert [c.clause for c in old.copay_rules] == ["6.1"]
    assert [c.clause for c in new.copay_rules] == ["6.1", "CR27.2"]


# ----------------------------------------------------------------------------------------------- non-network co-pay

def test_brief_example_senior_non_network_capped_at_30_pct():
    # Senior plan, non-network, INR 50,000 payable after deductions: 20% + 15% = 35%, capped at 30% -> 35,000
    r = run(SENIOR_70, date(2027, 1, 10), date(2027, 1, 12), L(("Pharmacy", 50000)), network=False)
    assert r.payable == 35000 and r.decision == "partial" and r.rules_version == "2027.1"
    assert "6.1" in r.clauses and "CR27.2" in r.clauses
    step = next(s for s in r.steps if s.rule == "co_pay")
    assert "capped at 30%" in step.description and float(step.amount_before) == 50000


def test_non_network_copay_applies_after_all_other_deductions():
    # 50,500 billed, 500 non-payable -> 50,000 -> 15% (Family has no age co-pay) -> 42,500
    r = run(FAMILY_37, date(2027, 2, 1), date(2027, 2, 3), L(("Pharmacy", 50000), ("Toiletries", 500)), network=False)
    assert r.payable == 42500 and "5.1" in r.clauses and "CR27.2" in r.clauses


def test_age_and_network_copays_add_when_under_the_cap():
    r = run(SMART_66, date(2027, 1, 5), date(2027, 1, 7), L(("Pharmacy", 20000)), network=False)
    assert r.payable == 15000                      # 10% + 15% = 25%
    assert run(SMART_41, date(2027, 1, 5), date(2027, 1, 7), L(("Pharmacy", 20000)), network=False).payable == 17000


def test_network_hospital_has_no_extra_copay():
    r = run(SENIOR_70, date(2027, 1, 10), date(2027, 1, 12), L(("Pharmacy", 50000)), network=True)
    assert r.payable == 40000 and "CR27.2" not in r.clauses


def test_cutoff_non_network_before_2027_keeps_old_rules():
    before = run(SENIOR_70, DAY_BEFORE, date(2027, 1, 2), L(("Pharmacy", 50000)), network=False)
    on = run(SENIOR_70, CUTOFF, date(2027, 1, 2), L(("Pharmacy", 50000)), network=False)
    assert before.payable == 40000 and before.rules_version == "2026.0" and "CR27.2" not in before.clauses
    assert on.payable == 35000 and on.rules_version == "2027.1"


def test_unknown_network_is_left_to_the_officer():
    r = run(FAMILY_37, date(2027, 1, 5), date(2027, 1, 7), L(("Pharmacy", 20000)), network=None)
    assert r.payable == 20000 and r.open_items and "network status unknown" in r.open_items[0]
    # before the cut-off the network does not matter, so nothing is open
    assert run(FAMILY_37, date(2026, 12, 5), date(2026, 12, 7), L(("Pharmacy", 20000)), network=None).open_items == []


# ----------------------------------------------------------------------------------------------- day-care claims

ROOM_OVER_LIMIT = L(("Room rent", 6000), ("Surgeon fees", 18000), ("OT charges", 8000), ("Pharmacy", 4000), ("Consumables", 2000))


def test_daycare_same_day_skips_room_rent_cap_and_proportion():
    # Smart, SI 3,00,000 -> room limit 3,000/day; charged 6,000/day.  Day-care: no proportionate deduction.
    r = run(SMART_41, date(2027, 1, 12), date(2027, 1, 12), ROOM_OVER_LIMIT, diagnosis="Haemorrhoids", room=(6000, 1))
    assert r.claim_type == "daycare" and r.payable == 38000 and r.decision == "approve"
    assert "4.2" not in r.clauses and "CR27.1" in r.clauses
    assert any(x.startswith("Claim type: day-care") for x in r.reasons)
    room = next(l for l in r.lines if l.category == "ROOM")
    assert float(room.payable) == 6000 and "Day-care" in room.reason


def test_same_claim_before_cutoff_is_inpatient_with_proportionate_deduction():
    r = run(SMART_41, date(2026, 12, 15), date(2026, 12, 15), ROOM_OVER_LIMIT, diagnosis="Haemorrhoids", room=(6000, 1))
    assert r.claim_type == "inpatient" and r.payable == 22000 and "4.2" in r.clauses   # factor 0.5 on room, surgeon, OT
    assert "Claim type: inpatient" in r.reasons


def test_daycare_from_discharge_summary_wording():
    lines = L(("Room rent", 12000), ("Nursing charges", 2000), ("Pharmacy", 6000))
    r = run(SMART_41, date(2027, 1, 5), date(2027, 1, 6), lines, care_note="Day-care procedure", room=(6000, 2))
    assert r.claim_type == "daycare" and r.payable == 20000
    assert run(SMART_41, date(2027, 1, 5), date(2027, 1, 6), lines, room=(6000, 2)).claim_type == "inpatient"


def test_daycare_still_applies_cataract_sublimit_and_copays():
    # Senior, non-network, same-day cataract: 50,000 -> sub-limit 30,000 -> 20% + 15% capped at 30% -> 21,000
    lines = L(("Room rent", 5000), ("Surgeon fees", 20000), ("OT charges", 8000), ("Implants", 12000), ("Pharmacy", 3000), ("Consumables", 2000))
    m = Member("SENIOR", 500000, date(2023, 1, 29), dob=date(1955, 4, 3))
    r = run(m, date(2027, 1, 18), date(2027, 1, 18), lines, network=False, diagnosis="Cataract", procedure="Phacoemulsification", room=(5000, 1))
    assert r.claim_type == "daycare" and r.procedure_type == "cataract" and r.payable == 21000
    assert {"4.3", "6.1", "CR27.1", "CR27.2"} <= set(r.clauses)


def test_daycare_keeps_non_payables_and_waiting_periods():
    r = run(SMART_41, date(2027, 1, 12), date(2027, 1, 12), L(("Pharmacy", 10000), ("Admission kit", 500)), diagnosis="Haemorrhoids")
    assert r.claim_type == "daycare" and r.payable == 10000 and "5.1" in r.clauses
    # cataract 18 months into cover: the 24-month waiting period (3.2) still rejects a day-care claim
    new_member = Member("SMART", 300000, date(2025, 7, 1), dob=date(1985, 12, 10))
    w = run(new_member, date(2027, 1, 12), date(2027, 1, 12), L(("Surgeon fees", 20000)), diagnosis="Cataract")
    assert w.decision == "reject" and w.claim_type == "daycare" and "3.2" in w.clauses
