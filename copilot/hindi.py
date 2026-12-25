"""Optional reader for pages the local OCR cannot read: handwritten (or printed) Hindi.

Off by default (``HINDI_READER=none``).  ``HINDI_READER=sarvam`` + ``SARVAM_API_KEY`` sends *only* the page images that
``needs_reading`` picks to Sarvam's Document AI, an external service (see docs/HINDI.md for what that means for residency).

The reading is advisory.  It is shown to the officer next to the page and is searchable in the claim chat, but it is never an
input to the fraud checks, the rules engine or the payable amount, so switching it on cannot change a decision.
A failed reading never fails a claim either: the page is reported as unread and the rest proceeds.
"""
from __future__ import annotations

import html
import json
import logging
import re
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Callable, Protocol

import requests
from PIL import Image

from .ocr import PageImage

log = logging.getLogger("copilot.hindi")

LOW_CONF = 0.8            # local OCR line confidence below this = "could not really read it"
DEVANAGARI = re.compile(r"[\u0900-\u097f]")
_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


class HindiReader(Protocol):
    name: str

    def read(self, image_path: str) -> list[dict]:
        """Return text blocks ``[{"text", "bbox_norm": [x0, y0, x1, y1] in 0..1 | None}]`` in reading order; raise on failure."""


class ReaderError(Exception):
    pass


# ------------------------------------------------------------------------------------------- which pages

def needs_reading(page: PageImage) -> bool:
    """Did the local (Latin-script) OCR fail on this page?

    Counts the lines under 80% confidence plus the lines that were found but not readable at all.  Measured on the claims
    pack: English pages, handwriting and phone photos included, have at most one; the Hindi pages tried have two or more.  A
    page with ink on it but no line at all counts as unread too.
    """
    if page.lines or page.unread:
        return sum(l.conf < LOW_CONF for l in page.lines) + len(page.unread) >= 2
    try:
        with Image.open(page.image_path) as im:
            hist = im.convert("L").histogram()
    except OSError:
        return False
    return sum(hist[:110]) > 0.003 * sum(hist)


# ------------------------------------------------------------------------------------------- Sarvam client

class SarvamReader:
    """Sarvam Document AI "Parse": submit one page image, poll the job, fetch its text blocks.  All calls are plain REST."""
    name = "sarvam"
    BASE = "https://api.sarvam.ai/doc-ai/v1/job"
    DONE = {"completed", "partially_completed"}
    FAILED = {"failed", "rejected"}

    def __init__(self, api_key: str, *, timeout_s: float = 60.0, http=requests, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self._headers = {"api-subscription-key": api_key}
        self._timeout, self._http, self._sleep, self._clock = timeout_s, http, sleep, clock

    def _call(self, method: str, url: str, deadline: float, **kw) -> dict:
        """One request; rate limits, 5xx and dropped connections are retried until the deadline."""
        headers = {**self._headers, **kw.pop("headers", {})}
        wait = 2.0
        while True:
            retry_after = None
            try:
                r = self._http.request(method, url, headers=headers, timeout=20, allow_redirects=False, **kw)
                if r.status_code < 300:
                    return r.json()
                err = f"HTTP {r.status_code} {_error_code(r)}".strip()
                if r.status_code != 429 and r.status_code < 500:      # bad key, no credit, bad request: retrying will not help
                    raise ReaderError(err)
                retry_after = r.headers.get("Retry-After")
            except (requests.ConnectionError, requests.Timeout) as e:
                err = type(e).__name__
            pause = float(retry_after) if retry_after and retry_after.isdigit() else wait
            if self._clock() + pause >= deadline:
                raise ReaderError(f"gave up: {err}")
            self._sleep(pause)
            wait = min(wait * 2, 10.0)

    def read(self, image_path: str) -> list[dict]:
        deadline = self._clock() + self._timeout
        # neutral file name: neither the claim id nor the uploaded file name leaves the deployment
        job = self._call("POST", f"{self.BASE}/parse", deadline, headers={"Idempotency-Key": uuid.uuid4().hex},
                         files={"file": ("page.jpg", Path(image_path).read_bytes(), "image/jpeg")},
                         data={"language": "hi-IN", "content_type": "mixed", "output_format": "json"})
        job_id = str(job.get("job_id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", job_id):
            raise ReaderError("no job id in the response")
        while True:
            status = self._call("GET", f"{self.BASE}/{job_id}/status", deadline).get("status")
            if status in self.DONE:
                break
            if status in self.FAILED:
                raise ReaderError(f"job {status}")
            if self._clock() + 2 >= deadline:
                raise ReaderError(f"no result within {self._timeout:.0f} s")
            self._sleep(2)
        out = self._call("GET", f"{self.BASE}/{job_id}/results", deadline)
        blocks = [b for d in out.get("documents") or [] for p in d.get("pages") or [] for b in p.get("blocks") or []]
        blocks.sort(key=lambda b: b.get("reading_order") or 0)
        return [{"text": str(b.get("text") or ""), "bbox_norm": b.get("bbox_norm")} for b in blocks]


def _error_code(r) -> str:
    try:
        return str(r.json().get("code") or "")[:60]
    except (ValueError, AttributeError):
        return ""


def make_reader(settings) -> HindiReader | None:
    name = settings.hindi_reader.strip().lower()
    if name in ("", "none"):
        return None
    if name != "sarvam":
        raise ValueError(f"unknown HINDI_READER {name!r}")
    if not settings.sarvam_api_key:
        raise ValueError("HINDI_READER=sarvam needs SARVAM_API_KEY")
    return SarvamReader(settings.sarvam_api_key, timeout_s=settings.hindi_timeout_s)


# ------------------------------------------------------------------------------------------- reading -> officer view

def to_lines(blocks: list[dict], page: PageImage) -> list[dict]:
    """Blocks -> text lines with a pixel box each.  Sarvam boxes a whole block, so its lines share the height evenly."""
    out = []
    for b in blocks:
        text = re.sub(r"</t[dh]>", "  ", re.sub(r"</tr>|<br\s*/?>", "\n", b["text"], flags=re.I), flags=re.I)
        rows = [re.sub(r"[ \t]+", " ", x).strip() for x in html.unescape(re.sub(r"<[^>]+>", "", text)).splitlines()]
        rows = [x[:500] for x in rows if x]
        for row, bbox in zip(rows, _row_boxes(_box(b.get("bbox_norm")), len(rows), page)):
            out.append({"text": row, "src": {"page_id": page.page_id, "file": page.file, "page_no": page.page_no,
                                             "bbox": [round(v, 1) for v in bbox], "text": row}})
    return out


def _row_boxes(box: list[float], n: int, page: PageImage) -> list[list[float]]:
    """Pixel boxes for the ``n`` text rows of one block.

    The real service often returns a page as one block.  The local OCR cannot read Hindi but does find where its lines are,
    so its boxes are used when it saw the same number of rows, one under the other.  Otherwise a small block is split evenly,
    and for a page-sized one every row points at the whole block rather than at a guessed strip.
    """
    x0, y0, x1, y1 = box[0] * page.width, box[1] * page.height, box[2] * page.width, box[3] * page.height
    seen = sorted((b for b in [l.bbox for l in page.lines] + page.unread if x0 <= (b[0] + b[2]) / 2 <= x1 and y0 <= (b[1] + b[3]) / 2 <= y1),
                  key=lambda v: v[1] + v[3])
    if len(seen) == n and all(a[3] <= (b[1] + b[3]) / 2 for a, b in zip(seen, seen[1:])):
        return seen
    if (box[2] - box[0]) * (box[3] - box[1]) > 0.5:
        return [[x0, y0, x1, y1]] * n
    h = (y1 - y0) / max(n, 1)
    return [[x0, y0 + i * h, x1, y0 + (i + 1) * h] for i in range(n)]


def _box(v) -> list[float]:
    """A normalised box from the reader, or the whole page if it is missing or malformed."""
    try:
        x0, y0, x1, y1 = (min(1.0, max(0.0, float(x))) for x in v)
        return [x0, y0, x1, y1] if x1 > x0 and y1 > y0 else [0.0, 0.0, 1.0, 1.0]
    except (TypeError, ValueError):
        return [0.0, 0.0, 1.0, 1.0]


_LABELS = {
    "patient_name": r"(?:रोगी|मरीज़|मरीज)?\s*(?:का\s+)?नाम|(?:patient(?:'s)?\s+)?name",
    "date": r"दिनांक|तारीख़|तारीख|तिथि|date",
    "age": r"आयु|उम्र|age",
    "diagnosis": r"निदान|रोग|बीमारी|diagnosis",
}


def label_fields(lines: list[dict]) -> dict[str, dict]:
    """``label: value`` pairs for the usual Hindi (or English) labels.  Values stay as written; only dates become ISO."""
    out: dict[str, dict] = {}
    for l in lines:
        for key, pat in _LABELS.items():
            m = re.match(rf"\s*(?:{pat})\s*[:：\-–]\s*(.+)", l["text"], re.I)
            if m and key not in out:
                v = m.group(1).strip()
                if key == "date":
                    v = _iso_date(v)
                elif key == "patient_name":           # "name (age: 34)" on one line
                    a = re.search(rf"[\s,(]+(?:{_LABELS['age']})\s*[:：\-–]\s*([^)]+)", v, re.I)
                    if a:
                        out.setdefault("age", {"value": a.group(1).strip(), "src": l["src"]})
                        v = v[:a.start()].strip()
                out[key] = {"value": v, "src": l["src"]}
    return out


_MONTHS = "जनवरी फरवरी मार्च अप्रैल मई जून जुलाई अगस्त सितंबर अक्टूबर नवंबर दिसंबर".split()


def _iso_date(v: str) -> str:
    """Day-first ``10/01/2027`` or ``25 दिसंबर 2026`` as ISO; anything else comes back unchanged."""
    t = unicodedata.normalize("NFD", v.translate(_DIGITS)).replace("\u093c", "").replace("म्ब", "ंब").replace("क्तू", "क्टू")
    if d := re.search(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})", t):
        return f"{d.group(3)}-{int(d.group(2)):02d}-{int(d.group(1)):02d}"
    if (d := re.search(r"(\d{1,2})\s+([^\s,]+),?\s+(\d{4})", t)) and d.group(2) in _MONTHS:
        return f"{d.group(3)}-{_MONTHS.index(d.group(2)) + 1:02d}-{int(d.group(1)):02d}"
    return v


def read_page(reader: HindiReader, page: PageImage, cache_dir: Path) -> dict | None:
    """Read one page (cached by page content, so re-runs are free).  None if the page turns out to hold no Hindi."""
    cache = cache_dir / f"{page.page_id}.{reader.name}.json"
    if cache.exists():
        blocks = json.loads(cache.read_text(encoding="utf-8"))
    else:
        blocks = reader.read(page.image_path)
        cache.write_text(json.dumps(blocks, ensure_ascii=False), encoding="utf-8")
    lines = to_lines(blocks, page)
    if not any(DEVANAGARI.search(l["text"]) for l in lines):
        return None
    return {"page_id": page.page_id, "file": page.file, "page_no": page.page_no, "reader": reader.name, "lines": lines,
            "fields": label_fields(lines)}


if __name__ == "__main__":      # try a key on one document:  SARVAM_API_KEY=... python -m copilot.hindi page.jpg
    import os
    import sys
    import tempfile

    from .ocr import render_pages
    sys.stdout.reconfigure(encoding="utf-8")
    rd = SarvamReader(os.environ["SARVAM_API_KEY"])
    with tempfile.TemporaryDirectory() as tmp:
        for n, im in enumerate(render_pages(sys.argv[1], 170), 1):
            p = Path(tmp) / f"{n}.jpg"
            im.save(p, quality=85)
            print(f"--- page {n}")
            for block in rd.read(str(p)):
                print(block["text"])
