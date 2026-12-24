"""Turn per-page DocResults into one claim-level view (the 'extraction record').

* identical pages (same file bytes, or same bill number / IP number) are collapsed - a re-sent page is not fraud;
* each claim-level field is chosen by source priority and keeps its source box;
* where documents disagree the alternatives are kept in ``conflicts`` so the officer can see them.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from .extract import DocResult
from .textutil import name_similarity, norm

# who do we trust most for each field when several documents carry it
PRIORITY = {
    "patient_name": ["bill", "discharge", "id", "prescription", "other"],
    "admission_date": ["discharge", "bill"],
    "discharge_date": ["discharge", "bill"],
    "diagnosis": ["discharge"],
}


def _iso(d: str | None) -> date | None:
    try:
        return date.fromisoformat(d) if d else None
    except ValueError:
        return None


def dedupe_docs(docs: list[DocResult], file_hashes: dict[str, str]) -> tuple[list[DocResult], list[dict]]:
    """Drop duplicate pages.  Returns (kept, dropped-with-reason)."""
    kept: list[DocResult] = []
    dropped: list[dict] = []
    seen_hash: dict[str, DocResult] = {}
    seen_key: dict[tuple, DocResult] = {}
    for d in docs:
        h = file_hashes.get(d.file)
        if h and (h, d.page_no) in seen_hash:
            dropped.append({"file": d.file, "page_no": d.page_no, "reason": "identical page already received",
                            "same_as": seen_hash[(h, d.page_no)].file})
            continue
        key = None
        if d.doc_type == "bill" and d.fields.get("bill_no", {}).get("value"):
            key = ("bill", norm(d.fields["bill_no"]["value"]))
        elif d.doc_type == "discharge" and d.fields.get("ip_no", {}).get("value"):
            key = ("discharge", norm(d.fields["ip_no"]["value"]))
        if key and key in seen_key:
            other = seen_key[key]
            dropped.append({"file": d.file, "page_no": d.page_no, "reason": f"same {key[0]} number as {other.file}", "same_as": other.file})
            if d.confidence > other.confidence:   # keep the better read
                kept[kept.index(other)] = d
                seen_key[key] = d
            continue
        if h:
            seen_hash[(h, d.page_no)] = d
        if key:
            seen_key[key] = d
        kept.append(d)
    return kept, dropped


def _pick(docs: list[DocResult], field: str, order: list[str]) -> tuple[dict | None, list[dict]]:
    cands = []
    for t in order:
        for d in docs:
            if d.doc_type == t and field in d.fields and d.fields[field].get("value") not in (None, ""):
                cands.append((t, d.fields[field]))
    if not cands:
        return None, []
    first = cands[0][1]
    alts = [{"doc_type": t, "value": f["value"], "src": f.get("src")} for t, f in cands[1:] if f["value"] != first["value"]]
    return first, alts


def assemble(docs: list[DocResult], core: dict | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"fields": {}, "conflicts": {}, "docs": [d.to_dict() for d in docs]}
    fields = out["fields"]
    for fname, order in PRIORITY.items():
        f, alts = _pick(docs, fname, order)
        if f:
            fields[fname] = dict(f)
        if alts:
            out["conflicts"][fname] = alts

    # canonical spelling of the member name: documents are OCR'd, the core record is authoritative.  Snap only when
    # the two are the same name modulo OCR noise (spacing, I/l) - a genuinely different name stays different.
    if core and "patient_name" in fields:
        sim = name_similarity(fields["patient_name"]["value"], core["member_name"])
        fields["patient_name"]["core_similarity"] = round(sim, 1)
        if sim >= 85:
            fields["patient_name"]["raw"] = fields["patient_name"]["value"]
            fields["patient_name"]["value"] = core["member_name"]

    bills = [d for d in docs if d.doc_type == "bill"]
    items: list[dict] = []
    for b in bills:
        for li in b.line_items:
            items.append({**li, "bill_no": b.fields.get("bill_no", {}).get("value")})
    total = round(sum(li["amount"] or 0 for li in items), 2)
    fields["total_billed"] = {"value": total, "conf": min([li["conf"] for li in items] or [0.0]),
                              "derived": "sum of bill line items",
                              "sources": [li["src"] for li in items]}
    out["line_items"] = items
    printed = [b.fields["printed_total"] for b in bills if "printed_total" in b.fields]
    out["printed_totals"] = [{"value": p["value"], "src": p.get("src")} for p in printed]
    rooms = [b.fields["room"]["value"] for b in bills if "room" in b.fields and isinstance(b.fields["room"].get("value"), dict)]
    out["room"] = rooms[0] if rooms else {}
    dis = [d for d in docs if d.doc_type == "discharge"]
    # Documents that show a discharge date *before* admission are tampered/mis-keyed (and flagged elsewhere).  The reported
    # discharge date is then the one implied by the billed room-days, clearly marked as inferred, with the documents' value kept.
    adm_d, dis_d = _iso(fields.get("admission_date", {}).get("value")), _iso(fields.get("discharge_date", {}).get("value"))
    days = out["room"].get("days") if out["room"] else None
    if adm_d and dis_d and dis_d < adm_d and days and 0 < days < 60:
        original = dict(fields["discharge_date"])
        out["conflicts"].setdefault("discharge_date", []).append({"doc_type": "documents", "value": original["value"], "src": original.get("src")})
        fields["discharge_date"] = {**original, "value": (adm_d + timedelta(days=days)).isoformat(), "conf": min(original.get("conf", 0.5), 0.5),
                                    "inferred": f"admission + {days} billed room day(s); documents state {original['value']}, which is before admission"}
    out["procedure"] = dis[0].fields.get("procedure", {}).get("value", "") if dis else ""
    out["history"] = dis[0].fields.get("history", {}).get("value", "") if dis else ""
    care = next((d.fields["care_note"] for d in dis if d.fields.get("care_note", {}).get("value")), None)
    out["care_note"] = care["value"] if care else ""
    out["care_note_src"] = care.get("src") if care else None
    hosp = next((d.fields["hospital"]["value"] for t in ("bill", "discharge") for d in docs
                 if d.doc_type == t and d.fields.get("hospital", {}).get("value")), "")
    out["hospital"] = hosp
    out["bill_numbers"] = [b.fields.get("bill_no", {}).get("value") for b in bills]
    out["doc_types"] = [d.doc_type for d in docs]
    return out
