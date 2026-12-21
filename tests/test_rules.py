from datetime import date
from pathlib import Path

import pytest

from copilot.policy import load_plans
from copilot.rules import ClaimFacts, LineItem, Member, adjudicate

POL = str(Path(__file__).resolve().parent.parent / "data" / "policies")
PLANS = load_plans(POL, None)


def L(*pairs):
    return [LineItem(d, a) for d, a in pairs]


def test_policy_parameters_parsed_from_wording():
    smart, fam, sen = PLANS["SMART"], PLANS["FAMILY"], PLANS["SENIOR"]
    assert smart.room_normal.pct_of_si == 1 and smart.room_icu.pct_of_si == 2
    assert fam.room_normal.inr == 6000 and fam.room_icu.inr == 12000
    assert sen.room_normal.inr == 5000 and sen.cataract_limit_inr == 30000
    assert smart.cataract_limit_inr == 40000 and fam.cataract_limit_inr == 35000
    assert [(c.pct, c.min_age) for c in smart.copay_rules] == [(10, 61)]
    assert fam.copay_rules == []
    assert [(c.pct, c.min_age) for c in sen.copay_rules] == [(20, None)]
    assert "admission kit" in smart.nonpayable_terms and "cosmetic charges" in smart.nonpayable_terms
    assert smart.initial_wait_days == 30 and smart.specific_wait_months == 24
    assert "cataract" in smart.specific_wait_terms and "kidney stones" in smart.specific_wait_terms
    assert smart.clauses["4.2"].text.startswith("Proportionate deduction.")


def test_clm001_only_nonpayables_is_approve():
    f = ClaimFacts("CLM001", date(2026, 11, 21), date(2026, 11, 27), "Dengue fever", room_text="Single room", room_rate_per_day=5000,
                   room_days=6, lines=L(("Room rent", 30000), ("Nursing charges", 4800), ("Doctor visit charges", 7200), ("Pharmacy", 5300),
                                        ("Diagnostics", 2800), ("Consumables", 1200), ("Diet charges for attendant", 400), ("Gloves", 250)))
    m = Member("SMART", 500000, date(2024, 1, 20), dob=date(1974, 3, 9))
    r = adjudicate(f, m, PLANS["SMART"])
    assert r.payable == 51300 and r.decision == "approve" and float(r.billed) == 51950
    assert all(l.reason for l in r.lines)


def test_clm003_proportionate_room_rent():
    f = ClaimFacts("CLM003", date(2026, 11, 21), date(2026, 11, 27), "Dengue fever", room_text="Single room", room_rate_per_day=18000, room_days=6,
                   lines=L(("Room rent", 108000), ("Nursing charges", 4800), ("Doctor visit charges", 7200), ("Pharmacy", 11100), ("Diagnostics", 4800),
                           ("Consumables", 1200), ("Admission kit", 1200), ("Cosmetic charges", 400), ("Attendant charges", 600)))
    r = adjudicate(f, Member("SMART", 1000000, date(2024, 1, 20), dob=date(1976, 4, 23)), PLANS["SMART"])
    assert r.payable == 83767 and r.decision == "partial"
    assert "4.1" in r.clauses and "4.2" in r.clauses and "5.1" in r.clauses


def test_clm009_senior_copay_after_deductions():
    f = ClaimFacts("CLM009", date(2026, 10, 22), date(2026, 10, 28), "Fracture of radius", history="road traffic accident MLC",
                   room_text="Single room", room_rate_per_day=3500, room_days=6,
                   lines=L(("Room rent", 21000), ("Nursing charges", 4800), ("Doctor visit charges", 7200), ("Surgeon fees", 25000),
                           ("Anaesthetist fees", 9000), ("OT charges", 18000), ("Implants", 28000), ("Pharmacy", 6600),
                           ("Diagnostics", 4100), ("Consumables", 1400), ("Attendant charges", 600)))
    r = adjudicate(f, Member("SENIOR", 500000, date(2023, 1, 1), dob=date(1963, 1, 8)), PLANS["SENIOR"])
    assert r.payable == 100080 and r.decision == "partial" and "6.1" in r.clauses


def test_cataract_sublimit_then_copay():
    # CLM013 shape: senior, cataract: sub-limit 30,000 then 20% co-pay => 24,000
    f = ClaimFacts("X", date(2026, 11, 15), date(2026, 11, 16), "Cataract", procedure="Phacoemulsification",
                   room_text="Single room", room_rate_per_day=4000, room_days=1, lines=L(("Room rent", 4000), ("Surgeon fees", 40000), ("Pharmacy", 40500)))
    r = adjudicate(f, Member("SENIOR", 500000, date(2022, 1, 1)), PLANS["SENIOR"])
    assert r.payable == 24000 and "4.3" in r.clauses and "6.1" in r.clauses


def test_smart_copay_only_from_61():
    lines = L(("Pharmacy", 10000))
    base = dict(admission_date=date(2026, 10, 1), discharge_date=date(2026, 10, 3), diagnosis="Pneumonia", lines=lines)
    young = adjudicate(ClaimFacts("a", **base), Member("SMART", 500000, date(2020, 1, 1), dob=date(1970, 1, 1)), PLANS["SMART"])
    old = adjudicate(ClaimFacts("b", **base), Member("SMART", 500000, date(2020, 1, 1), dob=date(1960, 1, 1)), PLANS["SMART"])
    assert young.payable == 10000 and old.payable == 9000


def test_waiting_periods_reject():
    f = ClaimFacts("w", date(2026, 10, 10), date(2026, 10, 12), "Pneumonia", lines=L(("Pharmacy", 10000)))
    r = adjudicate(f, Member("SMART", 500000, date(2026, 9, 25)), PLANS["SMART"])
    assert r.decision == "reject" and r.payable == 0 and "3.1" in r.clauses
    # accident is exempt from the initial waiting period
    f2 = ClaimFacts("w2", date(2026, 10, 10), date(2026, 10, 12), "Fracture of radius", history="road traffic accident", lines=L(("Pharmacy", 10000)))
    assert adjudicate(f2, Member("SMART", 500000, date(2026, 9, 25)), PLANS["SMART"]).decision == "approve"
    # cataract within 24 months
    f3 = ClaimFacts("w3", date(2026, 10, 10), date(2026, 10, 11), "Cataract", lines=L(("Pharmacy", 10000)))
    r3 = adjudicate(f3, Member("SMART", 500000, date(2025, 6, 1)), PLANS["SMART"])
    assert r3.decision == "reject" and "3.2" in r3.clauses


def test_sum_insured_cap():
    f = ClaimFacts("c", date(2026, 10, 1), date(2026, 10, 3), "Pneumonia", lines=L(("Pharmacy", 900000)))
    r = adjudicate(f, Member("SMART", 500000, date(2020, 1, 1)), PLANS["SMART"])
    assert r.payable == 500000


def test_reduced_lines_round_to_rupee_before_summing():
    # CLM010 shape: room 10,800/day vs 6,000 limit; nursing 3,200 -> 1,777.78 -> 1,778; doctor 4,800 -> 2,666.67 -> 2,667
    f = ClaimFacts("r", date(2026, 10, 14), date(2026, 10, 18), "Typhoid fever", room_text="Single room", room_rate_per_day=10800, room_days=4,
                   lines=L(("Room rent", 43200), ("Nursing charges", 3200), ("Doctor visit charges", 4800), ("Pharmacy", 9000), ("Diagnostics", 3000), ("Consumables", 2000)))
    r = adjudicate(f, Member("FAMILY", 500000, date(2020, 1, 1)), PLANS["FAMILY"])
    by = {l.description: float(l.payable) for l in r.lines}
    assert by["Nursing charges"] == 1778 and by["Doctor visit charges"] == 2667
    assert r.payable == 24000 + 1778 + 2667 + 14000
