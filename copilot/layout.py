"""Geometry-aware reading of OCR output.

OCR engines return boxes in detector order, which on forms interleaves labels and values.
We rebuild *rows* from the boxes' y-centres and then read ``label -> value`` pairs from the geometry
(same row, to the right of the label), which is what makes the template-style hospital documents
tractable without a language model.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from rapidfuzz import fuzz

from .ocr import OcrLine, PageImage
from .textutil import norm


@dataclass
class Row:
    items: list[OcrLine]
    yc: float
    h: float

    @property
    def text(self) -> str:
        return " ".join(i.text for i in self.items)


def deskew(page: PageImage) -> float:
    """Estimate page rotation from long text boxes and store de-skewed centres on every line.

    Phone photos are a few degrees off; without this a label and its value land in different 'rows'.
    Returns the estimated angle in degrees.
    """
    import math
    import statistics
    long_ = [l.angle for l in page.lines if (l.bbox[2] - l.bbox[0]) > 2.2 * (l.bbox[3] - l.bbox[1]) and abs(l.angle) < 20]
    if not page.lines:
        return 0.0
    theta = statistics.median(long_) if len(long_) >= 3 else 0.0
    if abs(theta) < 0.25:
        for l in page.lines:
            l.xd = l.yd = None
        return 0.0
    c, s_ = math.cos(math.radians(theta)), math.sin(math.radians(theta))
    for l in page.lines:
        x, y = (l.bbox[0] + l.bbox[2]) / 2, (l.bbox[1] + l.bbox[3]) / 2
        l.xd, l.yd = x * c + y * s_, -x * s_ + y * c
    return theta


def build_rows(lines: list[OcrLine], tol: float = 0.55) -> list[Row]:
    rows: list[Row] = []
    for it in sorted(lines, key=lambda l: l.yc):
        if rows and abs(it.yc - rows[-1].yc) < tol * max(it.h, rows[-1].h):
            r = rows[-1]
            r.items.append(it)
            r.yc = sum(i.yc for i in r.items) / len(r.items)
            r.h = max(r.h, it.h)
        else:
            rows.append(Row([it], it.yc, it.h))
    for r in rows:
        r.items.sort(key=lambda i: i.xc)
    return rows


@dataclass
class Found:
    value: str
    conf: float
    bbox: list[float]
    label: str = ""
    raw_line: str = ""

    def src(self, page: PageImage) -> dict:
        return {"page_id": page.page_id, "file": page.file, "page_no": page.page_no, "bbox": [round(v, 1) for v in self.bbox],
                "text": self.raw_line or self.value}


def _union(b1: list[float], b2: list[float]) -> list[float]:
    return [min(b1[0], b2[0]), min(b1[1], b2[1]), max(b1[2], b2[2]), max(b1[3], b2[3])]


def label_score(text: str, label: str) -> float:
    """How well does the *beginning* of an OCR box match ``label``?  (both normalised)"""
    t, l = norm(text), norm(label)
    if not t or not l:
        return 0.0
    head = t[: len(l) + 2]
    return max(fuzz.ratio(head, l), fuzz.ratio(t[: len(l)], l))


def find_value(page: PageImage, rows: list[Row], labels: list[str], *, min_score: float = 80,
               allow_below: bool = False) -> Found | None:
    """Locate ``label: value`` on a page.

    Handles three layouts: value inside the same box ("Name:Venkat Pillai"), value in the next box on the same row
    ("Name:" | "Venkat Pillai"), and (opt-in) value on the row below.
    """
    best: tuple[float, Found] | None = None
    for ri, row in enumerate(rows):
        for ii, it in enumerate(row.items):
            for label in labels:
                sc = label_score(it.text.split(":")[0] if ":" in it.text else it.text, label)
                if sc < min_score and ":" not in it.text:
                    sc = max(sc, 0)
                if sc < min_score:
                    continue
                value = ""
                bbox = it.bbox
                conf = it.conf
                if ":" in it.text and it.text.split(":", 1)[1].strip():
                    value = it.text.split(":", 1)[1].strip()
                else:
                    nxt = [x for x in row.items[ii + 1:]]
                    if nxt:
                        value = nxt[0].text.strip()
                        bbox = _union(it.bbox, nxt[0].bbox)
                        conf = min(conf, nxt[0].conf)
                    elif allow_below and ri + 1 < len(rows):
                        below = rows[ri + 1].items[0]
                        value, bbox, conf = below.text.strip(), _union(it.bbox, below.bbox), min(conf, below.conf)
                if value and (best is None or sc > best[0]):
                    best = (sc, Found(value, conf, bbox, label, " ".join([it.text] + [value] if value not in it.text else [it.text])))
    return best[1] if best else None


def page_norm_text(page: PageImage) -> str:
    return norm(" ".join(l.text for l in page.lines))
