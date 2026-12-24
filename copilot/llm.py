"""LLM layer - deliberately small, deliberately fenced in.

What the LLM is allowed to do          What it is never allowed to do
------------------------------          -------------------------------
1. label a bill line the dictionary       compute or change any amount, percentage, date comparison
   does not know (category + clause)      pick approve / partial / reject / query
2. say which clauses are relevant to      decide that a fraud flag is raised or cleared
   a free-text diagnosis / history        override a deterministic rule
3. phrase the explanation for officers
4. answer officer questions, grounded in one claim's documents (bonus chat)

Every structured answer is *validated against the policy text* before use: a citation must name a clause that exists
and its quote must be a verbatim substring of that clause; otherwise it is dropped (and logged).  If no provider is
configured (``LLM_PROVIDER=none``) everything falls back to the deterministic templates in this file, so the
product works - and the evals are reproducible - with no model at all.

Residency: ``bedrock`` pins the Mumbai region (ap-south-1) and sends only extracted text and clause text, never
page images.  ``anthropic`` (public API) is for development only and is refused unless ``LLM_ALLOW_PUBLIC_API=1``.
"""
from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Protocol

from .policy import PlanRules

log = logging.getLogger("copilot.llm")

CATEGORIES = ("ROOM", "PROPORTIONATE", "FULL", "NON_PAYABLE")


class LLMClient(Protocol):
    name: str

    def complete(self, system: str, user: str, *, max_tokens: int = 800) -> tuple[str, dict]:
        """Return (text, usage{'input_tokens','output_tokens'})."""


class NullLLM:
    name = "none"

    def complete(self, system: str, user: str, *, max_tokens: int = 800) -> tuple[str, dict]:
        raise RuntimeError("no LLM configured")


class BedrockClient:
    """Claude on Amazon Bedrock in ap-south-1 (Mumbai) - data stays in India."""

    def __init__(self, model_id: str, region: str = "ap-south-1"):
        import boto3  # optional dependency
        self.name = f"bedrock:{model_id}"
        self.model_id = model_id
        self.client = boto3.client("bedrock-runtime", region_name=region)

    def complete(self, system: str, user: str, *, max_tokens: int = 800) -> tuple[str, dict]:
        body = {"anthropic_version": "bedrock-2023-05-31", "max_tokens": max_tokens, "system": system,
                "messages": [{"role": "user", "content": user}], "temperature": 0}
        r = self.client.invoke_model(modelId=self.model_id, body=json.dumps(body))
        out = json.loads(r["body"].read())
        return "".join(b.get("text", "") for b in out.get("content", [])), out.get("usage", {})


class AnthropicClient:
    def __init__(self, model: str, api_key: str):
        import requests
        self.name = f"anthropic:{model}"
        self.model, self.key, self._rq = model, api_key, requests

    def complete(self, system: str, user: str, *, max_tokens: int = 800) -> tuple[str, dict]:
        r = self._rq.post("https://api.anthropic.com/v1/messages", timeout=60,
                          headers={"x-api-key": self.key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                          json={"model": self.model, "max_tokens": max_tokens, "system": system, "temperature": 0,
                                "messages": [{"role": "user", "content": user}]})
        r.raise_for_status()
        out = r.json()
        return "".join(b.get("text", "") for b in out.get("content", [])), out.get("usage", {})


def make_llm(provider: str, model: str, region: str) -> LLMClient:
    if provider == "bedrock":
        return BedrockClient(model, region)
    if provider == "anthropic":
        if os.environ.get("LLM_ALLOW_PUBLIC_API") != "1":
            raise RuntimeError("LLM_PROVIDER=anthropic sends data outside India; set LLM_ALLOW_PUBLIC_API=1 for non-production use only")
        return AnthropicClient(model, os.environ["ANTHROPIC_API_KEY"])
    return NullLLM()


# ----------------------------------------------------------------------------------------- validation

def validate_citations(cites: list[dict], plan: PlanRules) -> tuple[list[dict], list[dict]]:
    """Keep only citations whose clause exists and whose quote is verbatim in that clause."""
    ok, bad = [], []
    for c in cites or []:
        cid = str(c.get("clause", "")).strip()
        clause = plan.clause(cid)
        quote = re.sub(r"\s+", " ", str(c.get("quote", ""))).strip().strip('"')
        if clause and quote and quote.lower() in re.sub(r"\s+", " ", clause.text).lower():
            ok.append({"clause": cid, "quote": quote, "why": str(c.get("why", ""))[:300]})
        else:
            bad.append(c)
    return ok, bad


def _json_from(text: str) -> Any:
    m = re.search(r"\{.*\}|\[.*\]", text, re.S)
    if not m:
        raise ValueError("no json in model output")
    return json.loads(m.group(0))


@dataclass
class LlmUse:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, usage: dict) -> None:
        self.calls += 1
        self.input_tokens += int(usage.get("input_tokens", 0))
        self.output_tokens += int(usage.get("output_tokens", 0))


# ----------------------------------------------------------------------------------------- task 1: unknown line labels

SYSTEM_LABEL = (
    "You label hospital bill lines for a health-insurance claims engine. You never compute amounts. "
    "Given the policy clauses and a bill line description, answer ONLY JSON: "
    '{"category": one of ROOM|PROPORTIONATE|FULL|NON_PAYABLE|UNKNOWN, "citations": [{"clause": "<id>", "quote": "<verbatim words from that clause>", "why": "<=20 words"}]}. '
    "PROPORTIONATE lines are those reduced in proportion to room rent (clause 4.2). NON_PAYABLE lines are those listed in 5.1. "
    "Use UNKNOWN if the description does not clearly fall into a category."
)


def label_unknown_lines(llm: LLMClient, plan: PlanRules, descriptions: list[str], use: LlmUse) -> dict[str, dict]:
    """Return {description: {category, citations}} for lines the dictionary could not place. Empty if no LLM / on failure."""
    if isinstance(llm, NullLLM) or not descriptions:
        return {}
    clauses = "\n".join(f"{c.id}: {c.text}" for cid, c in plan.clauses.items() if cid in ("2.1", "4.1", "4.2", "5.1"))
    out: dict[str, dict] = {}
    for d in descriptions:
        try:
            text, usage = llm.complete(SYSTEM_LABEL, f"Policy clauses:\n{clauses}\n\nBill line: {d!r}")
            use.add(usage)
            j = _json_from(text)
            cat = str(j.get("category", "UNKNOWN")).upper()
            cites, _ = validate_citations(j.get("citations", []), plan)
            if cat in CATEGORIES and cites:
                out[d] = {"category": cat, "citations": cites}
        except Exception as e:  # never let a model hiccup block adjudication
            log.warning("label_unknown_lines failed for %r: %s", d, e)
    return out


# ----------------------------------------------------------------------------------------- task 2: clause relevance

SYSTEM_CLAUSES = (
    "You help a claims officer find which policy clauses are relevant to a claim. You do not compute payable amounts or decide. "
    'Answer ONLY JSON: {"relevant": [{"clause": "<id>", "quote": "<verbatim words from that clause>", "why": "<=25 words"}], '
    '"specific_waiting_condition": null | "cataract"|"inguinal hernia"|"knee replacement"|"hysterectomy"|"kidney stones", '
    '"is_accident": true|false|null}.'
)


def interpret_clauses(llm: LLMClient, plan: PlanRules, summary: dict, use: LlmUse) -> dict:
    """LLM reading of free-text diagnosis/procedure/history against the wording.  Advisory: results are cited + validated,
    and only *flags for the officer* are taken from it (the rules engine does not take its word for an exclusion)."""
    if isinstance(llm, NullLLM):
        return {}
    text_clauses = "\n".join(f"{c.id}: {c.text}" for c in plan.clauses.values())
    try:
        text, usage = llm.complete(SYSTEM_CLAUSES, f"Policy ({plan.title}):\n{text_clauses}\n\nClaim facts: {json.dumps(summary, default=str)}", max_tokens=700)
        use.add(usage)
        j = _json_from(text)
        cites, bad = validate_citations(j.get("relevant", []), plan)
        if bad:
            log.warning("dropped %d unverifiable citations", len(bad))
        return {"relevant": cites, "specific_waiting_condition": j.get("specific_waiting_condition"), "is_accident": j.get("is_accident")}
    except Exception as e:
        log.warning("interpret_clauses failed: %s", e)
        return {}


# ----------------------------------------------------------------------------------------- task 3: explanation

def explain(adj: dict, flags: list[dict], llm: LLMClient | None = None, plan: PlanRules | None = None, use: LlmUse | None = None) -> str:
    """Officer-facing summary.  Template-only by default (zero hallucination risk); an LLM paraphrase is accepted only if every
    rupee figure and clause id in it appears in the deterministic facts."""
    base = _template_explanation(adj, flags)
    if llm is None or isinstance(llm, NullLLM) or use is None:
        return base
    try:
        text, usage = llm.complete(
            "Rewrite the facts as 3-5 plain sentences for a claims officer. Use ONLY the numbers and clause ids given. Do not add anything.",
            base, max_tokens=300)
        use.add(usage)
        allowed = set(re.findall(r"\d[\d,]*", base))
        if set(re.findall(r"\d[\d,]*", text)) <= allowed:
            return text.strip()
    except Exception as e:
        log.warning("explain failed: %s", e)
    return base


def _template_explanation(adj: dict, flags: list[dict]) -> str:
    parts = [f"Billed INR {adj['billed']:,.0f}; payable INR {adj['payable']:,.0f} ({adj['decision']})."]
    parts += [r + "." if not r.endswith(".") else r for r in adj["reasons"]]
    for f in flags:
        parts.append(f"Flag {f['flag']}: {f['detail']}.")
    return " ".join(parts)


# ----------------------------------------------------------------------------------------- bonus: grounded chat

SYSTEM_CHAT = (
    "You are a claims-officer copilot. Answer ONLY from the CLAIM DOCUMENTS and POLICY CLAUSES provided. "
    "If the answer is not there, say you cannot find it in this claim's documents. Never invent amounts. "
    "Cite sources inline as [page:<page_id>] or [clause:<id>]. Be concise."
)


def chat_answer(llm: LLMClient, question: str, doc_context: str, plan: PlanRules, adj: dict, use: LlmUse) -> tuple[str, list[str]]:
    ctx = (f"POLICY CLAUSES ({plan.title}):\n" + "\n".join(f"[clause:{c.id}] {c.text}" for c in plan.clauses.values()) +
           f"\n\nSYSTEM ADJUDICATION (authoritative numbers): {json.dumps({k: adj[k] for k in ('decision', 'billed', 'payable', 'reasons', 'clauses')}, default=str)}"
           f"\n\nCLAIM DOCUMENTS:\n{doc_context}")
    text, usage = llm.complete(SYSTEM_CHAT, f"{ctx}\n\nQUESTION: {question}", max_tokens=600)
    use.add(usage)
    cites = sorted(set(re.findall(r"\[(?:page|clause):[^\]]+\]", text)))
    return text.strip(), cites


_WORD = re.compile(r"[a-z0-9]{3,}|[\u0900-\u097f]{3,}")      # Latin or Devanagari words


def chat_fallback(question: str, doc_pages: list[dict], plan: PlanRules, adj: dict) -> tuple[str, list[str]]:
    """Retrieval-only answer when no LLM is configured: surfaces the best matching lines + clauses with citations."""
    q = set(_WORD.findall(question.lower()))
    scored = []
    for p in doc_pages:
        for ln in p["lines"]:
            toks = set(_WORD.findall(ln.lower()))
            s = len(q & toks)
            if s:
                scored.append((s, p["page_id"], p["doc_type"], ln))
    scored.sort(key=lambda x: -x[0])
    cl = [(len(q & set(re.findall(r"[a-z0-9]{3,}", c.text.lower()))), c) for c in plan.clauses.values()]
    cl = [x for x in sorted(cl, key=lambda x: -x[0]) if x[0] >= 2][:2]
    if q & {"payable", "pay", "amount", "decision", "why", "approved", "rejected"}:
        lines = [f"System decision: {adj['decision']}, payable INR {adj['payable']:,.0f} of INR {adj['billed']:,.0f} billed."] + adj["reasons"]
        cites = [f"[clause:{c}]" for c in adj["clauses"]]
        return " ".join(lines) + " " + " ".join(cites), cites
    if not scored and not cl:
        return "I cannot find that in this claim's documents or the policy wording.", []
    out, cites = [], []
    for s, pid, dt, ln in scored[:4]:
        out.append(f"{dt}: \"{ln}\" [page:{pid}]")
        cites.append(f"[page:{pid}]")
    for s, c in cl:
        out.append(f"Clause {c.id}: {c.text} [clause:{c.id}]")
        cites.append(f"[clause:{c.id}]")
    return "\n".join(out), cites
