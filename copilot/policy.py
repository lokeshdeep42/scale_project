"""Policy wordings: parsed into clause-addressable text and machine-readable parameters.

Design: the numbers the rules engine uses (room-rent limits, sub-limits, co-pay, waiting
periods, the non-payable list) are *read out of the wording text itself* with narrow regexes,
and every parameter keeps the clause id + verbatim quote it came from.  That gives two things:

* every rupee of deduction can cite the exact policy sentence (explainability / audit);
* when Starr ships a new wording the parameters move with the document, not with the code.

A reviewed JSON overlay (``data/policy_overlay.json``) layers *change-request* rules on top of
the parsed wording (new claim types, extra co-pay rules).  Overlay rules carry their own clause
ids and quotes and are shown in the workbench exactly like wording clauses.

Rules are versioned by date.  The overlay's ``versions`` list holds rule sets with an
``effective_from`` date; a claim is adjudicated under the newest version whose date is on or before
its *admission* date (see ``RuleBook``).  The wording alone is version ``2026.0``.
"""
from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any

import pymupdf

PLAN_FILES = {
    "SMART": "smart_policy_wording.pdf",
    "FAMILY": "family_policy_wording.pdf",
    "SENIOR": "senior_policy_wording.pdf",
}

_CLAUSE_SPLIT = re.compile(r"(?:(?<=\s)|^)(\d{1,2}\.\d{1,2})\s+(?=[A-Z])")
_SECTION_TAIL = re.compile(r"\s+\d{1,2}\.\s+[A-Z][A-Za-z ]+$")


@dataclass
class Clause:
    id: str
    text: str
    source: str  # plan key or "overlay"

    def to_dict(self) -> dict:
        return {"id": self.id, "text": self.text, "source": self.source}


@dataclass
class Limit:
    """A money limit expressed either as a % of the sum insured or a flat INR amount."""

    pct_of_si: float | None = None
    inr: float | None = None
    clause: str = ""

    def resolve(self, sum_insured: float) -> float:
        if self.inr is not None:
            return float(self.inr)
        return float(sum_insured) * (self.pct_of_si or 0.0) / 100.0


@dataclass
class CopayRule:
    pct: float
    min_age: int | None  # None = applies to every admissible claim
    clause: str
    claim_types: list[str] | None = None  # None = every claim type
    label: str = ""
    network: bool | None = None           # None = any hospital; False = only non-network hospitals

    def applies(self, age: int | None, claim_type: str) -> bool:
        """Age / claim-type conditions.  The hospital-network condition is checked by the engine (it can be unknown)."""
        if self.claim_types is not None and claim_type not in self.claim_types:
            return False
        if self.min_age is None:
            return True
        return age is not None and age >= self.min_age


@dataclass
class DaycareRule:
    """Day-care claims (change request, policy year 2027): treatment finished within a day, no room stay."""

    clause: str
    markers: list[str]                    # phrases in the discharge summary that mark a day-care claim
    same_day: bool = True                 # admission date == discharge date also marks it
    room_rent_limit_applies: bool = False


@dataclass
class ClaimTypeRule:
    """A claim type added by overlay (change request).  See docs/CHANGE_REQUEST.md."""

    key: str
    label: str
    keywords: list[str]
    clause: str
    sublimit_inr: float | None = None
    sublimit_per: str | None = None          # "event" | "eye"
    waiting_months: int | None = None
    waiting_clause: str | None = None
    room_rent_limit_applies: bool = True
    extra_nonpayable: list[str] = field(default_factory=list)


@dataclass
class PlanRules:
    key: str
    title: str
    clauses: dict[str, Clause]
    room_normal: Limit
    room_icu: Limit
    cataract_limit_inr: float
    cataract_clause: str
    copay_rules: list[CopayRule]
    initial_wait_days: int
    initial_wait_clause: str
    specific_wait_months: int
    specific_wait_clause: str
    specific_wait_terms: list[str]
    nonpayable_terms: list[str]
    proportionate_terms: list[str]
    full_terms: list[str]
    claim_types: dict[str, ClaimTypeRule] = field(default_factory=dict)
    daycare: DaycareRule | None = None
    copay_cap_pct: float | None = None    # total co-pay never above this (None = no cap)
    rules_version: str = "2026.0"
    effective_from: date | None = None

    def clause(self, cid: str) -> Clause | None:
        return self.clauses.get(cid)

    def cite(self, cid: str) -> dict:
        c = self.clauses.get(cid)
        return {"clause": cid, "quote": c.text if c else "", "plan": self.key}


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def parse_clauses(text: str, source: str) -> dict[str, Clause]:
    flat = re.sub(r"\s+", " ", text).strip()
    parts = _CLAUSE_SPLIT.split(flat)
    out: dict[str, Clause] = {}
    # parts = [preamble, id, body, id, body, ...]
    for i in range(1, len(parts) - 1, 2):
        cid, body = parts[i], parts[i + 1].strip()
        body = _SECTION_TAIL.sub("", body).strip()
        out[cid] = Clause(cid, body, source)
    return out


def _split_list(s: str) -> list[str]:
    s = re.sub(r"\s+and\s+", ", ", s)
    return [x.strip(" .").lower() for x in s.split(",") if x.strip(" .")]


def _parse_limit(text: str, kind: str) -> Limit:
    # kind: "normal room" | "ICU"
    m = re.search(rf"(\d+(?:\.\d+)?)% of the sum insured per day for (?:a )?{kind}", text)
    if m:
        return Limit(pct_of_si=float(m.group(1)))
    m = re.search(rf"INR ([\d,]+) per day for (?:a )?{kind}", text)
    if m:
        return Limit(inr=_num(m.group(1)))
    raise ValueError(f"cannot parse room limit for {kind!r} from: {text[:120]}")


def parse_plan(key: str, title: str, text: str) -> PlanRules:
    clauses = parse_clauses(text, key)
    need = lambda cid: clauses[cid].text  # noqa: E731  (KeyError == malformed wording, fail loudly)

    c41 = need("4.1")
    room_normal = _parse_limit(c41, "normal room")
    room_icu = _parse_limit(c41, "ICU")
    room_normal.clause = room_icu.clause = "4.1"

    m = re.search(r"INR ([\d,]+) per eye", need("4.3"))
    cataract = _num(m.group(1))

    c61 = need("6.1")
    copays: list[CopayRule] = []
    if re.search(r"\bno co-payment\b", c61, re.I):
        pass
    else:
        m = re.search(r"co-payment of (\d+(?:\.\d+)?)%", c61, re.I)
        pct = float(m.group(1))
        ma = re.search(r"aged (\d+) or above", c61, re.I)
        copays.append(CopayRule(pct=pct, min_age=int(ma.group(1)) if ma else None, clause="6.1",
                                label="Co-pay"))

    m = re.search(r"within (\d+) days", need("3.1"))
    init_days = int(m.group(1))
    c32 = need("3.2")
    m = re.search(r"after (\d+) months", c32)
    spec_months = int(m.group(1))
    m = re.search(r"Treatment of (.+?) is payable only", c32)
    spec_terms = _split_list(m.group(1))

    c51 = need("5.1")
    m = re.search(r"not payable:\s*(.+?)\.?$", c51)
    nonpay = _split_list(m.group(1))

    c42 = need("4.2")
    m = re.search(r"and (.+?) are paid in the same proportion", c42)
    prop_terms = _split_list(m.group(1))
    m = re.search(r"\.\s*([A-Z][^.]*?) (?:are|is) not reduced", c42)
    full_terms = _split_list(m.group(1)) if m else []

    return PlanRules(
        key=key, title=title, clauses=clauses, room_normal=room_normal, room_icu=room_icu,
        cataract_limit_inr=cataract, cataract_clause="4.3", copay_rules=copays,
        initial_wait_days=init_days, initial_wait_clause="3.1",
        specific_wait_months=spec_months, specific_wait_clause="3.2", specific_wait_terms=spec_terms,
        nonpayable_terms=nonpay, proportionate_terms=prop_terms, full_terms=full_terms,
    )


def _pdf_text(path: Path) -> str:
    with pymupdf.open(path) as d:
        return "\n".join(p.get_text() for p in d)


def _apply_overlay(plans: dict[str, PlanRules], overlay: dict[str, Any]) -> None:
    """Merge change-request rules.  Overlay shape documented in docs/CHANGE_REQUEST.md."""
    for key, plan in plans.items():
        ov = overlay.get("plans", {}).get(key, {})
        shared = overlay.get("all_plans", {})
        for src in (shared, ov):
            for cid, c in (src.get("clauses") or {}).items():
                plan.clauses[cid] = Clause(cid, c, "overlay")
            for c in src.get("copay_rules") or []:
                plan.copay_rules.append(CopayRule(
                    pct=float(c["pct"]), min_age=c.get("min_age"), clause=c["clause"],
                    claim_types=c.get("claim_types"), label=c.get("label", "Co-pay"), network=c.get("network")))
            if src.get("copay_cap_pct") is not None:
                plan.copay_cap_pct = float(src["copay_cap_pct"])
            if src.get("daycare"):
                d = src["daycare"]
                plan.daycare = DaycareRule(clause=d["clause"], markers=[m.lower() for m in d.get("markers", [])],
                                           same_day=d.get("same_day", True),
                                           room_rent_limit_applies=d.get("room_rent_limit_applies", False))
            for t in src.get("claim_types") or []:
                ct = ClaimTypeRule(
                    key=t["key"], label=t["label"], keywords=[k.lower() for k in t["keywords"]],
                    clause=t["clause"], sublimit_inr=t.get("sublimit_inr"), sublimit_per=t.get("sublimit_per"),
                    waiting_months=t.get("waiting_months"), waiting_clause=t.get("waiting_clause"),
                    room_rent_limit_applies=t.get("room_rent_limit_applies", True),
                    extra_nonpayable=[x.lower() for x in t.get("extra_nonpayable", [])])
                plan.claim_types[ct.key] = ct
            plan.nonpayable_terms += [x.lower() for x in src.get("extra_nonpayable", [])]


@lru_cache(maxsize=4)
def load_plans(policies_dir: str, overlay_path: str | None = None) -> dict[str, PlanRules]:
    base = Path(policies_dir)
    plans: dict[str, PlanRules] = {}
    for key, fname in PLAN_FILES.items():
        text = _pdf_text(base / fname)
        title = text.strip().splitlines()[0].replace(": Policy Wording", "").strip()
        plans[key] = parse_plan(key, title, text)
    if overlay_path and Path(overlay_path).exists():
        _apply_overlay(plans, json.loads(Path(overlay_path).read_text(encoding="utf-8")))
    return plans


BASE_VERSION = "2026.0"


@dataclass
class RuleVersion:
    id: str
    effective_from: date | None
    label: str


class RuleBook:
    """The rule sets in force over time.  ``plans_on(d)`` returns the plans for a claim admitted on ``d``.

    Versions only ever *add* to the one before (overlay merge), and each version is built once and then
    shared read-only, so a claim already decided under one version is never touched by a later one.
    """

    def __init__(self, base: dict[str, PlanRules], versions: list[tuple[RuleVersion, dict[str, Any]]]):
        self.versions: list[RuleVersion] = [RuleVersion(BASE_VERSION, None, "Policy wording")]
        self._plans: dict[str, dict[str, PlanRules]] = {BASE_VERSION: base}
        prev = base
        for v, spec in sorted(versions, key=lambda x: x[0].effective_from):
            plans = copy.deepcopy(prev)
            _apply_overlay(plans, spec)
            for p in plans.values():
                p.rules_version, p.effective_from = v.id, v.effective_from
            self.versions.append(v)
            self._plans[v.id] = plans
            prev = plans

    def version_on(self, on: date | None) -> RuleVersion:
        current = self.versions[0]
        for v in self.versions[1:]:
            if on is not None and v.effective_from <= on:
                current = v
        return current

    def plans_on(self, on: date | None) -> dict[str, PlanRules]:
        return self._plans[self.version_on(on).id]

    def latest(self) -> dict[str, PlanRules]:
        return self._plans[self.versions[-1].id]


@lru_cache(maxsize=4)
def load_rulebook(policies_dir: str, overlay_path: str | None = None) -> RuleBook:
    base = load_plans(policies_dir, overlay_path)          # wording + any unversioned overlay rules
    versions: list[tuple[RuleVersion, dict[str, Any]]] = []
    if overlay_path and Path(overlay_path).exists():
        for v in json.loads(Path(overlay_path).read_text(encoding="utf-8")).get("versions", []):
            versions.append((RuleVersion(v["id"], date.fromisoformat(v["effective_from"]), v.get("label", v["id"])), v))
    return RuleBook(base, versions)


def plan_key_from_core(plan: str) -> str:
    p = (plan or "").upper().replace("STARR", "").replace("HEALTH", "").replace("CARE", "").replace("FLOATER", "")
    p = re.sub(r"[^A-Z]", "", p)
    for k in PLAN_FILES:
        if k in p or p in k and p:
            return k
    raise KeyError(f"unknown plan {plan!r}")
