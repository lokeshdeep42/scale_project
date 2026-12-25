"""HTTP API: officer workbench backend + the evaluation hook (``ENABLE_EVAL_HOOK=1``)."""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, metrics
from .config import Settings, get_settings
from .core_soap import CoreClient, CoreError
from .fetch import FetchError, fetch_all
from .integration import current_decision, push_decision, reconcile
from .hindi import make_reader
from .llm import LlmUse, NullLLM, chat_answer, chat_fallback, make_llm, writes_text
from .ocr import ocr_file
from .pipeline import Pipeline
from .policy import plan_key_from_core
from .spend import SpendCap
from .store import Store

log = logging.getLogger("copilot.api")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
DECISIONS = {"approve", "partial", "reject", "query"}
CLAIM_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
PAGE_ID_RE = re.compile(r"^[0-9a-f]{16}-\d{1,3}$")


class EvalClaim(BaseModel):
    claim_id: str
    policy_number: str
    files: list[str] = Field(min_length=1, max_length=40)
    network: bool = True


class ApproveBody(BaseModel):
    officer: str = Field(min_length=1, max_length=80)
    note: str = Field(default="", max_length=1000)


class OverrideBody(BaseModel):
    officer: str = Field(min_length=1, max_length=80)
    decision: str
    payable: int = Field(ge=0)
    reason: str = Field(min_length=5, max_length=2000)


class CorrectBody(BaseModel):
    officer: str = Field(min_length=1, max_length=80)
    target: str                       # "line:<index>" | "field:<name>"
    value: Any
    reason: str = Field(min_length=3, max_length=1000)


class NetworkBody(BaseModel):
    officer: str = Field(min_length=1, max_length=80)
    network: bool                     # true = hospital is in Starr's network
    reason: str = Field(min_length=3, max_length=1000)


class ChatBody(BaseModel):
    question: str = Field(min_length=1, max_length=1000)
    officer: str = "officer"


def create_app(settings: Settings | None = None, *, core: CoreClient | None = None, llm=None, hindi=None, start_workers: bool = True) -> FastAPI:
    s = settings or get_settings()
    store = Store(s.data_dir / "copilot.db")
    if core is None and s.core_url:
        core = CoreClient(s.core_url, os.environ.get("CORE_LOGIN_USER", s.core_user) or s.core_user, s.core_password,
                          http_auth=(s.core_user, s.core_password) if s.core_user else None, timeout=s.core_timeout_s)
    cap = SpendCap(store, s.sarvam_daily_inr, s.sarvam_total_inr)
    if llm is None:
        try:
            llm = make_llm(s.llm_provider, s.llm_model, s.llm_region, sarvam_key=s.sarvam_api_key, cap=cap, cache_dir=s.data_dir / "llm_cache")
        except Exception as e:
            log.warning("LLM disabled: %s", e)
            llm = NullLLM()
    if hindi is None:
        try:
            hindi = make_reader(s)
        except ValueError as e:
            log.warning("Hindi reader disabled: %s", e)
    pipe = Pipeline(s, store, core, llm, hindi=hindi, cap=cap)
    if s.core_auto_push and core is not None:
        def _auto(cid: str) -> None:
            c = store.get_claim(cid)
            if c and c["decision"] in DECISIONS:
                try:
                    push_decision(store, core, cid)
                except Exception as e:
                    log.warning("auto-push failed for %s: %s", cid, e)
        pipe.on_decided = _auto

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _load_seed(store, s)
        if start_workers:
            pipe.start()
        yield
        pipe.stop()

    app = FastAPI(title="Starr Claims Copilot", version=__version__, lifespan=lifespan)
    app.state.pipeline, app.state.store, app.state.settings = pipe, store, s

    token = os.environ.get("WORKBENCH_TOKEN")

    def officer_auth(authorization: str | None = Header(default=None)) -> None:
        if token and not (authorization and secrets.compare_digest(authorization, f"Bearer {token}")):
            raise HTTPException(401, "workbench token required")

    # --------------------------------------------------------------------------- health
    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__, "eval_hook": s.enable_eval_hook, "ocr": s.ocr_engine, "llm": pipe.llm.name,
                "hindi": pipe.hindi.name if pipe.hindi else "none", "core": bool(core), "workers": s.workers}

    # --------------------------------------------------------------------------- evaluation hook (exact contract)
    if s.enable_eval_hook:
        def _eval_result(claim_id: str) -> dict:
            c = store.get_claim(claim_id)
            if not c:
                raise HTTPException(404, "unknown claim_id")
            out: dict[str, Any] = {"status": c["status"] if c["status"] in ("queued", "processing", "ready", "failed") else "processing"}
            if c["status"] == "ready" and c.get("result"):
                r = c["result"]
                out["result"] = {"decision": r["decision"], "payable_amount": r["payable_amount"], "fields": r["fields"],
                                 "fraud_flags": r["fraud_flags"],
                                 # M7: inpatient | daycare (results stored before the change carried procedure types here)
                                 "claim_type": "daycare" if r.get("claim_type") == "daycare" else "inpatient",
                                 "reasons": r.get("reasons", []), "clauses": r.get("clauses", []),
                                 "explanation": r.get("explanation", "")}
            elif c["status"] == "failed":
                out["error"] = c.get("error")
            return out

        @app.post("/api/eval/claims")
        def eval_submit(body: EvalClaim, request: Request):
            if not CLAIM_ID_RE.match(body.claim_id):
                raise HTTPException(422, "invalid claim_id")
            try:
                files, urls = fetch_all(body.files)
            except FetchError as e:
                raise HTTPException(400, f"could not download files: {e}")
            pipe.submit(body.claim_id, body.policy_number, files, source="eval-hook", urls=urls, network=body.network)
            base = str(request.base_url).rstrip("/")
            proto = request.headers.get("x-forwarded-proto")
            host = request.headers.get("x-forwarded-host")
            if proto and host:
                base = f"{proto.split(',')[0].strip()}://{host.split(',')[0].strip()}"
            # Platforms that do not forward the public host (or rewrite it) can pin the externally visible origin.
            base = (os.environ.get("PUBLIC_BASE_URL") or base).rstrip("/")
            return {"status_url": f"{base}/api/eval/claims/{body.claim_id}"}

        @app.get("/api/eval/claims/{claim_id}")
        def eval_status(claim_id: str):
            return _eval_result(claim_id)

    # --------------------------------------------------------------------------- claims (workbench)
    @app.post("/api/claims", dependencies=[Depends(officer_auth)])
    async def upload_claim(claim_id: str = Form(...), policy_number: str = Form(...), files: list[UploadFile] = File(...)):
        if not CLAIM_ID_RE.match(claim_id):
            raise HTTPException(422, "invalid claim_id")
        blobs = []
        for f in files:
            data = await f.read()
            if len(data) > 40 * 1024 * 1024:
                raise HTTPException(413, f"{f.filename} too large")
            blobs.append((f.filename or "file", data))
        # hospital network status is not asked at upload: it is looked up from the hospital, and the officer sets it if unknown
        return pipe.submit(claim_id, policy_number.strip(), blobs, source="upload", network=None)

    @app.get("/api/claims", dependencies=[Depends(officer_auth)])
    def list_claims(status: str | None = None, limit: int = 500):
        return store.list_claims(status, min(limit, 2000))

    def _claim_or_404(claim_id: str) -> dict:
        c = store.get_claim(claim_id)
        if not c:
            raise HTTPException(404, "unknown claim")
        return c

    @app.get("/api/claims/{claim_id}", dependencies=[Depends(officer_auth)])
    def claim_detail(claim_id: str):
        c = _claim_or_404(claim_id)
        pages = []
        if c["status"] == "ready" and c.get("extraction"):
            for f in store.files(claim_id):
                try:
                    for p in ocr_file(f["path"], data_dir=s.data_dir, engine=s.ocr_engine, dpi=s.ocr_dpi):
                        pages.append({"page_id": p.page_id, "file": p.file, "page_no": p.page_no, "width": p.width, "height": p.height,
                                      "url": f"/api/pages/{p.page_id}.jpg"})
                except Exception:
                    pass
        decision, payable, _ = current_decision(c) if c["status"] == "ready" and c.get("decision") else (None, None, 1)
        return {**{k: c[k] for k in ("claim_id", "policy_number", "status", "stage", "progress", "files_total", "files_done", "attempts", "error",
                                     "review_status", "reviewer", "final_decision", "final_payable", "decision", "payable", "claim_type", "cost_inr",
                                     "submitted_at", "decided_at", "source", "version", "network", "network_source", "rules_version")},
                "effective_decision": decision, "effective_payable": payable,
                "result": c.get("result"), "extraction": c.get("extraction"), "adjudication": c.get("adjudication"), "fraud": c.get("fraud"),
                "core": c.get("core"), "pages": pages, "steps": store.steps(claim_id), "files": [{"name": f["name"], "bytes": f["bytes"]} for f in store.files(claim_id)],
                "overrides": store.overrides(claim_id), "corrections": store.corrections(claim_id), "pushes": store.pushes(claim_id),
                "audit": store.audit_trail(claim_id)}

    @app.get("/api/pages/{page_id}.jpg")
    def page_image(page_id: str):
        if not PAGE_ID_RE.match(page_id):
            raise HTTPException(404)
        p = s.data_dir / "pages" / f"{page_id}.jpg"
        if not p.exists():
            raise HTTPException(404)
        return FileResponse(p, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})

    @app.post("/api/claims/{claim_id}/approve", dependencies=[Depends(officer_auth)])
    def approve(claim_id: str, body: ApproveBody):
        c = _claim_or_404(claim_id)
        if c["status"] != "ready":
            raise HTTPException(409, "claim is not ready")
        store.upsert_claim(claim_id, review_status="approved", reviewer=body.officer, final_decision=c["decision"], final_payable=c["payable"])
        store.audit(claim_id, body.officer, "officer", "officer_approved", {"decision": c["decision"], "payable": c["payable"], "note": body.note})
        return {"ok": True, "decision": c["decision"], "payable": c["payable"]}

    @app.post("/api/claims/{claim_id}/override", dependencies=[Depends(officer_auth)])
    def override(claim_id: str, body: OverrideBody):
        c = _claim_or_404(claim_id)
        if c["status"] != "ready":
            raise HTTPException(409, "claim is not ready")
        if body.decision not in DECISIONS:
            raise HTTPException(422, f"decision must be one of {sorted(DECISIONS)}")
        cur_d, cur_p, _ = current_decision(c)
        if (cur_d, cur_p) == (body.decision, body.payable):
            raise HTTPException(422, "override equals the current decision")
        store.add_override(claim_id, body.officer, body.reason, (cur_d, cur_p), (body.decision, body.payable))
        store.upsert_claim(claim_id, review_status="overridden", reviewer=body.officer, final_decision=body.decision,
                           final_payable=body.payable, version=(c.get("version") or 1) + 1)
        store.audit(claim_id, body.officer, "officer", "officer_overridden",
                    {"from": {"decision": cur_d, "payable": cur_p}, "to": {"decision": body.decision, "payable": body.payable}, "reason": body.reason,
                     "system_proposal": {"decision": c["decision"], "payable": c["payable"]}})
        return {"ok": True}

    @app.post("/api/claims/{claim_id}/correct", dependencies=[Depends(officer_auth)])
    def correct(claim_id: str, body: CorrectBody):
        """Officer fixes an OCR misread; the deterministic engine re-runs on the corrected data (audited)."""
        c = _claim_or_404(claim_id)
        if c["status"] != "ready" or not c.get("extraction"):
            raise HTTPException(409, "claim is not ready")
        try:
            before = {"decision": c["decision"], "payable": c["payable"]}
            res = pipe.apply_correction(claim_id, body.officer, body.target, body.value, body.reason)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"ok": True, "before": before, "after": {"decision": res["decision"], "payable": res["payable_amount"]}}

    @app.post("/api/claims/{claim_id}/network", dependencies=[Depends(officer_auth)])
    def set_network(claim_id: str, body: NetworkBody):
        """Officer sets the hospital's network status (unknown to the network list, or wrong); rules re-run (audited)."""
        c = _claim_or_404(claim_id)
        if c["status"] != "ready" or not c.get("extraction"):
            raise HTTPException(409, "claim is not ready")
        before = {"decision": c["decision"], "payable": c["payable"]}
        res = pipe.set_network(claim_id, body.officer, body.network, body.reason)
        return {"ok": True, "before": before, "after": {"decision": res["decision"], "payable": res["payable_amount"]}}

    @app.post("/api/claims/{claim_id}/reprocess", dependencies=[Depends(officer_auth)])
    def reprocess(claim_id: str):
        c = _claim_or_404(claim_id)
        store.upsert_claim(claim_id, status="queued", stage="queued", progress=0.0, attempts=0, error=None)
        store.audit(claim_id, "officer", "officer", "reprocess_requested", {})
        pipe.enqueue(claim_id)
        return {"ok": True}

    # --------------------------------------------------------------------------- core integration
    def _need_core() -> CoreClient:
        if core is None:
            raise HTTPException(503, "core system not configured")
        return core

    @app.post("/api/claims/{claim_id}/push", dependencies=[Depends(officer_auth)])
    def push(claim_id: str, officer: str = "officer"):
        _claim_or_404(claim_id)
        try:
            return push_decision(store, _need_core(), claim_id, actor=officer)
        except CoreError as e:
            raise HTTPException(502, f"core rejected the push: {e.code} {e.message}")

    @app.post("/api/claims/{claim_id}/reconcile", dependencies=[Depends(officer_auth)])
    def do_reconcile(claim_id: str):
        _claim_or_404(claim_id)
        try:
            return reconcile(store, _need_core(), claim_id)
        except CoreError as e:
            raise HTTPException(502, f"core error: {e.code} {e.message}")

    # --------------------------------------------------------------------------- audit / metrics / policy / chat
    @app.get("/api/audit", dependencies=[Depends(officer_auth)])
    def audit_all(limit: int = 300):
        return store.audit_trail(None, min(limit, 5000))

    @app.get("/api/audit/verify", dependencies=[Depends(officer_auth)])
    def audit_verify():
        return store.verify_audit_chain()

    @app.get("/api/metrics", dependencies=[Depends(officer_auth)])
    def get_metrics():
        return {**metrics.compute(store), "external_spend": cap.summary()}

    @app.get("/api/policies", dependencies=[Depends(officer_auth)])
    def policies():
        return {k: {"title": p.title, "clauses": [c.to_dict() for c in p.clauses.values()],
                    "claim_types": {ck: vars(cv) for ck, cv in p.claim_types.items()}} for k, p in pipe.plans().items()}

    @app.post("/api/claims/{claim_id}/chat", dependencies=[Depends(officer_auth)])
    def chat(claim_id: str, body: ChatBody):
        c = _claim_or_404(claim_id)
        if c["status"] != "ready" or not c.get("adjudication"):
            raise HTTPException(409, "claim is not ready")
        plan = pipe.plans()[plan_key_from_core(c["core"]["plan"])] if c.get("core") else next(iter(pipe.plans().values()))
        pages = []
        for f in store.files(claim_id):
            for p in ocr_file(f["path"], data_dir=s.data_dir, engine=s.ocr_engine, dpi=s.ocr_dpi):
                dt = next((d["doc_type"] for d in c["extraction"]["docs"] if d["page_id"] == p.page_id), "document")
                pages.append({"page_id": p.page_id, "doc_type": dt, "lines": [l.text for l in p.lines]})
        for h in c["extraction"].get("hindi") or []:
            pages.append({"page_id": h["page_id"], "doc_type": f"Hindi page, read by {h['reader']}", "lines": [l["text"] for l in h["lines"]]})
        store.add_chat(claim_id, "user", body.question)
        use = LlmUse()
        adj = c["adjudication"]
        if not writes_text(pipe.llm):
            ans, cites = chat_fallback(body.question, pages, plan, adj)
        else:
            ctx = "\n\n".join(f"[page:{p['page_id']}] ({p['doc_type']})\n" + "\n".join(p["lines"]) for p in pages)
            ans, cites = chat_answer(pipe.llm, body.question, ctx, plan, adj, use)
        store.add_chat(claim_id, "assistant", ans, cites)
        store.audit(claim_id, body.officer, "officer", "chat_question", {"question": body.question})
        return {"answer": ans, "cites": cites, "mode": pipe.llm.name if writes_text(pipe.llm) else "retrieval"}

    @app.get("/api/claims/{claim_id}/chat", dependencies=[Depends(officer_auth)])
    def chat_history(claim_id: str):
        return store.chat(claim_id)

    # --------------------------------------------------------------------------- static workbench
    if WEB_DIR.exists():
        app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


def _load_seed(store: Store, s: Settings) -> None:
    """Pre-load bill fingerprints of the 60 sample claims so duplicates of *known* bills are caught from the first request."""
    seed = Path(__file__).resolve().parent.parent / "data" / "seed_fingerprints.json"
    if not seed.exists():
        return
    c = store.conn()
    if c.execute("SELECT 1 FROM fingerprints WHERE claim_id LIKE 'SEED:%' LIMIT 1").fetchone():
        return
    now = time.time()
    rows = json.loads(seed.read_text(encoding="utf-8"))
    c.executemany("INSERT INTO fingerprints(claim_id,kind,key,meta,created_at) VALUES(?,?,?,?,?)",
                  [(f"SEED:{r['claim_id']}", r["kind"], r["key"], json.dumps(r.get("meta", {})), now) for r in rows])
