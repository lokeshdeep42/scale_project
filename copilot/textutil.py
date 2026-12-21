"""Text normalisation helpers for noisy OCR output (missing spaces, O/0 and l/1 confusion, odd separators)."""
from __future__ import annotations

import re
from datetime import date

from rapidfuzz import fuzz



def norm(s: str) -> str:
    """lowercase alnum only: the key used for all fuzzy label / name comparisons"""
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def fix_digits(s: str) -> str:
    """Inside a token we know is numeric, repair common OCR letter/digit confusions."""
    return (s.replace("O", "0").replace("o", "0").replace("l", "1").replace("I", "1").replace("|", "1")
             .replace("S", "5").replace("B", "8").replace("Z", "2"))


_DATE_LOOSE = re.compile(r"([0-9OolI|SBZ]{4})\s*[-/.]\s*([0-9OolI|SBZ]{1,2})\s*[-/.]\s*([0-9OolI|SBZ]{1,2})")


def parse_date(s: str) -> date | None:
    m = _DATE_LOOSE.search(s or "")
    if not m:
        return None
    try:
        y, mo, d = (int(fix_digits(g)) for g in m.groups())
        return date(y, mo, d)
    except ValueError:
        return None


AMOUNT_RE = re.compile(r"(?<![A-Za-z])(\d[\d,;:.\s]*\d|\d)(?![A-Za-z])")


def parse_amount(s: str) -> float | None:
    """'1,07,800.00' '107,800.00' '3,100:00' '4; 300.00' -> float.  Amounts on the bills always carry two paise digits."""
    t = re.sub(r"(?i)\b(rs|inr)\b\.?|₹", " ", s.strip())
    m = re.search(r"\d[\d,;:.\sOolI|]*", t)
    if not m:
        return None
    raw = fix_digits(m.group(0)).strip(" ,;:.")
    pm = re.match(r"^([\d,;:.\s]*\d)[.,:;](\d{2})$", raw)
    if pm:
        whole, paise = pm.group(1), pm.group(2)
    else:
        whole, paise = raw, "00"
    digits = re.sub(r"\D", "", whole)
    if not digits:
        return None
    return float(f"{digits}.{paise}")


_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])")


def split_name(raw: str) -> str:
    """'VenkatPillai' / 'Dinesh.Naidu' / 'Dr.K.Raman' -> properly spaced title-cased name."""
    s = raw.strip().strip(":;,|")
    s = s.replace(".", " ").replace("_", " ")
    s = _CAMEL.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def name_key(s: str) -> str:
    return norm(s)


def name_similarity(a: str, b: str) -> float:
    """0-100, spacing/case/punctuation-insensitive."""
    ka, kb = name_key(a), name_key(b)
    if not ka or not kb:
        return 0.0
    return fuzz.ratio(ka, kb)


def sentence_case(s: str) -> str:
    s = s.strip()
    return s[:1].upper() + s[1:] if s else s
