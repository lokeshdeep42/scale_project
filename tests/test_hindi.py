"""Optional Hindi reader: page selection, the Sarvam client against a local stand-in server, and the full pipeline.

The stand-in follows Sarvam's published Document AI "Parse" responses; no test talks to the real service.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pymupdf
import pytest
from fastapi.testclient import TestClient

from copilot.api import create_app
from copilot.config import Settings
from copilot.fixtures import FixtureCore
from copilot.hindi import ReaderError, SarvamReader, label_fields, make_reader, needs_reading, to_lines
from copilot.ocr import OcrLine, PageImage

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "evals" / "cr_pack"
KEY = "test-key-not-real"
BLOCKS = [
    {"text": "नाम: वेंकट अय्यर\nदिनांक: १०/०१/2027", "bbox_norm": [0.1, 0.1, 0.5, 0.2], "reading_order": 1},
    {"text": "निदान: निमोनिया", "bbox_norm": [0.1, 0.3, 0.5, 0.35], "reading_order": 2},
]


def _page(confs, **kw):
    return PageImage("a" * 16 + "-1", "p.pdf", 1, 1000, 2000, kw.get("img", "missing.jpg"),
                     [OcrLine("x", [0, 0, 10, 10], c) for c in confs])


# ---------------------------------------------------------------------------------------- units

def test_only_pages_the_local_ocr_failed_on_are_picked(tmp_path):
    from PIL import Image, ImageDraw
    assert not needs_reading(_page([0.99, 0.95, 0.7]))          # worst English page in the pack: one weak line
    assert needs_reading(_page([0.99, 0.7, 0.6]))
    diary = _page([0.98, 0.95, 0.5, 1.0])                       # real handwriting on a printed diary page: the print reads well...
    assert not needs_reading(diary)
    diary.unread = [[130, 100 + 28 * i, 700, 125 + 28 * i] for i in range(13)]      # ...and 13 lines were found but not read
    assert needs_reading(diary)
    blank, inked = tmp_path / "b.png", tmp_path / "i.png"
    im = Image.new("RGB", (200, 200), "white")
    im.save(blank)
    ImageDraw.Draw(im).rectangle([20, 20, 60, 60], fill="black")
    im.save(inked)
    assert not needs_reading(_page([], img=str(blank))) and needs_reading(_page([], img=str(inked)))


def test_unreadable_lines_are_recorded_and_cached(tmp_path, monkeypatch):
    """The OCR library drops lines it is less than 50% sure of; the page must still remember that they were there."""
    from PIL import Image
    from copilot import ocr
    box = lambda y: [[10, y], [90, y], [90, y + 10], [10, y + 10]]
    eng = ocr.RapidOcrEngine.__new__(ocr.RapidOcrEngine)
    eng._ocr = lambda im: ([[box(10), "Monday", 0.98], [box(30), "3Taa", 0.41], [box(50), "", 0.0]], None)
    monkeypatch.setitem(ocr._engines, "rapidocr", eng)
    (tmp_path / "ocr_cache").mkdir()
    Image.new("RGB", (100, 80), "white").save(tmp_path / "p.png")
    first, = ocr.ocr_file(tmp_path / "p.png", data_dir=tmp_path)
    assert [l.text for l in first.lines] == ["Monday"] and first.unread == [[10, 30, 90, 40], [10, 50, 90, 60]]
    monkeypatch.setitem(ocr._engines, "rapidocr", None)                    # the second read must come from the cache
    again, = ocr.ocr_file(tmp_path / "p.png", data_dir=tmp_path)
    assert again.unread == first.unread and needs_reading(again)
    cache, = (tmp_path / "ocr_cache").glob("*.json")                       # a cache file from an earlier release still loads
    old = json.loads(cache.read_text(encoding="utf-8"))
    del old[0]["unread"]
    cache.write_text(json.dumps(old), encoding="utf-8")
    assert ocr.ocr_file(tmp_path / "p.png", data_dir=tmp_path)[0].unread == []


def test_lines_get_boxes_and_labels():
    lines = to_lines(BLOCKS, _page([]))
    assert [l["text"] for l in lines] == ["नाम: वेंकट अय्यर", "दिनांक: १०/०१/2027", "निदान: निमोनिया"]
    assert lines[1]["src"]["bbox"] == [100.0, 300.0, 500.0, 400.0]        # lower half of the first block
    f = label_fields(lines)
    assert f["patient_name"]["value"] == "वेंकट अय्यर" and f["date"]["value"] == "2027-01-10" and f["diagnosis"]["value"] == "निमोनिया"
    odd = to_lines([{"text": "<table><tr><td>दवा</td><td>5 &lt; 6</td></tr></table>", "bbox_norm": ["x", 9]}], _page([]))
    assert odd[0]["text"] == "दवा 5 < 6" and odd[0]["src"]["bbox"] == [0.0, 0.0, 1000.0, 2000.0]


def test_a_page_returned_as_one_block_uses_the_local_line_positions():
    """What the real service sent on 25 Dec 2026: the whole page as one block."""
    block = [{"text": "City Clinic\n\nName: वेंकट अय्यर\n\nनिदान: निमोनिया", "bbox_norm": [0, 0, 1, 1]}]
    boxes = [[70, 100, 240, 150], [70, 340, 330, 380], [70, 490, 540, 540]]
    page = _page([])
    page.lines = [OcrLine("?", b, 0.7) for b in reversed(boxes)]
    lines = to_lines(block, page)
    assert [l["src"]["bbox"] for l in lines] == boxes
    f = label_fields(lines)
    assert f["patient_name"]["value"] == "वेंकट अय्यर" and f["patient_name"]["src"]["bbox"] == boxes[1]      # English label
    page.lines, page.unread = page.lines[:1], boxes[:2]                                    # lines it could not read have a place too
    assert [l["src"]["bbox"] for l in to_lines(block, page)] == boxes
    page.lines, page.unread = [OcrLine("?", b, 0.7) for b in reversed(boxes)], []
    whole = [[0.0, 0.0, 1000.0, 2000.0]] * 3
    page.lines.pop()                                                                       # counts differ: no guessed strips
    assert [l["src"]["bbox"] for l in to_lines(block, page)] == whole
    page.lines = [OcrLine("?", b, 0.7) for b in (boxes[0], boxes[1], [500, 345, 700, 385])]  # side by side: order is unclear
    assert [l["src"]["bbox"] for l in to_lines(block, page)] == whole


def test_month_names_and_an_age_next_to_the_name():
    def fields(text):
        return {k: v["value"] for k, v in label_fields(to_lines([{"text": text, "bbox_norm": None}], _page([]))).items()}
    assert fields("दिनांक: 25 दिसंबर 2026\nनाम: रमेश कुमार (आयु: 34 वर्ष)\nबीमारी: वायरल बुखार") == {
        "date": "2026-12-25", "patient_name": "रमेश कुमार", "age": "34 वर्ष", "diagnosis": "वायरल बुखार"}
    for text, iso in (("५ फ़रवरी २०२७", "2027-02-05"), ("5 सितम्बर, 2026", "2026-09-05"), ("1 अक्तूबर 2026", "2026-10-01"),
                      ("कल", "कल"), ("25 xyz 2026", "25 xyz 2026")):
        assert fields(f"दिनांक: {text}") == {"date": iso}


def test_reader_is_off_by_default_and_needs_a_key(monkeypatch):
    for v in ("HINDI_READER", "SARVAM_API_KEY"):
        monkeypatch.delenv(v, raising=False)
    assert make_reader(Settings()) is None
    with pytest.raises(ValueError):
        make_reader(Settings(hindi_reader="sarvam"))
    s = Settings(hindi_reader="sarvam", sarvam_api_key=KEY)
    assert make_reader(s).name == "sarvam" and KEY not in repr(s)


# ---------------------------------------------------------------------------------------- client over real HTTP

@pytest.fixture()
def sarvam(tmp_path):
    """A stand-in for the Sarvam API.  ``script`` holds (status, body, headers) replies served before the normal ones."""
    class H(BaseHTTPRequestHandler):
        seen, script, states = [], [], ["pending", "running", "completed"]

        def _go(self):
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            H.seen.append((self.command, self.path, dict(self.headers), body))
            if H.script:
                code, out, hdr = H.script.pop(0)
            elif self.path.endswith("/parse"):
                code, out, hdr = 201, {"job_id": "job_1", "status": "pending", "run_id": "r"}, {}
            elif self.path.endswith("/status"):
                code, out, hdr = 200, {"job_id": "job_1", "status": H.states.pop(0) if len(H.states) > 1 else H.states[0]}, {}
            else:
                code, out, hdr = 200, {"job_id": "job_1", "type": "digitise", "status": "completed",
                                       "documents": [{"pages": [{"page_num": 1, "blocks": BLOCKS[::-1]}]}]}, {}
            data = json.dumps(out).encode()
            self.send_response(code)
            for k, v in {**hdr, "Content-Length": str(len(data))}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)
        do_GET = do_POST = _go

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    now = [0.0]
    r = SarvamReader(KEY, timeout_s=60, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
    r.BASE = f"http://127.0.0.1:{srv.server_port}/doc-ai/v1/job"
    img = tmp_path / "CLM777-venkat.jpg"
    img.write_bytes(b"\xff\xd8jpegbytes")
    yield r, H, str(img)
    srv.shutdown()


def test_client_submits_polls_and_reads(sarvam):
    r, H, img = sarvam
    assert [b["text"] for b in r.read(img)] == [b["text"] for b in BLOCKS]          # back in reading order
    method, path, headers, body = H.seen[0]
    assert (method, path) == ("POST", "/doc-ai/v1/job/parse") and headers["api-subscription-key"] == KEY
    assert b'name="language"\r\n\r\nhi-IN' in body and b'name="content_type"\r\n\r\nmixed' in body and b"jpegbytes" in body
    assert b"CLM777" not in body and b"venkat" not in body                           # nothing identifying in the request
    assert [p.rsplit("/", 1)[1] for _, p, _, _ in H.seen] == ["parse", "status", "status", "status", "results"]


def test_client_retries_only_what_can_recover(sarvam):
    r, H, img = sarvam
    H.script[:] = [(429, {"code": "RATE"}, {"Retry-After": "3"}), (503, {}, {})]
    assert r.read(img)
    ids = {h["Idempotency-Key"] for m, _, h, _ in H.seen if m == "POST"}
    assert len(ids) == 1                                                             # a retried submit is not billed twice
    H.seen.clear()
    H.script[:] = [(402, {"code": "NO_CREDIT"}, {})]
    with pytest.raises(ReaderError, match="HTTP 402 NO_CREDIT") as e:
        r.read(img)
    assert len(H.seen) == 1 and KEY not in str(e.value)


def test_client_gives_up_on_failed_and_stuck_jobs(sarvam):
    r, H, img = sarvam
    H.states[:] = ["failed"]
    with pytest.raises(ReaderError, match="job failed"):
        r.read(img)
    H.states[:] = ["running"]
    with pytest.raises(ReaderError, match="no result within 60 s"):
        r.read(img)


# ---------------------------------------------------------------------------------------- whole pipeline

class FakeReader:
    name = "fake"

    def __init__(self, blocks=BLOCKS, error=None):
        self.blocks, self.error, self.calls = blocks, error, []

    def read(self, image_path):
        self.calls.append(image_path)
        if self.error:
            raise self.error
        return self.blocks


def _hindi_pdf(first) -> bytes:
    """A prescription with an English letterhead and Hindi text; ``Name:`` is Latin, so the local OCR guesses at the value."""
    rows = ["City Clinic", "Dr. Rajesh Sharma MBBS", "Rx", first, "दिनांक: 10/01/2027", "निदान: निमोनिया (फेफड़ों का संक्रमण)",
            "दवा: एज़िथ्रोमाइसिन 500 मि.ग्रा. दिन में एक बार", "पाँच दिन आराम करें, गुनगुना पानी पिएँ"]
    d = pymupdf.open()
    d.new_page(width=420, height=595).insert_htmlbox(pymupdf.Rect(30, 30, 390, 560), "".join(f"<p style='font-size:15px'>{x}</p>" for x in rows))
    return d.tobytes()


def _run(tmp_path, reader, first="Name: वेंकट अय्यर"):
    s = Settings(data_dir=tmp_path / "var", enable_eval_hook=True, workers=1, hindi_reader="none")
    s.ensure_dirs()
    app = create_app(s, core=FixtureCore(ROOT / "evals/fixtures/policies.json"), hindi=reader)
    files = [(f, (PACK / "claims/CR004" / f).read_bytes()) for f in ("bill.pdf", "discharge.pdf")]
    files += [("rx0.pdf", _hindi_pdf(first))]
    p = app.state.pipeline
    p.submit("CR004", "STH2400407", files, network=False, enqueue=False)
    p.process("CR004")
    return app


def test_hindi_page_is_shown_to_the_officer_and_never_decides(tmp_path):
    reader = FakeReader()
    app = _run(tmp_path, reader)
    with TestClient(app) as c:
        d = c.get("/api/claims/CR004").json()
        assert (d["decision"], d["payable"]) == ("partial", 15000)                  # same as the claim without the page
        assert d["fraud"]["flags"] == []                                             # a half-read Hindi name is not a mismatch
        assert len(reader.calls) == 1                                                # the English bill and summary stayed here
        h, = d["extraction"]["hindi"]
        assert h["file"] == "rx0.pdf" and h["fields"]["diagnosis"]["value"] == "निमोनिया"
        assert d["extraction"]["fields"]["diagnosis"]["value"] != "निमोनिया"
        assert any(q["type"] == "hindi_page" for q in d["fraud"]["quality"])
        sent = [a for a in d["audit"] if a["action"] == "page_sent_to_hindi_reader"]
        assert len(sent) == 1 and sent[0]["detail"]["file"] == "rx0.pdf"
        assert d["cost_inr"] >= 0.5
        a = c.post("/api/claims/CR004/chat", json={"question": "निदान क्या है?"}).json()
        assert "निमोनिया" in a["answer"] and h["page_id"] in a["answer"]
        assert c.get("/healthz").json()["hindi"] == "fake"
        # an officer change recomputes the claim from stored pages: the reading stays, and re-running does not pay again
        c.post("/api/claims/CR004/network", json={"officer": "asha", "network": True, "reason": "checked list"})
        d2 = c.get("/api/claims/CR004").json()
        assert d2["extraction"]["hindi"] == d["extraction"]["hindi"] and any(q["type"] == "hindi_page" for q in d2["fraud"]["quality"])
    app.state.pipeline.process("CR004")
    assert len(reader.calls) == 1


@pytest.mark.parametrize("reader,why", [(None, "no Hindi reader is configured"), (FakeReader(error=ReaderError("HTTP 402")), "HTTP 402"),
                                        (FakeReader(error=RuntimeError("secret detail")), "RuntimeError")])
def test_claim_survives_without_a_reading(tmp_path, reader, why):
    app = _run(tmp_path, reader)
    c = app.state.store.get_claim("CR004")
    assert (c["status"], c["decision"], c["payable"]) == ("ready", "partial", 15000)
    note, = [q["detail"] for q in c["fraud"]["quality"] if q["type"] == "unread_page"]
    assert why in note and "secret detail" not in note
    assert c["extraction"]["hindi"] == []


def test_a_clearly_read_wrong_name_on_a_hindi_page_is_still_flagged(tmp_path):
    c = _run(tmp_path, None, first="Name: Mohammed Farooq").state.store.get_claim("CR004")
    assert c["decision"] == "query" and [f["flag"] for f in c["fraud"]["flags"]] == ["name_age_mismatch"]
