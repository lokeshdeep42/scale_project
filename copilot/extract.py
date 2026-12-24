"""Page classification and structured field extraction.

Pure-Python, geometry-driven (see layout.py).  Output is a ``DocResult`` per page where *every* field carries
its source page + bounding box + OCR confidence, so the workbench can highlight it and the confidence can
route a page to an officer when it is low.

An optional vision-LLM pass (llm.py) can re-read pages whose confidence is low or whose arithmetic does not
close; its answers are accepted only when they agree with the arithmetic checks - never blindly.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from rapidfuzz import fuzz, process

from .layout import Found, Row, build_rows, deskew, find_value, page_norm_text
from .ocr import OcrLine, PageImage
from .textutil import norm, parse_amount, parse_date, split_name

DOC_TYPES = ("bill", "discharge", "prescription", "id", "other")

# Canonical diagnoses seen in the claims pack + wording (used to restore spaces OCR dropped).  Unknown
# diagnoses fall through to a generic word-segmentation so the list is a helper, not a limit.
KNOWN_DIAGNOSES = [
    "Dengue fever", "Pneumonia", "Typhoid fever", "Acute appendicitis", "Fracture of radius", "Cataract",
    "Inguinal hernia", "Knee replacement", "Hysterectomy", "Kidney stones", "Gastroenteritis", "Malaria",
    "Urinary tract infection", "Viral fever", "Fracture of femur", "Appendicitis", "Cholecystitis",
    "Chikungunya", "Jaundice", "Asthma", "Diabetic ketoacidosis", "Myocardial infarction", "Normal delivery",
    "Caesarean section", "Hypertension", "Tonsillitis", "Bronchitis", "Cellulitis",
]


@dataclass
class DocResult:
    doc_type: str
    page_id: str
    file: str
    page_no: int
    fields: dict[str, dict] = field(default_factory=dict)
    line_items: list[dict] = field(default_factory=list)
    confidence: float = 0.0
    class_conf: float = 0.0
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"doc_type": self.doc_type, "page_id": self.page_id, "file": self.file, "page_no": self.page_no,
                "fields": self.fields, "line_items": self.line_items, "confidence": round(self.confidence, 3),
                "class_conf": round(self.class_conf, 3), "notes": self.notes}


# ------------------------------------------------------------------------------------ classification

_CLASS_CUES = {
    "bill": ("finalbill", "invoice", "billno", "particulars", "billdate"),
    "discharge": ("dischargesummary", "dateofadmission", "dateofdischarge", "courseinhospital", "treatingdoctor"),
    "prescription": ("rx", "mbbs", "tab", "cap", "syp"),
    "id": ("starrhealthinsurance", "member", "suminsured", "plan", "dob"),
}


def classify_page(page: PageImage) -> tuple[str, float]:
    t = page_norm_text(page)
    if not t:
        return "other", 0.0
    score = {}
    for cls, cues in _CLASS_CUES.items():
        hits = 0
        for c in cues:
            if c in t:
                hits += 1
            elif len(c) >= 6 and fuzz.partial_ratio(c, t) >= 86:
                hits += 0.8
        score[cls] = hits / len(cues)
    # strong single cues beat counting (OCR may drop words)
    if "dischargesummary" in t or fuzz.partial_ratio("dischargesummary", t) > 88:
        score["discharge"] += 1
    if "finalbill" in t or "invoice" in t:
        score["bill"] += 1
    if "starrhealthinsurance" in t or fuzz.partial_ratio("starrhealthinsurance", t) > 88:
        score["id"] += 1
    if re.search(r"\brx\b", " ".join(l.text.lower() for l in page.lines)) or "rx" in {norm(l.text)[:2] for l in page.lines}:
        score["prescription"] += 0.6
    cls = max(score, key=score.get)
    best = score[cls]
    if best < 0.45:
        return "other", min(1.0, best)
    return cls, min(1.0, best / 1.6)


# ------------------------------------------------------------------------------------ small parsers

def _fld(value, found: Found | None, page: PageImage, raw: str | None = None, conf: float | None = None) -> dict:
    d = {"value": value, "conf": round(conf if conf is not None else (found.conf if found else 0.0), 3)}
    if found:
        d["src"] = found.src(page)
        d["raw"] = raw if raw is not None else found.value
    return d


def clean_diagnosis(raw: str) -> str:
    s = re.sub(r"\([^)]*\)?", "", raw)          # strip ICD code (A90) incl. OCR-damaged "(Ag0)"
    s = re.sub(r"\s+", " ", s).strip(" .:-")
    key = norm(s)
    if not key:
        return s
    m = process.extractOne(key, {d: norm(d) for d in KNOWN_DIAGNOSES}, scorer=fuzz.ratio, score_cutoff=82)
    if m:
        return m[2]
    s = split_name(s) if " " not in s else s
    return s[:1].upper() + s[1:]


def _clean_hospital(s: str) -> str:
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = s.replace("Hospita!", "Hospital").replace("Ctinic", "Clinic")
    return re.sub(r"\s+", " ", s).strip()


def _first_row_text(rows: list[Row]) -> tuple[str, Found | None]:
    if not rows:
        return "", None
    r = rows[0]
    it = max(r.items, key=lambda i: i.h)
    return _clean_hospital(it.text), Found(it.text, it.conf, it.bbox, "hospital", it.text)


def parse_age_sex(raw: str) -> tuple[int | None, str | None]:
    m = re.search(r"(\d{1,3})", raw)
    sx = re.search(r"\b([MFmf])\b|/\s*([MFmf])\s*$|\s([MFmf])$", raw)
    sex = next((g for g in (sx.groups() if sx else ()) if g), None)
    return (int(m.group(1)) if m else None), (sex.upper() if sex else None)


def parse_room(raw: str) -> dict:
    n = raw
    out: dict = {"text": raw, "type": "icu" if re.search(r"icu|intensive", n, re.I) else "normal"}
    m = re.search(r"[@Rr][sS]?\.?\s*([\d][\d,.\s]*)\s*/\s*day", n.replace("@", " @ "))
    if not m:
        m = re.search(r"(\d[\d,.\s]*)\s*/\s*day", n)
    if m:
        out["rate"] = float(re.sub(r"\D", "", m.group(1)) or 0) or None
    d = re.search(r"day\s*\D{0,3}\s*(\d{1,3})\s*$", n.strip())
    if d:
        out["days"] = int(d.group(1))
    return out


# ------------------------------------------------------------------------------------ bill

def _table_items(page: PageImage, rows: list[Row]) -> tuple[list[dict], dict | None, list[str]]:
    """Return (line items, printed total {amount, src}, notes)."""
    notes: list[str] = []
    W = page.width
    lines = page.lines
    # table region: below the "Particulars"/"Amount" header, above "Authorised signatory"
    hdrs = [l for l in lines if norm(l.text).startswith(("particulars", "amount"))]
    hdr_y = max([l.yc for l in hdrs] or [0])
    hdr_h = max([l.h for l in hdrs] or [0])
    sig_y = min([l.yc for l in lines if norm(l.text).startswith("authoris")] or [page.height * 2])
    region = [l for l in lines if l.yc > hdr_y + 0.3 * hdr_h and l.yc < sig_y - 0.2 * hdr_h]
    amounts = [l for l in region if l.xc > 0.55 * W and parse_amount(l.text) is not None and re.search(r"\d", l.text)]
    descs = [l for l in region if l.xc <= 0.55 * W and re.search(r"[A-Za-z]{3,}", l.text)
             and not norm(l.text).startswith(("particulars", "amount"))]
    total_desc = next((d for d in descs if norm(d.text).startswith("total")), None)
    items_desc = [d for d in descs if d is not total_desc]
    amounts.sort(key=lambda l: l.yc)
    items_desc.sort(key=lambda l: l.yc)
    # right-hand amounts that sit on/under the TOTAL row
    printed_total = None
    if total_desc is not None and amounts:
        tot = min(amounts, key=lambda a: abs(a.yc - total_desc.yc))
        # the total is the lowest amount; guard against mis-pairing when OCR dropped a row
        lowest = amounts[-1]
        tot = lowest if abs(lowest.yc - total_desc.yc) <= abs(tot.yc - total_desc.yc) + 0.6 * total_desc.h else tot
        printed_total = {"amount": parse_amount(tot.text), "bbox": _bb(total_desc, tot), "conf": min(tot.conf, total_desc.conf),
                         "text": f"{total_desc.text} {tot.text}"}
        amounts = [a for a in amounts if a is not tot]
    elif amounts:
        tot = amounts[-1]
        printed_total = {"amount": parse_amount(tot.text), "bbox": tot.bbox, "conf": tot.conf, "text": tot.text}
        amounts = amounts[:-1]
        notes.append("no TOTAL label found; lowest amount taken as total")

    items: list[dict] = []
    if len(items_desc) == len(amounts):
        pairs = list(zip(items_desc, amounts))
    else:
        notes.append(f"description/amount count differ ({len(items_desc)} vs {len(amounts)}); matched by nearest row")
        pairs = []
        used: set[int] = set()
        for d in items_desc:
            cand = sorted(((abs(a.yc - d.yc), i) for i, a in enumerate(amounts) if i not in used))
            if cand and cand[0][0] < 1.2 * max(d.h, 1):
                used.add(cand[0][1])
                pairs.append((d, amounts[cand[0][1]]))
        # amounts whose description OCR missed entirely are still money on the bill: keep them, flagged
        for i, a in enumerate(amounts):
            if i not in used:
                pairs.append((OcrLine("(unreadable description)", [0, a.bbox[1], a.bbox[0], a.bbox[3]], 0.0), a))
        pairs.sort(key=lambda p: p[1].yc)
    for d, a in pairs:
        items.append({"description": _tidy_desc(d.text), "amount": parse_amount(a.text), "conf": round(min(d.conf, a.conf), 3),
                      "raw_amount": a.text, "src": {"page_id": page.page_id, "file": page.file, "page_no": page.page_no,
                                                    "bbox": [round(v, 1) for v in _bb(d, a)], "text": f"{d.text} {a.text}"}})
    return items, printed_total, notes


def _bb(a: OcrLine, b: OcrLine) -> list[float]:
    return [min(a.bbox[0], b.bbox[0]), min(a.bbox[1], b.bbox[1]), max(a.bbox[2], b.bbox[2]), max(a.bbox[3], b.bbox[3])]


_DESC_FIX = {
    "gioves": "Gloves", "gloves": "Gloves", "consumables": "Consumables", "pharmacy": "Pharmacy", "diagnostics": "Diagnostics",
    "roomrent": "Room rent", "nursingcharges": "Nursing charges", "doctorvisitcharges": "Doctor visit charges",
    "surgeonfees": "Surgeon fees", "anaesthetistfees": "Anaesthetist fees", "otcharges": "OT charges", "implants": "Implants",
    "admissionkit": "Admission kit", "toiletries": "Toiletries", "attendantcharges": "Attendant charges",
    "documentationcharges": "Documentation charges", "dietchargesforattendant": "Diet charges for attendant",
    "telephonecharges": "Telephone charges", "cosmeticcharges": "Cosmetic charges",
}


def _tidy_desc(s: str) -> str:
    key = norm(s)
    if key in _DESC_FIX:
        return _DESC_FIX[key]
    m = process.extractOne(key, list(_DESC_FIX), scorer=fuzz.ratio, score_cutoff=84)
    if m:
        return _DESC_FIX[m[0]]
    return re.sub(r"\s+", " ", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)).strip()


def extract_bill(page: PageImage, rows: list[Row]) -> DocResult:
    r = DocResult("bill", page.page_id, page.file, page.page_no)
    hosp, hf = _first_row_text(rows)
    r.fields["hospital"] = _fld(hosp, hf, page)
    for key, labels in {"bill_no": ["Bill No"], "bill_date": ["Bill Date"], "policy_number": ["Policy No"],
                        "admission_date": ["Admitted"], "discharge_date": ["Discharged"]}.items():
        f = find_value(page, rows, labels)
        if not f:
            continue
        if key.endswith("_date"):
            dt = parse_date(f.value)
            r.fields[key] = _fld(dt.isoformat() if dt else None, f, page)
        elif key == "policy_number":
            r.fields[key] = _fld(re.sub(r"[^A-Z0-9]", "", f.value.upper().replace("O", "0") if re.match(r"^STH", f.value.upper()) else f.value.upper()), f, page)
        else:
            r.fields[key] = _fld(f.value.strip(), f, page)
    f = find_value(page, rows, ["Patient"])
    if f:
        r.fields["patient_name"] = _fld(split_name(f.value), f, page)
    f = find_value(page, rows, ["Age / Sex", "Age Sex"])
    if f:
        age, sex = parse_age_sex(f.value)
        r.fields["age"] = _fld(age, f, page)
        r.fields["sex"] = _fld(sex, f, page)
    f = find_value(page, rows, ["Room"], min_score=90)
    if f:
        room = parse_room(f.value)
        r.fields["room"] = _fld(room, f, page)
    items, tot, notes = _table_items(page, rows)
    r.line_items, r.notes = items, notes
    if tot:
        r.fields["printed_total"] = {"value": tot["amount"], "conf": round(tot["conf"], 3), "raw": tot["text"],
                                      "src": {"page_id": page.page_id, "file": page.file, "page_no": page.page_no,
                                              "bbox": [round(v, 1) for v in tot["bbox"]], "text": tot["text"]}}
    return r


# ------------------------------------------------------------------------------------ discharge summary

def extract_discharge(page: PageImage, rows: list[Row]) -> DocResult:
    r = DocResult("discharge", page.page_id, page.file, page.page_no)
    hosp, hf = _first_row_text(rows)
    r.fields["hospital"] = _fld(hosp, hf, page)
    spec = {"patient_name": ["Name"], "age": ["Age"], "ip_no": ["IP No"], "admission_date": ["Date of admission"],
            "discharge_date": ["Date of discharge"], "diagnosis": ["Diagnosis"], "procedure": ["Procedure"], "doctor": ["Treating doctor"]}
    for key, labels in spec.items():
        f = find_value(page, rows, labels, min_score=82)
        if not f:
            continue
        if key.endswith("_date"):
            dt = parse_date(f.value)
            r.fields[key] = _fld(dt.isoformat() if dt else None, f, page)
        elif key == "patient_name":
            r.fields[key] = _fld(split_name(f.value), f, page)
        elif key == "age":
            a, _ = parse_age_sex(f.value)
            r.fields[key] = _fld(a, f, page)
        elif key == "diagnosis":
            r.fields[key] = _fld(clean_diagnosis(f.value), f, page)
            icd = re.search(r"\(([A-Za-z]\d[\w.]*)\)", f.value)
            if icd:
                r.fields["icd"] = _fld(icd.group(1), f, page)
        elif key == "procedure":
            r.fields[key] = _fld(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", f.value).strip(), f, page)
        else:
            r.fields[key] = _fld(split_name(f.value), f, page)
    # admission type: a line that says the treatment was a day-care procedure (rules version 2027.1 reads it)
    care = [l for l in page.lines if "daycare" in norm(l.text)]
    if care:
        c = care[0]
        r.fields["care_note"] = {"value": c.text.split(":", 1)[-1].strip() or c.text, "conf": round(c.conf, 3),
                                 "src": {"page_id": page.page_id, "file": page.file, "page_no": page.page_no, "bbox": [round(v, 1) for v in c.bbox], "text": c.text}}
    # free-text: history + course (used for accident detection / eligibility, never for amounts)
    hist = [l for l in page.lines if norm(l.text).startswith("history")]
    if hist:
        h = hist[0]
        r.fields["history"] = {"value": h.text.split(":", 1)[-1].strip(), "conf": round(h.conf, 3),
                               "src": {"page_id": page.page_id, "file": page.file, "page_no": page.page_no, "bbox": [round(v, 1) for v in h.bbox], "text": h.text}}
    return r


# ------------------------------------------------------------------------------------ prescription / ID / other

def extract_prescription(page: PageImage, rows: list[Row]) -> DocResult:
    r = DocResult("prescription", page.page_id, page.file, page.page_no)
    f = find_value(page, rows, ["Name"], min_score=85)
    if f:
        r.fields["patient_name"] = _fld(split_name(f.value), f, page, conf=f.conf * 0.9)  # handwriting: discount
    f = find_value(page, rows, ["Date"], min_score=88)
    if f:
        dt = parse_date(f.value)
        r.fields["date"] = _fld(dt.isoformat() if dt else None, f, page)
    if rows:
        r.fields["doctor"] = _fld(split_name(rows[0].items[0].text), Found(rows[0].items[0].text, rows[0].items[0].conf, rows[0].items[0].bbox), page)
    drugs = [l.text for l in page.lines if re.match(r"^\s*rx\b", l.text, re.I) or norm(l.text).startswith("rx")]
    r.fields["drug_count"] = {"value": len(drugs), "conf": 0.5}
    return r


def extract_id(page: PageImage, rows: list[Row]) -> DocResult:
    r = DocResult("id", page.page_id, page.file, page.page_no)
    f = find_value(page, rows, ["Member"], min_score=85)
    if f:
        r.fields["patient_name"] = _fld(split_name(f.value), f, page)
    f = find_value(page, rows, ["Policy No"])
    if f:
        r.fields["policy_number"] = _fld(re.sub(r"\s", "", f.value.upper()), f, page)
    f = find_value(page, rows, ["Plan"], min_score=88)
    if f:
        r.fields["plan"] = _fld(re.sub(r"(?<=[a-z])(?=[A-Z])", " ", f.value).strip(), f, page)
    f = find_value(page, rows, ["DOB"], min_score=88)
    if f:
        dt = parse_date(f.value)
        r.fields["dob"] = _fld(dt.isoformat() if dt else None, f, page)
    f = find_value(page, rows, ["Sum insured"], min_score=85)
    if f:
        r.fields["sum_insured"] = _fld(parse_amount(f.value), f, page)
    return r


def _plausible_name(s: str) -> bool:
    t = (s or "").strip()
    return len(t) >= 3 and sum(ch.isdigit() for ch in t) == 0 and len(re.findall(r"[A-Za-z]", t)) >= 3


def extract_other(page: PageImage, rows: list[Row]) -> DocResult:
    r = DocResult("other", page.page_id, page.file, page.page_no)
    txt = page_norm_text(page)
    if "haemoglobin" in txt or "platelets" in txt or "diagnosticslab" in txt:
        r.notes.append("laboratory report")
        for l in rows[0].items[:1] if rows else []:
            r.fields["lab"] = {"value": l.text, "conf": round(l.conf, 3)}
        f = find_value(page, rows, ["Patient"], min_score=85)
        if f:
            val = re.split(r"\s*c\w{0,3}ected\s*:?", f.value, maxsplit=1, flags=re.I)[0]
            if _plausible_name(val):                 # a date or digits in the "name" means the label split failed: say nothing
                r.fields["patient_name"] = _fld(split_name(val), f, page)
            else:
                r.notes.append("lab patient name unreadable")
            d = parse_date(f.value)
            if d:
                r.fields["collected_date"] = _fld(d.isoformat(), f, page)
    return r


_EXTRACTORS = {"bill": extract_bill, "discharge": extract_discharge, "prescription": extract_prescription, "id": extract_id,
               "other": extract_other}


def extract_page(page: PageImage) -> DocResult:
    deskew(page)
    cls, cconf = classify_page(page)
    res = None
    rows = build_rows(page.lines)
    res = _EXTRACTORS[cls](page, rows)
    res.class_conf = cconf
    confs = [f.get("conf", 0) for f in res.fields.values() if isinstance(f, dict) and f.get("value") not in (None, "")]
    confs += [li["conf"] for li in res.line_items]
    res.confidence = (sum(confs) / len(confs)) if confs else 0.0
    return res
