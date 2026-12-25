"""Page rendering + OCR.

Engines (``OCR_ENGINE``):
  rapidocr  local ONNX models.  Default.  No page image ever leaves the deployment -> simplest residency story.
  Any other value raises.  Pages this engine cannot read (Hindi) can go to the optional reader in hindi.py.

OCR output is cached on disk keyed by (file sha256, engine, dpi): re-runs, retries and evals are free and
deterministic.  Every recognised line keeps its pixel bounding box in the coordinate system of the rendered
page image, which is what the workbench uses to draw "this value came from here" highlights.
"""
from __future__ import annotations

import hashlib
import math
import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pymupdf
from PIL import Image, ImageOps

MAX_SIDE = 2600


@dataclass
class OcrLine:
    text: str
    bbox: list[float]        # x0, y0, x1, y1 in page-image pixels
    conf: float
    angle: float = 0.0       # text baseline angle in degrees (from the detector polygon)
    yd: float | None = None  # de-skewed centre (set by layout.deskew); bbox stays in raw image space
    xd: float | None = None

    @property
    def h(self) -> float:
        return self.bbox[3] - self.bbox[1]

    @property
    def yc(self) -> float:
        return self.yd if self.yd is not None else (self.bbox[1] + self.bbox[3]) / 2

    @property
    def xc(self) -> float:
        return self.xd if self.xd is not None else (self.bbox[0] + self.bbox[2]) / 2

    def to_dict(self) -> dict:
        return {"text": self.text, "bbox": [round(v, 1) for v in self.bbox], "conf": round(self.conf, 3), "angle": round(self.angle, 2)}


@dataclass
class PageImage:
    page_id: str
    file: str
    page_no: int
    width: int
    height: int
    image_path: str
    lines: list[OcrLine] = field(default_factory=list)
    ocr_seconds: float = 0.0
    engine: str = "rapidocr"
    is_photo: bool = False
    unread: list[list[float]] = field(default_factory=list)      # boxes of lines the OCR found but could not read (e.g. Hindi)

    def text(self) -> str:
        return "\n".join(l.text for l in sorted(self.lines, key=lambda l: (round(l.yc / max(l.h, 1)), l.bbox[0])))


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def render_pages(path: str | Path, dpi: int) -> list[Image.Image]:
    p = Path(path)
    if p.suffix.lower() == ".pdf":
        out = []
        with pymupdf.open(p) as d:
            for pg in d:
                pm = pg.get_pixmap(dpi=dpi)
                out.append(Image.frombytes("RGB", (pm.width, pm.height), pm.samples))
        return out
    im = ImageOps.exif_transpose(Image.open(p)).convert("RGB")
    if max(im.size) > MAX_SIDE:
        im.thumbnail((MAX_SIDE, MAX_SIDE))
    return [im]


MIN_CONF = 0.5      # a line read with less confidence than this is noise, not text


class RapidOcrEngine:
    name = "rapidocr"
    _lock = threading.Lock()   # onnxruntime sessions are safe, the wrapper object is not guaranteed to be

    def __init__(self) -> None:
        # onnxruntime reports usage telemetry to a Microsoft endpoint by default.  Nothing may leave the box, so switch it off
        # before the library is first imported.
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"
        from rapidocr_onnxruntime import RapidOCR
        self._ocr = RapidOCR()
        self._ocr.text_score = 0.0      # the library silently drops lines below 0.5; ``read`` does that itself and reports them

    def run(self, im: Image.Image) -> list[OcrLine]:
        return self.read(im)[0]

    def read(self, im: Image.Image) -> tuple[list[OcrLine], list[list[float]]]:
        """(readable lines, boxes of the lines that were found but not readable)"""
        with self._lock:
            res, _ = self._ocr(np.array(im))
        lines, unread = [], []
        for box, txt, conf in res or []:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            ang = math.degrees(math.atan2(box[1][1] - box[0][1], box[1][0] - box[0][0]))
            box_ = [min(xs), min(ys), max(xs), max(ys)]
            if float(conf) >= MIN_CONF:
                lines.append(OcrLine(txt, box_, float(conf), ang))
            else:
                unread.append([float(v) for v in box_])
        return lines, unread


_engines: dict[str, object] = {}


def get_engine(name: str):
    if name not in _engines:
        if name == "rapidocr":
            _engines[name] = RapidOcrEngine()
        else:
            raise ValueError(f"unknown OCR engine {name!r}")
    return _engines[name]


def ocr_file(path: str | Path, *, data_dir: Path, engine: str = "rapidocr", dpi: int = 170) -> list[PageImage]:
    """Render + OCR one uploaded file (PDF or image).  Returns one PageImage per page."""
    path = Path(path)
    digest = sha256_file(path)
    cache = data_dir / "ocr_cache" / f"{digest}.{engine}.{dpi}.json"
    pages_dir = data_dir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)
    is_photo = path.suffix.lower() != ".pdf"

    if cache.exists():
        meta = json.loads(cache.read_text(encoding="utf-8"))
        if all(Path(p["image_path"]).exists() for p in meta):
            return [PageImage(page_id=p["page_id"], file=path.name, page_no=p["page_no"], width=p["width"], height=p["height"],
                              image_path=p["image_path"], lines=[OcrLine(l["text"], l["bbox"], l["conf"], l.get("angle", 0.0)) for l in p["lines"]],
                              ocr_seconds=p["ocr_seconds"], engine=engine, is_photo=is_photo, unread=p.get("unread", [])) for p in meta]

    eng = get_engine(engine)
    out: list[PageImage] = []
    for i, im in enumerate(render_pages(path, dpi)):
        page_id = f"{digest[:16]}-{i + 1}"
        img_path = pages_dir / f"{page_id}.jpg"
        if not img_path.exists():
            im.save(img_path, quality=85)
        t = time.perf_counter()
        lines, unread = eng.read(im)
        out.append(PageImage(page_id, path.name, i + 1, im.width, im.height, str(img_path), lines,
                             time.perf_counter() - t, engine, is_photo, unread))
    cache.write_text(json.dumps([{"page_id": p.page_id, "page_no": p.page_no, "width": p.width, "height": p.height,
                                  "image_path": p.image_path, "ocr_seconds": p.ocr_seconds,
                                  "lines": [l.to_dict() for l in p.lines], "unread": p.unread} for p in out]), encoding="utf-8")
    return out
