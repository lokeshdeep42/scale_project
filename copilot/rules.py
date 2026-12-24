"""Deterministic adjudication.

Everything that produces a rupee figure lives here and is pure Python over ``Decimal``:
no LLM is ever consulted for an amount, a percentage, a date comparison or a decision.
The LLM (see ``llm.py``) may only (a) label a line item the dictionary does not know and
(b) phrase the explanation -- and its labels are validated against the clause set before use.

Order of operations (mirrors the wording, section 4 -> 6):
  1. eligibility      waiting periods (3.x), exclusions (5.2)           -> reject
  2. line routing     non-payable (5.1) / proportionate (4.2) / full
  3. room rent        limit per day (4.1), proportionate factor (4.2)
  4. sub-limits       claim-type sub-limits (4.3 and overlay)
  5. co-pay           after all deductions and sub-limits (6.1 + overlay); several co-pays add up, capped
  6. sum insured cap  (1.3)

Which rules apply is decided by the plan's rule version (``policy.RuleBook``, chosen by admission date):
from version 2027.1 a claim is *day-care* or *inpatient*, day-care claims skip the room-rent cap and its
proportionate deduction, and a non-network hospital adds a co-pay (total co-pay capped).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .policy import PlanRules

D = Decimal
TWO = D("0.01")


def _q(x: Decimal) -> Decimal:
    return x.quantize(TWO, rounding=ROUND_HALF_UP)


def _rupee(x: Decimal) -> Decimal:
    """Reduced lines are rounded to whole rupees, half up, *before* summing (matches how the reference answers are produced)."""
    return x.quantize(D(1), rounding=ROUND_HALF_UP)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


# ----------------------------------------------------------------------------- inputs

@dataclass
class LineItem:
    description: str
    amount: float
    page_ref: dict | None = None  # {"file":..., "page":..., "bbox":[x0,y0,x1,y1]}


@dataclass
class ClaimFacts:
    claim_id: str
    admission_date: date | None
    discharge_date: date | None
    diagnosis: str
    procedure: str = ""
    history: str = ""
    lines: list[LineItem] = field(default_factory=list)
    room_text: str = ""
    room_rate_per_day: float | None = None
    room_days: int | None = None
    claim_type: str | None = None   # procedure type (cataract / overlay types / inpatient); None -> inferred
    network: bool | None = True     # hospital in Starr's network; None = unknown (officer to set)
    care_note: str = ""             # discharge-summary line that states the admission type ("Day care procedure")


@dataclass
class Member:
    plan: str            # SMART | FAMILY | SENIOR
    sum_insured: float
    first_policy_start: date | None
    dob: date | None = None
    age: int | None = None


# ----------------------------------------------------------------------------- outputs

@dataclass
class LineResult:
    description: str
    category: str            # ROOM | PROPORTIONATE | FULL | NON_PAYABLE | UNKNOWN
    billed: Decimal
    payable: Decimal
    reason: str
    clauses: list[str]
    page_ref: dict | None = None

    def to_dict(self) -> dict:
        return {"description": self.description, "category": self.category, "billed": float(self.billed),
                "payable": float(_q(self.payable)), "reason": self.reason, "clauses": self.clauses,
                "page_ref": self.page_ref}


@dataclass
class Step:
    """One audit step in the calculation (shown in the workbench as the 'how we got here')."""
    rule: str
    description: str
    amount_before: Decimal
    amount_after: Decimal
    clauses: list[str]
    quote: str = ""

    def to_dict(self) -> dict:
        return {"rule": self.rule, "description": self.description, "before": float(_q(self.amount_before)),
                "after": float(_q(self.amount_after)), "delta": float(_q(self.amount_after - self.amount_before)),
                "clauses": self.clauses, "quote": self.quote}


@dataclass
class Adjudication:
    decision: str                       # approve | partial | reject   (fraud turns it into query upstream)
    billed: Decimal
    payable: int
    lines: list[LineResult]
    steps: list[Step]
    reasons: list[str]
    clauses: list[str]
    claim_type: str                     # inpatient | daycare  (what the hook and the workbench show)
    needs_review: list[str] = field(default_factory=list)
    citations: list[dict] = field(default_factory=list)
    procedure_type: str = "inpatient"   # cataract | overlay claim type | inpatient  (drives sub-limits)
    rules_version: str = ""
    network: bool | None = True
    open_items: list[str] = field(default_factory=list)   # facts the officer must settle before paying

    def to_dict(self) -> dict:
        return {"decision": self.decision, "billed": float(self.billed), "payable": self.payable,
                "lines": [l.to_dict() for l in self.lines], "steps": [s.to_dict() for s in self.steps],
                "reasons": self.reasons, "clauses": self.clauses, "claim_type": self.claim_type,
                "procedure_type": self.procedure_type, "rules_version": self.rules_version, "network": self.network,
                "needs_review": self.needs_review, "open_items": self.open_items, "citations": self.citations}


# ----------------------------------------------------------------------------- helpers

ACCIDENT_TERMS = ("accident", "mlc", "rta", "roadtraffic", "fallfrom", "assault", "burn")
EXCLUDED_TERMS = {
    "cosmetic": "cosmetic treatment",
    "selfinflicted": "self-inflicted injury",
    "selfharm": "self-inflicted injury",
    "suicide": "self-inflicted injury",
    "outsideindia": "treatment outside India",
}
SPECIFIC_ALIASES = {
    "cataract": ("cataract",),
    "inguinal hernia": ("inguinalhernia", "herniorrhaphy", "hernioplasty"),
    "knee replacement": ("kneereplacement", "tkr", "arthroplastyknee"),
    "hysterectomy": ("hysterectomy",),
    "kidney stones": ("kidneystone", "renalcalcul", "nephrolith", "urolith", "lithotripsy", "renalstone"),
}
# line routing dictionary (space/case-insensitive).  Terms for NP/PROP/FULL are *extended* with the
# terms parsed from the wording (5.1 / 4.2) so a new wording flows through.
ROOM_TERMS = ("roomrent", "roomcharge", "bedcharge")
PROP_TERMS = ("nursing", "doctorvisit", "doctorfee", "consultation", "surgeon", "anaesthet", "anesthet", "otcharge",
              "operationtheatre", "theatrecharge")
FULL_TERMS = ("pharmacy", "medicine", "implant", "consumable", "diagnostic", "investigation", "laborator", "radiolog")
NP_ALIASES = {  # canonical wording term -> normalised aliases seen on bills
    "admission kit": ("admissionkit",),
    "toiletries": ("toiletr",),
    "attendant charges": ("attendant",),
    "documentation charges": ("documentation",),
    "gloves": ("gloves",),
    "diet charges for attendant": ("dietchargesforattendant", "attendantdiet", "attendantmeal"),
    "telephone charges": ("telephone", "phonecharge"),
    "cosmetic charges": ("cosmetic",),
}


def _contains_any(text: str, terms: tuple[str, ...] | list[str]) -> str | None:
    for t in terms:
        if t and t in text:
            return t
    return None


def age_at(dob: date | None, on: date | None, fallback: int | None) -> int | None:
    if dob and on:
        return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))
    return fallback


def months_between(a: date, b: date) -> int:
    m = (b.year - a.year) * 12 + (b.month - a.month)
    if b.day < a.day:
        m -= 1
    return m


def classify_line(desc: str, plan: PlanRules, ct_extra_np: list[str] | None = None) -> tuple[str, str]:
    """Return (category, matched term)."""
    n = _norm(desc)
    # 5.1 non-payables first: "Diet charges for attendant" must not fall into a 'diet' bucket
    for canon in plan.nonpayable_terms:
        aliases = NP_ALIASES.get(canon, (_norm(canon),))
        hit = _contains_any(n, aliases) or _contains_any(n, (_norm(canon),))
        if hit:
            return "NON_PAYABLE", canon
    for extra in ct_extra_np or []:
        if _norm(extra) in n:
            return "NON_PAYABLE", extra
    if _contains_any(n, ROOM_TERMS):
        return "ROOM", "room rent"
    hit = _contains_any(n, PROP_TERMS + tuple(_norm(t) for t in plan.proportionate_terms))
    if hit:
        return "PROPORTIONATE", hit
    hit = _contains_any(n, FULL_TERMS + tuple(_norm(t) for t in plan.full_terms))
    if hit:
        return "FULL", hit
    return "UNKNOWN", ""


def infer_claim_type(facts: ClaimFacts, plan: PlanRules) -> str:
    if facts.claim_type:
        return facts.claim_type
    blob = _norm(" ".join([facts.diagnosis, facts.procedure]))
    # overlay claim types first (change requests); then built-ins
    for key, ct in plan.claim_types.items():
        if any(_norm(k) in blob for k in ct.keywords):
            return key
    if "cataract" in blob:
        return "cataract"
    return "inpatient"


def care_type(facts: ClaimFacts, plan: PlanRules) -> tuple[str, str]:
    """('daycare' | 'inpatient', why).  Only rule versions that define day-care claims have them."""
    dc = plan.daycare
    if dc is None:
        return "inpatient", ""
    note = _norm(facts.care_note)
    if note and any(_norm(m) in note for m in dc.markers):
        return "daycare", f"discharge summary says \"{facts.care_note.strip()}\""
    if dc.same_day and facts.admission_date and facts.discharge_date and facts.admission_date == facts.discharge_date:
        return "daycare", "admitted and discharged on the same date"
    return "inpatient", ""


# ----------------------------------------------------------------------------- engine

def adjudicate(facts: ClaimFacts, member: Member, plan: PlanRules, *, approve_tolerance: float = 0.05) -> Adjudication:
    claim_type = infer_claim_type(facts, plan)          # procedure type: drives sub-limits / waiting periods
    ct = plan.claim_types.get(claim_type)
    care, care_why = care_type(facts, plan)             # inpatient | daycare: drives the room-rent rules
    billed = _q(sum((D(str(l.amount)) for l in facts.lines), D(0)))
    steps: list[Step] = []
    reasons: list[str] = []
    clauses: list[str] = []
    citations: list[dict] = []
    needs_review: list[str] = []
    open_items: list[str] = []

    def cite(cid: str) -> None:
        if cid not in clauses:
            clauses.append(cid)
            c = plan.clause(cid)
            citations.append({"clause": cid, "quote": c.text if c else "", "source": c.source if c else ""})

    blob = _norm(" ".join([facts.diagnosis, facts.procedure, facts.history]))

    # ---------------------------------------------------------------- 1. eligibility
    reject_reason = None
    reject_clause = None
    is_accident = any(t in blob for t in ACCIDENT_TERMS)
    if facts.admission_date and member.first_policy_start:
        days_in = (facts.admission_date - member.first_policy_start).days
        if days_in < plan.initial_wait_days and not is_accident:
            reject_reason = (f"Admission {days_in} days after the first policy start date; illness within the "
                             f"{plan.initial_wait_days}-day initial waiting period (clause {plan.initial_wait_clause})")
            reject_clause = plan.initial_wait_clause
        else:
            for canon, aliases in SPECIFIC_ALIASES.items():
                if canon in plan.specific_wait_terms and any(a in blob for a in aliases):
                    m = months_between(member.first_policy_start, facts.admission_date)
                    if m < plan.specific_wait_months:
                        reject_reason = (f"{canon.title()} treated after {m} months of coverage; payable only after "
                                         f"{plan.specific_wait_months} months (clause {plan.specific_wait_clause})")
                        reject_clause = plan.specific_wait_clause
                    break
            if ct and ct.waiting_months and not reject_reason:
                m = months_between(member.first_policy_start, facts.admission_date)
                if m < ct.waiting_months:
                    reject_reason = (f"{ct.label} treated after {m} months of coverage; payable only after "
                                     f"{ct.waiting_months} months (clause {ct.waiting_clause or ct.clause})")
                    reject_clause = ct.waiting_clause or ct.clause
    if not reject_reason:
        for term, label in EXCLUDED_TERMS.items():
            if term in blob:
                reject_reason = f"{label.capitalize()} is excluded (clause 5.2)"
                reject_clause = "5.2"
                break

    # ---------------------------------------------------------------- 2/3. lines + room rent
    ct_np = ct.extra_nonpayable if ct else []
    is_icu = "icu" in _norm(facts.room_text) or "intensivecare" in _norm(facts.room_text)
    limit_day = (plan.room_icu if is_icu else plan.room_normal).resolve(member.sum_insured)
    rate = facts.room_rate_per_day
    room_line_amt = None
    results: list[LineResult] = []
    for li in facts.lines:
        cat, term = classify_line(li.description, plan, ct_np)
        results.append(LineResult(li.description, cat, D(str(li.amount)), D(str(li.amount)), "", [], li.page_ref))
        if cat == "ROOM":
            room_line_amt = D(str(li.amount))
    if rate is None and room_line_amt is not None and facts.room_days:
        rate = float(room_line_amt / D(facts.room_days))

    factor = D(1)
    room_applies = ct.room_rent_limit_applies if ct else True
    daycare_free_room = care == "daycare" and plan.daycare is not None and not plan.daycare.room_rent_limit_applies
    if daycare_free_room:
        room_applies = False
        cite(plan.daycare.clause)
    if rate and D(str(rate)) > D(str(limit_day)) and room_applies:
        factor = D(str(limit_day)) / D(str(rate))
    gross = billed

    for r in results:
        if r.category == "NON_PAYABLE":
            r.payable = D(0)
            r.reason = "Non-payable item"
            r.clauses = ["5.1"]
            cite("5.1")
        elif r.category == "ROOM":
            if factor < 1:
                r.payable = _rupee(r.billed * factor)
                r.reason = (f"Room rent capped at INR {limit_day:,.0f}/day against INR {rate:,.0f}/day charged "
                            f"({'ICU' if is_icu else 'normal room'} limit)")
                r.clauses = ["4.1"]
                cite("4.1")
            elif daycare_free_room:
                r.reason = f"Day-care claim: room-rent limit not applied (clause {plan.daycare.clause})"
                r.clauses = [plan.daycare.clause]
            else:
                r.reason = "Within room rent limit"
                r.clauses = ["4.1"]
        elif r.category == "PROPORTIONATE":
            if factor < 1:
                r.payable = _rupee(r.billed * factor)
                r.reason = (f"Paid in proportion {limit_day:,.0f}/{rate:,.0f} = {float(factor):.4f} because room rent "
                            f"exceeded the limit")
                r.clauses = ["4.2"]
                cite("4.2")
            elif daycare_free_room:
                r.reason = f"Payable in full (day-care claim: no proportionate deduction, clause {plan.daycare.clause})"
                r.clauses = [plan.daycare.clause]
            else:
                r.reason = "Payable in full (room rent within limit)"
                r.clauses = ["2.1"]
        elif r.category == "FULL":
            r.reason = "Payable in full (not reduced by room-rent proportion)"
            r.clauses = ["4.2"] if factor < 1 else ["2.1"]
        else:
            r.reason = "Payable; line not recognised by the rules dictionary - officer to confirm"
            r.clauses = ["2.1"]
            needs_review.append(r.description)

    total = sum((r.payable for r in results), D(0))
    np_total = sum((r.billed for r in results if r.category == "NON_PAYABLE"), D(0))
    if np_total:
        steps.append(Step("non_payable", f"Remove non-payable items (INR {np_total:,.2f})", gross, gross - np_total, ["5.1"],
                          plan.clause("5.1").text if plan.clause("5.1") else ""))
    after_np = gross - np_total
    if factor < 1:
        steps.append(Step("room_rent_proportion",
                          f"Room rent limit INR {limit_day:,.0f}/day vs INR {rate:,.0f}/day charged: factor {float(factor):.4f}",
                          after_np, total, ["4.1", "4.2"], plan.clause("4.2").text if plan.clause("4.2") else ""))
        reasons.append(f"Room rent proportionate deduction (clauses 4.1, 4.2): INR {rate:,.0f}/day charged vs INR {limit_day:,.0f}/day limit")
    if np_total:
        reasons.append(f"Non-payable items removed: INR {np_total:,.0f} (clause 5.1)")

    # ---------------------------------------------------------------- 4. sub-limits
    sub_cid = None
    if claim_type == "cataract":
        eyes = 2 if ("bilateral" in blob or "botheye" in blob) else 1
        cap = D(str(plan.cataract_limit_inr)) * eyes
        if total > cap:
            steps.append(Step("sub_limit", f"Cataract sub-limit INR {cap:,.0f} ({eyes} eye{'s' if eyes > 1 else ''}), inclusive of all charges",
                              total, cap, ["4.3"], plan.clause("4.3").text if plan.clause("4.3") else ""))
            reasons.append(f"Cataract sub-limit INR {plan.cataract_limit_inr:,.0f} per eye (clause 4.3)")
            total = cap
            sub_cid = "4.3"
        cite("4.3")
    elif ct and ct.sublimit_inr:
        per = ct.sublimit_per or "event"
        cap = D(str(ct.sublimit_inr))
        if total > cap:
            steps.append(Step("sub_limit", f"{ct.label} sub-limit INR {cap:,.0f} per {per}", total, cap, [ct.clause],
                              plan.clause(ct.clause).text if plan.clause(ct.clause) else ""))
            reasons.append(f"{ct.label} sub-limit INR {cap:,.0f} per {per} (clause {ct.clause})")
            total = cap
        cite(ct.clause)

    # ---------------------------------------------------------------- 5. co-pay
    # Applicable co-pays add up (age 20% + non-network 15% = 35%) and the total is capped where the rules set a cap;
    # applied once, after every other deduction.
    age = age_at(member.dob, facts.admission_date, member.age)
    applied = []
    for rule in plan.copay_rules:
        if rule.network is not None:
            if facts.network is None:
                open_items.append(f"Hospital network status unknown: {rule.label.lower()} {rule.pct:g}% (clause {rule.clause}) "
                                  f"not applied until an officer sets it")
                continue
            if facts.network != rule.network:
                continue
        if rule.applies(age, claim_type):
            applied.append(rule)
    if applied:
        pct_sum = sum((D(str(r.pct)) for r in applied), D(0))
        pct = min(pct_sum, D(str(plan.copay_cap_pct))) if plan.copay_cap_pct is not None else pct_sum
        parts = [f"{r.label} {r.pct:g}%" + (f" (age {age} at admission)" if r.min_age else "") for r in applied]
        desc = " + ".join(parts)
        if pct < pct_sum:
            desc += f" = {float(pct_sum):g}%, capped at {float(pct):g}% in total"
        before = total
        total = total * (D(1) - pct / D(100))
        cids = [r.clause for r in applied]
        steps.append(Step("co_pay", desc, before, total, cids, plan.clause(cids[0]).text if plan.clause(cids[0]) else ""))
        for r in applied:
            reasons.append(f"{r.label} {r.pct:g}% (clause {r.clause})")
            cite(r.clause)
        if pct < pct_sum:
            reasons.append(f"Total co-pay {float(pct_sum):g}% capped at {float(pct):g}%")

    # ---------------------------------------------------------------- 6. sum insured cap
    si = D(str(member.sum_insured))
    if total > si:
        steps.append(Step("sum_insured_cap", f"Capped at sum insured INR {si:,.0f}", total, si, ["1.3"],
                          plan.clause("1.3").text if plan.clause("1.3") else ""))
        reasons.append("Capped at sum insured (clause 1.3)")
        total = si
        cite("1.3")

    # ---------------------------------------------------------------- decision
    if care == "daycare":
        type_line = f"Claim type: day-care ({care_why}; clause {plan.daycare.clause})"
        if daycare_free_room:
            type_line += ": room-rent limit and proportionate deduction not applied"
    else:
        type_line = "Claim type: inpatient"
    extra = dict(procedure_type=claim_type, rules_version=plan.rules_version, network=facts.network, open_items=open_items)

    cite("5.1") if np_total else None
    if reject_reason:
        cite(reject_clause or "5.2")
        steps.append(Step("eligibility", reject_reason, total, D(0), [reject_clause or "5.2"],
                          (plan.clause(reject_clause).text if plan.clause(reject_clause or "") else "")))
        for r in results:
            r.payable = D(0)
            r.reason = f"Not payable: {reject_reason}"
            r.clauses = [reject_clause or "5.2"]
        return Adjudication("reject", billed, 0, results, steps, [reject_reason, type_line], clauses, care, needs_review, citations, **extra)

    payable = int(total.quantize(D(1), rounding=ROUND_HALF_UP))
    # scale per-line payables to the final figure when a sub-limit / co-pay moved it (keeps lines additive)
    line_sum = sum((r.payable for r in results), D(0))
    if line_sum > 0 and abs(line_sum - total) > D("0.005"):
        scale = total / line_sum
        for r in results:
            if r.payable > 0:
                r.payable = r.payable * scale
                tag = "sub-limit/co-pay applied pro-rata"
                r.reason = f"{r.reason}; {tag}" if r.reason else tag
    if payable == 0:
        decision = "reject"
        reasons.append("Nothing payable under the policy terms")
    elif np_total == (billed - D(payable)) and billed > 0 and (np_total / billed) <= D(str(approve_tolerance)):
        decision = "approve"   # only non-payables came off, and they are immaterial
    elif billed - D(payable) <= D("0.5"):
        decision = "approve"
    else:
        decision = "partial"
    if not reasons:
        reasons.append("Payable as per policy")
    reasons.append(type_line)
    return Adjudication(decision, billed, payable, results, steps, reasons, clauses, care, needs_review, citations, **extra)
