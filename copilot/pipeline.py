"""Async claim pipeline.

    upload -> queue -> [ingest(OCR) -> extract -> policy(core) -> fraud -> adjudicate -> finalize] -> ready

* A claim is a durable row in SQLite; the in-memory queue is only a wake-up signal.  On start-up every claim still
  ``queued``/``processing`` is re-queued, so a crash or redeploy loses no work.
* Each step records its own latency and cost (``steps`` table) -> progress bar in the workbench + the per-step latency
  and INR-per-claim numbers in the evals.
* Transient failures (core busy, timeouts, I/O) retry the *whole claim* with exponential back-off up to
  ``max_attempts``; every attempt is a numbered ``run`` in the audit log.  Permanent failures end in ``failed`` with the
  reason - never a silent drop.  A single unreadable file does not fail the claim: it is reported and the rest proceeds.
"""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import threading
import time
import traceback
from datetime import date
from pathlib import Path
from typing import Callable

from .assemble import assemble, dedupe_docs
from .config import Settings
from .core_soap import CoreClient, CoreError
from .extract import DocResult, extract_page, plausible_name
from .fraud import bill_fingerprints, detect
from .hindi import LOW_CONF, HindiReader, ReaderError, needs_reading, read_page
from .llm import LLMClient, LlmUse, NullLLM, explain, interpret_clauses, label_unknown_lines, redact
from .ocr import PageImage, ocr_file, sha256_file
from .policy import PlanRules, RuleBook, load_rulebook, plan_key_from_core
from .rules import ClaimFacts, LineItem, Member, adjudicate
from .spend import CapReached, SpendCap
from .store import Store
from .textutil import norm

log = logging.getLogger("copilot.pipeline")

# Indicative Claude pricing (USD per million tokens) used only for the cost metric when an LLM is configured.
LLM_PRICE_USD_PER_M = {"input": 3.0, "output": 15.0}
FRAUD_NAMES = {"duplicate_bill", "impossible_dates", "total_mismatch", "name_age_mismatch"}


class Transient(Exception):
    pass


class Pipeline:
    def __init__(self, settings: Settings, store: Store, core: CoreClient | None = None, llm: LLMClient | None = None,
                 today: date | None = None, sleep: Callable[[float], None] = time.sleep, hindi: HindiReader | None = None,
                 cap: SpendCap | None = None):
        self.s = settings
        self.store = store
        self.core = core
        self.llm = llm or NullLLM()
        self.hindi = hindi
        self.cap = cap
        self.today = today or date.today()
        self._sleep = sleep
        self.q: queue.Queue[str] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._queued: set[str] = set()
        self._ocr_seconds: dict[str, float] = {}
        self._qlock = threading.Lock()
        self.on_decided: Callable[[str], None] | None = None   # hook: auto-push to core etc.

    # ------------------------------------------------------------------ plans
    def rulebook(self) -> RuleBook:
        return load_rulebook(str(self.s.policies_dir), str(self.s.policy_overlay))

    def plans(self) -> dict[str, PlanRules]:
        """The newest rule set (policy browser, chat).  Adjudication picks the version by admission date."""
        return self.rulebook().latest()

    def network_status(self, submitted: int | None, hospital: str) -> tuple[bool | None, str]:
        """Hospital-network status: what the submitter said (hook flag or officer), else Starr's network list, else unknown."""
        if submitted is not None:
            return bool(submitted), "submitted"
        try:
            reg = json.loads(Path(self.s.network_hospitals).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            reg = {}
        h = norm(hospital)
        if h:
            if any(norm(x) == h for x in reg.get("in_network", [])):
                return True, "network list"
            if any(norm(x) == h for x in reg.get("out_of_network", [])):
                return False, "network list"
        return None, "unknown"

    # ------------------------------------------------------------------ queue / workers
    def start(self) -> None:
        for cid in self.store.claims_in_status("queued", "processing"):   # crash recovery
            self.enqueue(cid)
        for i in range(self.s.workers):
            t = threading.Thread(target=self._worker, name=f"claim-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()

    def enqueue(self, claim_id: str) -> None:
        with self._qlock:
            if claim_id in self._queued:
                return
            self._queued.add(claim_id)
        self.q.put(claim_id)

    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                cid = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.process(cid)
            except Exception:                                   # pragma: no cover - process() already catches
                log.exception("worker crashed on %s", cid)
            finally:
                with self._qlock:
                    self._queued.discard(cid)

    def submit(self, claim_id: str, policy_number: str, files: list[tuple[str, bytes]], *, source: str = "upload",
               urls: dict[str, str] | None = None, network: bool | None = True, enqueue: bool = True) -> dict:
        """Persist uploaded files and queue the claim.  Idempotent: the same claim_id + identical bytes does not reprocess.

        ``network``: is the hospital in Starr's network (the eval hook always says); ``None`` = unknown, resolved from the
        hospital name against the network list, else left for the officer to set."""
        up = self.s.data_dir / "uploads" / claim_id
        existing = self.store.get_claim(claim_id)
        new_hashes = sorted(hashlib.sha256(b).hexdigest() for _, b in files)
        net = None if network is None else int(bool(network))
        if existing and existing["status"] in ("queued", "processing", "ready") and \
                sorted(f["sha256"] for f in self.store.files(claim_id)) == new_hashes and \
                existing.get("policy_number") == policy_number and existing.get("network") == net:
            return {"claim_id": claim_id, "status": existing["status"], "deduplicated": True}
        up.mkdir(parents=True, exist_ok=True)
        self.store.clear_files(claim_id)
        for name, data in files:
            safe = Path(name).name or "file"
            p = up / safe
            p.write_bytes(data)
            self.store.add_file(claim_id, safe, hashlib.sha256(data).hexdigest(), str(p), len(data), (urls or {}).get(name))
        self.store.upsert_claim(claim_id, policy_number=policy_number, status="queued", stage="queued", progress=0.0, error=None,
                                attempts=0, source=source, network=net, network_source=None if net is None else "submitted",
                                submitted_at=time.time(), files_total=len(files), files_done=0,
                                decision=None, payable=None, result_json=None, review_status="pending",
                                final_decision=None, final_payable=None, reviewer=None, decided_at=None)
        self.store.audit(claim_id, "system", "system", "claim_received",
                         {"files": [n for n, _ in files], "policy_number": policy_number, "source": source, "network": network})
        if enqueue:
            self.enqueue(claim_id)
        return {"claim_id": claim_id, "status": "queued", "deduplicated": False}

    # ------------------------------------------------------------------ one claim, with retries
    def process(self, claim_id: str) -> dict | None:
        c = self.store.get_claim(claim_id)
        if not c:
            return None
        attempt = (c.get("attempts") or 0)
        last_err = ""
        while attempt < self.s.max_attempts:
            attempt += 1
            self.store.upsert_claim(claim_id, status="processing", attempts=attempt, stage="starting")
            self.store.audit(claim_id, "system", "system", "processing_started", {"attempt": attempt})
            try:
                return self._run(claim_id, attempt)
            except (Transient, CoreError, OSError, TimeoutError) as e:
                last_err = f"{type(e).__name__}: {e}"
                retryable = not isinstance(e, CoreError) or e.retryable
                self.store.audit(claim_id, "system", "system", "attempt_failed", {"attempt": attempt, "error": last_err, "retry": retryable and attempt < self.s.max_attempts})
                if not retryable:
                    break
                self._sleep(min(30.0, 1.5 * 2 ** (attempt - 1)))
            except Exception as e:
                last_err = f"{type(e).__name__}: {e}"
                log.error("claim %s failed: %s", claim_id, traceback.format_exc())
                self.store.audit(claim_id, "system", "system", "attempt_failed", {"attempt": attempt, "error": last_err, "retry": False})
                break
        self.store.upsert_claim(claim_id, status="failed", stage="failed", error=last_err)
        self.store.audit(claim_id, "system", "system", "claim_failed", {"error": last_err})
        return None

    # ------------------------------------------------------------------ the steps
    def _step(self, claim_id: str, run: int, name: str, fn, *, progress: float, cost: float = 0.0):
        self.store.upsert_claim(claim_id, stage=name, progress=progress)
        t0, w0 = time.time(), time.perf_counter()
        try:
            out = fn()
        except Exception as e:
            self.store.add_step(claim_id, run, name, "error", t0, (time.perf_counter() - w0) * 1000, 0.0, f"{type(e).__name__}: {e}")
            raise
        self.store.add_step(claim_id, run, name, "ok", t0, (time.perf_counter() - w0) * 1000, cost, "")
        return out

    def _run(self, claim_id: str, run: int) -> dict:
        c = self.store.get_claim(claim_id)
        files = self.store.files(claim_id)
        use = LlmUse()
        quality: list[dict] = []
        cpu0 = time.process_time()

        # ---- 1. ingest: render + OCR every file (per-file progress) ------------------------------------------
        pages: list[PageImage] = []
        hashes: dict[str, str] = {}
        bad_files: list[dict] = []
        t0, w0 = time.time(), time.perf_counter()
        for i, f in enumerate(files):
            self.store.upsert_claim(claim_id, stage=f"ocr {f['name']}", progress=0.05 + 0.45 * i / max(1, len(files)), files_done=i)
            try:
                pgs = ocr_file(f["path"], data_dir=self.s.data_dir, engine=self.s.ocr_engine, dpi=self.s.ocr_dpi)
                pages.extend(pgs)
                hashes[f["name"]] = f["sha256"]
            except Exception as e:           # one bad file must not sink the claim
                bad_files.append({"file": f["name"], "error": f"{type(e).__name__}: {e}"})
                quality.append({"type": "unreadable_file", "detail": f"{f['name']}: {e}"})
                self.store.audit(claim_id, "system", "system", "file_unreadable", {"file": f["name"], "error": str(e)})
        self._ocr_seconds[claim_id] = sum(p.ocr_seconds for p in pages)
        self.store.add_step(claim_id, run, "ingest_ocr", "ok", t0, (time.perf_counter() - w0) * 1000, 0.0,
                            json.dumps({"files": len(files), "pages": len(pages), "bad": len(bad_files)}))
        self.store.upsert_claim(claim_id, files_done=len(files))
        if not pages:
            raise ValueError("no readable pages in any uploaded file")

        # ---- 2. classify + extract ----------------------------------------------------------------------------
        def _extract():
            return [extract_page(p) for p in pages]
        docs: list[DocResult] = self._step(claim_id, run, "classify_extract", _extract, progress=0.55)
        # cheap *cost* attribution: CPU seconds actually burnt by this process for the claim so far
        docs, dropped = dedupe_docs(docs, hashes)
        for d in dropped:
            self.store.audit(claim_id, "system", "system", "duplicate_page_dropped", d)

        # ---- 2b. pages the local OCR could not read (Hindi): optional, advisory second reader ----------------------
        kept = {d.page_id: d for d in docs}
        unread = [p for p in pages if p.page_id in kept and needs_reading(p)]
        hindi: list[dict] = []
        if unread:
            hindi = self._step(claim_id, run, "hindi_reader", lambda: self._read_hindi(claim_id, unread, kept, quality), progress=0.6)

        # ---- 3. policy / member from the core system ------------------------------------------------------------
        core_rec = self._step(claim_id, run, "core_policy", lambda: self._policy(c["policy_number"], quality), progress=0.65)

        extraction = assemble(docs, core_rec)
        extraction["dropped_duplicates"] = dropped
        extraction["unreadable_files"] = bad_files
        extraction["hindi"] = hindi

        # ---- 4. fraud + quality signals ---------------------------------------------------------------------------
        bill_files = {d.file for d in docs if d.doc_type == "bill"}
        fraud = self._step(claim_id, run, "fraud_checks",
                           lambda: detect(docs, extraction, core_rec, self.store, claim_id, self.today, {k: v for k, v in hashes.items() if k in bill_files}),
                           progress=0.75)
        fraud["quality"] += quality

        # ---- 5. adjudication (deterministic) + advisory LLM -----------------------------------------------------------
        adj_result, adj = self._step(claim_id, run, "adjudicate", lambda: self._adjudicate(claim_id, extraction, core_rec, docs, use, c), progress=0.88)

        # ---- 6. finalize -----------------------------------------------------------------------------------------------
        def _final():
            return self._finalize(claim_id, extraction, fraud, adj, adj_result, core_rec, use, cpu0)
        result = self._step(claim_id, run, "finalize", _final, progress=0.97)
        self.store.upsert_claim(claim_id, status="ready", stage="ready", progress=1.0, decided_at=time.time(), error=None)
        self.store.audit(claim_id, "system", "system", "decision_proposed", {"decision": result["decision"], "payable": result["payable_amount"],
                                                                              "fraud_flags": result["fraud_flags"], "clauses": result["clauses"]})
        if self.on_decided:
            try:
                self.on_decided(claim_id)
            except Exception:
                log.exception("on_decided hook failed for %s", claim_id)
        return result

    # ------------------------------------------------------------------ helpers
    def _read_hindi(self, claim_id: str, unread: list[PageImage], docs: dict[str, DocResult], quality: list[dict]) -> list[dict]:
        """Read the pages the local OCR could not.  Every page sent out is audited; no failure here fails the claim."""
        out: list[dict] = []
        cache = self.s.data_dir / "ocr_cache"
        problem = "" if self.hindi else "no Hindi reader is configured"
        for i, p in enumerate(dict((p.page_id, p) for p in unread).values()):
            # Scraps the local OCR made of a Hindi name ("3") are not evidence of a name mismatch.  A name it did read
            # clearly stays in the fraud check, also on a page that is otherwise hard to read.
            name = docs[p.page_id].fields.get("patient_name")
            if name and (name.get("conf", 0) < LOW_CONF or not plausible_name(name.get("value"))):
                del docs[p.page_id].fields["patient_name"]
                docs[p.page_id].notes.append("patient name unreadable by the local OCR")
            where = f"{p.file} page {p.page_no}"
            if not problem and i >= self.s.hindi_max_pages:
                problem = f"limit of {self.s.hindi_max_pages} pages per claim reached"
            if not problem:
                try:
                    if not (cache / f"{p.page_id}.{self.hindi.name}.json").exists():
                        if self.cap:
                            self.cap.reserve(self.s.hindi_inr_per_page)
                        self.store.audit(claim_id, "system", "system", "page_sent_to_hindi_reader",
                                         {"file": p.file, "page_no": p.page_no, "page_id": p.page_id, "reader": self.hindi.name})
                    r = read_page(self.hindi, p, cache)
                    if r:
                        out.append(r)
                        quality.append({"type": "hindi_page", "page_id": p.page_id,
                                        "detail": f"{where} is in Hindi, read by {r['reader']}. Check it: it was not used in the decision"})
                    else:
                        quality.append({"type": "unread_page", "page_id": p.page_id, "detail": f"{where} is hard to read and holds no Hindi text"})
                    continue
                except Exception as e:           # and do not keep trying the other pages against a reader that is down
                    problem = f"{self.hindi.name} failed: {e}" if isinstance(e, (ReaderError, CapReached)) else f"{self.hindi.name} failed: {type(e).__name__}"
                    log.warning("hindi reader failed on %s: %s", p.page_id, problem)
                    self.store.audit(claim_id, "system", "system", "hindi_reader_failed", {"page_id": p.page_id, "error": problem})
            quality.append({"type": "unread_page", "page_id": p.page_id,
                            "detail": f"{where} could not be read locally, it may be handwritten Hindi ({problem}). Read it yourself"})
        return out

    def _policy(self, policy_number: str, quality: list[dict]) -> dict | None:
        cached = self.store.cached_policy(policy_number, 3600)
        if cached:
            return cached
        if self.core is None:
            quality.append({"type": "core_unavailable", "detail": "policy record not fetched from core; member data taken from documents only"})
            return None
        try:
            rec = self.core.get_policy(policy_number).to_dict()
        except CoreError as e:
            if e.code == "POLICY_NOT_FOUND":
                quality.append({"type": "policy_not_found", "detail": f"policy {policy_number} not found in core"})
                return None
            raise
        self.store.cache_policy(policy_number, rec)
        return rec

    def _adjudicate(self, claim_id: str, ex: dict, core_rec: dict | None, docs: list[DocResult], use: LlmUse, claim: dict):
        F = ex["fields"]
        def d(x):
            try:
                return date.fromisoformat(x) if x else None
            except ValueError:
                return None
        member = None
        plan = None
        if core_rec:
            member = Member(plan=plan_key_from_core(core_rec["plan"]), sum_insured=core_rec["sum_insured"],
                            first_policy_start=d(core_rec["first_policy_start"]), dob=d(core_rec["dob"]), age=core_rec["age"])
        else:
            ids = [x for x in docs if x.doc_type == "id"]
            if ids and ids[0].fields.get("plan") and ids[0].fields.get("sum_insured"):
                pk = plan_key_from_core(ids[0].fields["plan"]["value"])
                member = Member(plan=pk, sum_insured=float(ids[0].fields["sum_insured"]["value"]), first_policy_start=None,
                                dob=d(ids[0].fields.get("dob", {}).get("value")))
        if member is None:
            return None, None
        admission = d(F.get("admission_date", {}).get("value"))
        # rule version by ADMISSION date (the change request's cut-off), not by the day we process the claim; an
        # unreadable admission date falls back to the processing date and is visible as such in the result
        plan = self.rulebook().plans_on(admission or self.today)[member.plan]
        network, net_src = self.network_status(claim.get("network"), ex.get("hospital", ""))
        if claim.get("network_source") == "officer":
            net_src = "officer"
        room = ex.get("room") or {}
        facts = ClaimFacts(
            claim_id=claim_id, admission_date=admission, discharge_date=d(F.get("discharge_date", {}).get("value")),
            diagnosis=F.get("diagnosis", {}).get("value", ""), procedure=ex.get("procedure", ""), history=ex.get("history", ""),
            lines=[LineItem(li["description"], li["amount"] or 0.0, li["src"]) for li in ex["line_items"]],
            room_text=room.get("text", ""), room_rate_per_day=room.get("rate"), room_days=room.get("days"),
            network=network, care_note=ex.get("care_note", ""))
        # derive the day-rate from amount/days when OCR misread the printed rate (amount is checked against the total)
        adj = adjudicate(facts, member, plan, approve_tolerance=self.s.approve_tolerance)
        llm_note = {}
        if adj.needs_review and not isinstance(self.llm, NullLLM):
            labels = label_unknown_lines(self.llm, plan, adj.needs_review, use)
            if labels:
                llm_note["line_labels"] = labels      # advisory only: shown to the officer, never applied to the number
        if not isinstance(self.llm, NullLLM):
            names = [F.get("patient_name", {}).get("value"), (core_rec or {}).get("member_name")]
            summary = {k: redact(v or "", names) for k, v in (("diagnosis", facts.diagnosis), ("procedure", facts.procedure), ("history", facts.history))}
            llm_note["clauses"] = interpret_clauses(self.llm, plan, summary, use)
            self.store.audit(claim_id, "system", "system", "clauses_suggested",
                             {"llm": self.llm.name, "fields_sent": [k for k, v in summary.items() if v],
                              "clauses": [x["clause"] for x in llm_note["clauses"].get("relevant", [])], "error": llm_note["clauses"].get("error")})
        return {"member": member, "plan": plan, "llm": llm_note, "network_source": net_src,
                "admission_date_known": admission is not None}, adj

    def _finalize(self, claim_id: str, ex: dict, fraud: dict, adj, adj_ctx, core_rec: dict | None, use: LlmUse, cpu0: float) -> dict:
        F = ex["fields"]
        flags = [f for f in fraud["flags"] if f["flag"] in FRAUD_NAMES]
        flag_names = sorted({f["flag"] for f in flags})
        reasons: list[str] = []
        if adj is None:
            decision, payable = "query", 0
            reasons.append("Member / policy data unavailable - sent to an officer")
            adj_dict = {"decision": "query", "billed": F.get("total_billed", {}).get("value", 0), "payable": 0, "lines": [], "steps": [],
                        "reasons": reasons, "clauses": [], "claim_type": "unknown", "needs_review": [], "citations": []}
        else:
            decision, payable = adj.decision, adj.payable
            adj_dict = adj.to_dict()
            reasons = list(adj.reasons)
        if flags:
            decision = "query"
            reasons.insert(0, "Sent to officer: " + "; ".join(f["detail"] for f in flags))
        elif any(q["type"] in ("missing_document",) for q in fraud["quality"]) and decision != "reject":
            if any("no bill" in q["detail"] for q in fraud["quality"]):
                decision = "query"
                reasons.insert(0, "No bill found among the uploaded pages")
        if adj is not None and adj.needs_review and decision in ("approve", "partial"):
            decision = "query"
            reasons.insert(0, "Unrecognised bill line(s) need officer confirmation: " + ", ".join(adj.needs_review))
        if adj is not None and adj.open_items and decision in ("approve", "partial"):
            decision = "query"
            reasons[0:0] = adj.open_items
        if adj_ctx and not adj_ctx.get("admission_date_known"):
            reasons.append(f"Admission date unreadable: rules version {adj.rules_version} chosen by processing date")
        adj_dict["decision_final"] = decision
        fields = {
            "patient_name": F.get("patient_name", {}).get("value"),
            "admission_date": F.get("admission_date", {}).get("value"),
            "discharge_date": F.get("discharge_date", {}).get("value"),
            "diagnosis": F.get("diagnosis", {}).get("value"),
            "total_billed": F.get("total_billed", {}).get("value"),
        }
        explanation = explain({**adj_dict, "reasons": reasons, "decision": decision, "payable": payable}, flags, self.llm, adj_ctx and adj_ctx["plan"], use)
        # ---- cost model (INR): compute + LLM tokens + pages read by the Hindi reader; OCR/rules are local
        # worker-seconds consumed: OCR time (recorded with the cached OCR, so it is honest on re-runs) plus every other step
        others = sum(st["ms"] for st in self.store.steps(claim_id) if st["step"] not in ("ingest_ocr",)) / 1000.0
        cpu_s = self._ocr_seconds.get(claim_id, 0.0) + others
        price = getattr(self.llm, "INR_PER_M", None) or {k: v * self.s.inr_per_usd for k, v in LLM_PRICE_USD_PER_M.items()}
        llm_inr = (use.input_tokens * price["input"] + use.output_tokens * price["output"]) / 1e6
        hindi_inr = len(ex.get("hindi") or []) * self.s.hindi_inr_per_page
        cost = round(cpu_s * self.s.compute_inr_per_cpu_second + llm_inr + hindi_inr, 4)
        result = {
            "decision": decision, "payable_amount": payable, "fields": fields, "fraud_flags": flag_names,
            "reasons": reasons, "clauses": adj_dict.get("clauses", []), "citations": adj_dict.get("citations", []),
            "explanation": explanation, "claim_type": adj_dict.get("claim_type"), "procedure_type": adj_dict.get("procedure_type"),
            "rules_version": adj_dict.get("rules_version"), "network": adj_dict.get("network"),
            "network_source": adj_ctx.get("network_source") if adj_ctx else None, "hospital": ex.get("hospital"),
            "quality": fraud["quality"],
            "needs_officer": decision == "query" or bool(flags),
            "plan": adj_ctx["member"].plan if adj_ctx else None,
            "llm": adj_ctx["llm"] if adj_ctx else {}, "cost_inr": cost, "llm_usage": use.__dict__,
        }
        self.store.upsert_claim(claim_id, decision=decision, payable=payable, result_json=json.dumps(result, default=str),
                                extraction_json=json.dumps(ex, default=str), adjudication_json=json.dumps(adj_dict, default=str),
                                fraud_json=json.dumps({"flags": fraud["flags"], "quality": fraud["quality"]}, default=str),
                                core_json=json.dumps(core_rec) if core_rec else None, claim_type=adj_dict.get("claim_type"), cost_inr=cost,
                                rules_version=adj_dict.get("rules_version"))
        self.store.replace_fingerprints(claim_id, [(k, key, {"file": m.get("file"), "bill_no": m.get("bill_no")}) for k, key, m in
                                                    bill_fingerprints([_doc_from_dict(d) for d in ex["docs"]])]
                                        + [("file_sha", h, {"file": f}) for f, h in self._bill_hashes(claim_id, ex)])
        return result

    # ------------------------------------------------------------------ officer correction -> deterministic re-run
    def apply_correction(self, claim_id: str, officer: str, target: str, value, reason: str) -> dict:
        """An officer fixes a misread value.  The OCR is not re-run: the corrected value is written into the page result,
        then assembly -> fraud -> adjudication -> finalize are recomputed deterministically.  Fully audited."""
        c = self.store.get_claim(claim_id)
        ex = c["extraction"]
        docs = [_doc_from_dict(d) for d in ex["docs"]]
        old = None
        if target.startswith("line:"):
            idx = int(target.split(":", 1)[1])
            flat = [li for d in docs if d.doc_type == "bill" for li in d.line_items]
            if not 0 <= idx < len(flat):
                raise ValueError("no such line item")
            li = flat[idx]
            if isinstance(value, dict):
                old = {"description": li["description"], "amount": li["amount"]}
                if "amount" in value:
                    li["amount"] = float(value["amount"])
                if "description" in value:
                    li["description"] = str(value["description"])[:120]
            else:
                old = li["amount"]
                li["amount"] = float(value)
            li["corrected_by"] = officer
        elif target.startswith("field:"):
            name = target.split(":", 1)[1]
            if name not in ("patient_name", "admission_date", "discharge_date", "diagnosis", "printed_total"):
                raise ValueError("field not correctable")
            if name.endswith("_date"):
                date.fromisoformat(str(value))
            doc = next((d for d in docs if name in d.fields), None)
            if doc is None:
                raise ValueError("field not found on any document")
            for d in docs:
                if name in d.fields and d.doc_type == doc.doc_type:
                    old = d.fields[name]["value"]
                    d.fields[name]["value"] = float(value) if name == "printed_total" else value
                    d.fields[name]["corrected_by"] = officer
        else:
            raise ValueError("target must be line:<n> or field:<name>")
        self.store.add_correction(claim_id, officer, target, old, value, reason)
        self.store.audit(claim_id, officer, "officer", "field_corrected", {"target": target, "old": old, "new": value, "reason": reason})
        return self._recompute(claim_id, c, docs, f"correction {target}")

    def set_network(self, claim_id: str, officer: str, network: bool, reason: str) -> dict:
        """The officer states whether the hospital is in Starr's network (when the network list does not know it, or to
        correct it).  Re-adjudicates deterministically from the stored extraction.  Fully audited."""
        c = self.store.get_claim(claim_id)
        old = {"network": c.get("network"), "source": c.get("network_source")}
        self.store.upsert_claim(claim_id, network=int(bool(network)), network_source="officer")
        self.store.audit(claim_id, officer, "officer", "network_status_set", {"old": old, "new": bool(network), "reason": reason})
        c = self.store.get_claim(claim_id)
        docs = [_doc_from_dict(d) for d in c["extraction"]["docs"]]
        return self._recompute(claim_id, c, docs, "network status")

    def _recompute(self, claim_id: str, c: dict, docs: list[DocResult], cause: str) -> dict:
        """assemble -> fraud -> adjudicate -> finalize on stored page results (no OCR), after an officer changed an input."""
        ex = c["extraction"]
        core_rec = c.get("core")
        ex2 = assemble(docs, core_rec)
        ex2["dropped_duplicates"] = ex.get("dropped_duplicates", [])
        ex2["unreadable_files"] = ex.get("unreadable_files", [])
        ex2["hindi"] = ex.get("hindi", [])
        hashes = {f["name"]: f["sha256"] for f in self.store.files(claim_id)}
        bill_files = {d.file for d in docs if d.doc_type == "bill"}
        fraud = detect(docs, ex2, core_rec, self.store, claim_id, self.today, {k: v for k, v in hashes.items() if k in bill_files})
        fraud["quality"] += [q for q in (c.get("fraud") or {}).get("quality", []) if q["type"] in ("unreadable_file", "core_unavailable", "policy_not_found", "hindi_page", "unread_page")]
        use = LlmUse()
        adj_ctx, adj = self._adjudicate(claim_id, ex2, core_rec, docs, use, c)
        result = self._finalize(claim_id, ex2, fraud, adj, adj_ctx, core_rec, use, time.process_time())
        self.store.upsert_claim(claim_id, review_status="pending", reviewer=None, final_decision=None, final_payable=None,
                                version=(c.get("version") or 1) + 1)
        self.store.audit(claim_id, "system", "system", "decision_recomputed", {"after": cause, "decision": result["decision"], "payable": result["payable_amount"]})
        return result

    def _bill_hashes(self, claim_id: str, ex: dict) -> list[tuple[str, str]]:
        by_name = {f["name"]: f["sha256"] for f in self.store.files(claim_id)}
        return [(d["file"], by_name[d["file"]]) for d in ex["docs"] if d["doc_type"] == "bill" and d["file"] in by_name]


def _doc_from_dict(d: dict) -> DocResult:
    return DocResult(doc_type=d["doc_type"], page_id=d["page_id"], file=d["file"], page_no=d["page_no"], fields=d["fields"],
                     line_items=d["line_items"], confidence=d["confidence"], class_conf=d["class_conf"], notes=d["notes"])
