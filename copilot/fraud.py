"""Fraud and quality signals.  All deterministic; every flag carries evidence (page + box) an officer can click.

The four flag names are the contract with the evaluation hook: duplicate_bill | impossible_dates | total_mismatch |
name_age_mismatch.  Anything softer (low OCR confidence, unrecognised line, document conflicts that do not
meet a flag's definition) is reported separately as a ``quality`` note and never becomes a fraud flag, to keep the
false-alarm rate down.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from .extract import DocResult
from .textutil import name_similarity, norm

NAME_STRICT = 82.0        # printed documents (bill, discharge summary, ID card, core record)
NAME_HANDWRITTEN = 70.0   # handwritten prescription / lab: OCR of handwriting is noisy (u<->v, l<->I)
AGE_TOLERANCE = 1         # years


@dataclass
class Flag:
    flag: str
    severity: str                 # high | medium
    detail: str
    clause: str = "7.4"
    evidence: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"flag": self.flag, "severity": self.severity, "detail": self.detail, "clause": self.clause, "evidence": self.evidence}


def _src(f: dict | None) -> dict | None:
    return f.get("src") if f else None


def _age_on(dob: date, on: date) -> int:
    return on.year - dob.year - ((on.month, on.day) < (dob.month, dob.day))


def _bill_key(no: str) -> str:
    """Bill numbers are OCR'd: O/0 and I/l/1 are interchangeable for matching purposes (same mapping on both sides)."""
    return norm(no).translate(str.maketrans({"o": "0", "i": "1", "l": "1"}))


def bill_fingerprints(docs: list[DocResult]) -> list[tuple[str, str, dict]]:
    """Keys used to recognise the *same bill* turning up on another claim."""
    out: list[tuple[str, str, dict]] = []
    for d in docs:
        if d.doc_type != "bill":
            continue
        no = d.fields.get("bill_no", {}).get("value")
        hosp = d.fields.get("hospital", {}).get("value", "")
        tot = d.fields.get("printed_total", {}).get("value")
        meta = {"bill_no": no, "hospital": hosp, "total": tot, "file": d.file}
        if no:
            out.append(("bill_no", _bill_key(no), meta))
        lines = "|".join(f"{norm(li['description'])}:{li['amount']}" for li in d.line_items)
        if lines:
            out.append(("bill_content", hashlib.sha256(f"{norm(hosp)}|{lines}".encode()).hexdigest(), meta))
    return out


def detect(docs: list[DocResult], extraction: dict, core: dict | None, store, claim_id: str, today: date,
           file_hashes: dict[str, str]) -> dict[str, Any]:
    flags: list[Flag] = []
    quality: list[dict] = []
    F = extraction["fields"]
    bills = [d for d in docs if d.doc_type == "bill"]
    dises = [d for d in docs if d.doc_type == "discharge"]
    ids = [d for d in docs if d.doc_type == "id"]

    # ------------------------------------------------------------- total_mismatch
    for b in bills:
        pt = b.fields.get("printed_total")
        if not pt or pt.get("value") is None or not b.line_items:
            continue
        s = round(sum(li["amount"] or 0 for li in b.line_items), 2)
        if abs(s - pt["value"]) > 0.5:
            flags.append(Flag("total_mismatch", "high",
                              f"Bill {b.fields.get('bill_no', {}).get('value', '?')}: printed total INR {pt['value']:,.0f} but the line items add up "
                              f"to INR {s:,.0f} (difference INR {pt['value'] - s:+,.0f})",
                              evidence=[_src(pt)] + [li["src"] for li in b.line_items][:1]))

    # ------------------------------------------------------------- impossible_dates
    def dates_from(docs_: list[DocResult], field_: str) -> list[tuple[date, DocResult, dict]]:
        out = []
        for d in docs_:
            f = d.fields.get(field_)
            if f and f.get("value"):
                try:
                    out.append((date.fromisoformat(f["value"]), d, f))
                except ValueError:
                    pass
        return out

    adm = dates_from(dises, "admission_date") + dates_from(bills, "admission_date")
    dis = dates_from(dises, "discharge_date") + dates_from(bills, "discharge_date")
    bdt = dates_from(bills, "bill_date")
    problems: list[tuple[str, list[dict]]] = []
    for a, da, fa in adm:
        for d_, dd, fd in dis:
            if d_ < a:
                problems.append((f"Discharge date {d_.isoformat()} is before admission date {a.isoformat()}", [_src(fa), _src(fd)]))
                break
        else:
            continue
        break
    # A date after the processing date is shown to the officer but is not a fraud flag: claims for the 2027 policy year can
    # reach us before the server's calendar does (test traffic, pre-dated scans), and "impossible" is reserved for dates
    # that contradict each other.
    for a, da, fa in adm:
        if a > today:
            quality.append({"type": "future_date", "detail": f"Admission date {a.isoformat()} is after the processing date {today.isoformat()}"})
            break
    for d_, dd, fd in dis:
        if d_ > today:
            quality.append({"type": "future_date", "detail": f"Discharge date {d_.isoformat()} is after the processing date {today.isoformat()}"})
            break
    for bd, db, fb in bdt:
        for a, da, fa in adm:
            if bd < a:
                problems.append((f"Bill dated {bd.isoformat()} is before the admission date {a.isoformat()}", [_src(fb), _src(fa)]))
                break
        else:
            continue
        break
    # lab sample collected after discharge
    for d in docs:
        if d.doc_type == "other" and "collected_date" in d.fields:
            try:
                cd = date.fromisoformat(d.fields["collected_date"]["value"])
            except (ValueError, TypeError):
                continue
            for d_, dd, fd in dis:
                if cd > d_:
                    problems.append((f"Lab sample collected {cd.isoformat()} after discharge {d_.isoformat()}", [_src(d.fields["collected_date"]), _src(fd)]))
                    break
    # length of stay vs. billed room-days: a tampered date shows up here even if both documents were edited consistently
    room = extraction.get("room") or {}
    if room.get("days") and adm and dis and not problems:
        nights = (dis[0][0] - adm[0][0]).days
        if nights >= 0 and abs(nights - room["days"]) > 1:
            quality.append({"type": "stay_vs_room_days", "detail": f"{nights} nights between admission and discharge but room billed for {room['days']} days"})
    if problems:
        flags.append(Flag("impossible_dates", "high", "; ".join(p[0] for p in problems), evidence=[e for p in problems for e in p[1] if e]))

    # ------------------------------------------------------------- name_age_mismatch
    name_issues: list[str] = []
    name_ev: list[dict] = []
    named: list[tuple[str, str, float, dict | None]] = []   # (doc type, name, threshold, src)
    for d in docs:
        f = d.fields.get("patient_name")
        if not f or not f.get("value"):
            continue
        thr = NAME_HANDWRITTEN if d.doc_type in ("prescription", "other") else NAME_STRICT
        named.append((d.doc_type, f["value"], thr, _src(f)))
    ref_name = core["member_name"] if core else None
    if ref_name:
        for t, n, thr, s in named:
            if name_similarity(n, ref_name) < thr:
                name_issues.append(f"{t} names '{n}' but the policy holder on record is '{ref_name}'")
                name_ev.append(s)
    else:
        printed = [x for x in named if x[0] not in ("prescription", "other")]
        for i in range(len(printed)):
            for j in range(i + 1, len(printed)):
                if name_similarity(printed[i][1], printed[j][1]) < NAME_STRICT:
                    name_issues.append(f"{printed[i][0]} '{printed[i][1]}' vs {printed[j][0]} '{printed[j][1]}'")
                    name_ev += [printed[i][3], printed[j][3]]
    # pairwise between documents too (core may itself be unavailable/stale)
    if ref_name:
        printed = [x for x in named if x[0] not in ("prescription", "other")]
        for i in range(len(printed)):
            for j in range(i + 1, len(printed)):
                if name_similarity(printed[i][1], printed[j][1]) < NAME_STRICT and not any(printed[i][1] in s for s in name_issues):
                    name_issues.append(f"{printed[i][0]} '{printed[i][1]}' vs {printed[j][0]} '{printed[j][1]}'")
                    name_ev += [printed[i][3], printed[j][3]]
    ages: list[tuple[str, int, dict | None]] = []
    for d in docs:
        f = d.fields.get("age")
        if f and isinstance(f.get("value"), int):
            ages.append((d.doc_type, f["value"], _src(f)))
    adm_date = adm[0][0] if adm else None
    ref_age = None
    if core and core.get("dob") and adm_date:
        ref_age = _age_on(date.fromisoformat(core["dob"]), adm_date)
    elif core and core.get("age") is not None:
        ref_age = core["age"]
    for t, a, s in ages:
        if ref_age is not None and abs(a - ref_age) > AGE_TOLERANCE:
            name_issues.append(f"{t} states age {a} but the member's age at admission is {ref_age} (core record)")
            name_ev.append(s)
    for i in range(len(ages)):
        for j in range(i + 1, len(ages)):
            if abs(ages[i][1] - ages[j][1]) > AGE_TOLERANCE:
                name_issues.append(f"{ages[i][0]} age {ages[i][1]} vs {ages[j][0]} age {ages[j][1]}")
                name_ev += [ages[i][2], ages[j][2]]
    for idd in ids:
        f = idd.fields.get("dob")
        if f and f.get("value") and core and core.get("dob") and f["value"] != core["dob"]:
            name_issues.append(f"ID card DOB {f['value']} differs from core record DOB {core['dob']}")
            name_ev.append(_src(f))
    if name_issues:
        flags.append(Flag("name_age_mismatch", "high", "; ".join(dict.fromkeys(name_issues)), evidence=[e for e in name_ev if e]))

    # ------------------------------------------------------------- duplicate_bill (across claims)
    fps = bill_fingerprints(docs)
    dups: list[dict] = []
    for kind, key, meta in fps:
        for hit in store.find_fingerprints(kind, key, claim_id):
            dups.append({"kind": kind, **hit})
    # identical page bytes already filed under a *different* claim
    for fname, h in file_hashes.items():
        for hit in store.find_fingerprints("file_sha", h, claim_id):
            dups.append({"kind": "file_sha", **hit, "file": fname})
    if dups:
        by_claim = sorted({d["claim_id"] for d in dups})
        flags.append(Flag("duplicate_bill", "high",
                          f"Same bill already submitted on claim {', '.join(by_claim)} "
                          f"(matched by {', '.join(sorted({d['kind'].replace('_', ' ') for d in dups}))})",
                          evidence=[{"claim_ids": by_claim}]))

    # ------------------------------------------------------------- quality notes (never fraud flags)
    for d in docs:
        if d.doc_type in ("bill", "discharge") and d.confidence < 0.7:
            quality.append({"type": "low_ocr_confidence", "detail": f"{d.file} read at {d.confidence:.0%} confidence", "page_id": d.page_id})
    if not bills:
        quality.append({"type": "missing_document", "detail": "no bill found among the uploaded pages"})
    if not dises:
        quality.append({"type": "missing_document", "detail": "no discharge summary found among the uploaded pages"})
    if not ids:
        quality.append({"type": "missing_document", "detail": "no member ID card found among the uploaded pages"})

    return {"flags": [f.to_dict() for f in flags], "quality": quality, "fingerprints": [(k, key) for k, key, _ in fps]}
