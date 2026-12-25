"""Sarvam clause suggestions and the spending cap.  No test talks to the real service."""
import json
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from copilot.api import create_app
from copilot.config import Settings
from copilot.fixtures import FixtureCore
from copilot.llm import NullLLM, SarvamChat, make_llm, redact, writes_text
from copilot.spend import SAFETY, CapReached, SpendCap
from copilot.store import Store

ROOT = Path(__file__).resolve().parent.parent
KEY = "test-key-not-real"


class Http:
    """Stands in for ``requests``: records what would be sent."""

    def __init__(self, content=None, status=200, usage=(1500, 100)):
        self.sent, self.status, self.usage = [], status, usage
        self.content = content if content is not None else json.dumps({"clauses": [
            {"clause": "4.3", "quote": "pay double", "why": "the diagnosis is cataract", "applies": True},
            {"clause": "3.1", "why": "not needed", "applies": False},
            {"clause": "3.2", "why": "an illness within 30 days of policy start", "applies": True}, {"clause": "4.3", "why": "again", "applies": True},
            {"clause": "99.9", "why": "no such clause", "applies": True}]})

    def post(self, url, *, headers, json, timeout, allow_redirects):
        self.sent.append((url, headers, json))
        body = {"choices": [{"message": {"content": self.content}}], "usage": {"prompt_tokens": self.usage[0], "completion_tokens": self.usage[1]}}
        return type("R", (), {"status_code": self.status, "json": lambda s: body, "text": f"error for {KEY}"})()


def _run(tmp_path, http, cap=(5, 50), claim="CR005", policy="STH2402664"):
    s = Settings(data_dir=tmp_path / "var", enable_eval_hook=True, workers=1, hindi_reader="none")
    s.ensure_dirs()
    llm = SarvamChat("", KEY, cap=SpendCap(Store(s.data_dir / "copilot.db"), *cap), cache_dir=s.data_dir / "llm_cache", http=http) if http else NullLLM()
    app = create_app(s, core=FixtureCore(ROOT / "evals/fixtures/policies.json"), llm=llm, start_workers=False)
    files = [(f, (ROOT / "evals/cr_pack/claims" / claim / f).read_bytes()) for f in ("bill.pdf", "discharge.pdf")]
    app.state.pipeline.submit(claim, policy, files, network=False, enqueue=False)
    app.state.pipeline.process(claim)
    return app


def test_cap_holds_per_day_in_total_and_under_concurrency(tmp_path):
    st = Store(tmp_path / "a.db")
    cap = SpendCap(st, daily_inr=1.0, total_inr=1.5)
    got = []

    def go():
        for _ in range(10):
            try:
                cap.reserve(0.1 / SAFETY)
                got.append(1)
            except CapReached:
                pass
    ts = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert len(got) in (9, 10) and st.spend(cap._day())[0] <= 1.0                    # 40 tries, never past the cap
    cap._day = lambda: "2099-01-01"                                                  # the next day only the rest of the total is left
    with pytest.raises(CapReached):
        cap.reserve(0.7 / SAFETY)
    cap.reserve(0.4 / SAFETY)
    assert SpendCap(Store(tmp_path / "a.db"), 1.0, 1.5).summary()["total_inr"] <= 1.5   # survives a restart


def test_call_is_settled_cached_and_never_leaks_the_key(tmp_path):
    cap = SpendCap(Store(tmp_path / "a.db"), 5, 50)
    http = Http("{}")
    c = SarvamChat("claude-sonnet-5-5", KEY, cap=cap, cache_dir=tmp_path / "c", http=http)
    assert c.model == "sarvam-105b" and KEY not in c.name
    c.complete("s", "u")
    assert cap.summary()["total_inr"] == pytest.approx((1500 * 10 + 100 * 25) / 1e6 * SAFETY, abs=1e-3)
    assert c.complete("s", "u") == ("{}", {}) and len(http.sent) == 1                # the same question is not paid for twice
    bad = SarvamChat("", KEY, http=Http(status=402))
    with pytest.raises(RuntimeError) as e:
        bad.complete("s", "u")
    assert str(e.value) == "HTTP 402"
    with pytest.raises(RuntimeError, match="needs SARVAM_API_KEY"):
        make_llm("sarvam", "", "")
    assert not writes_text(c) and KEY not in repr(Settings(sarvam_api_key=KEY))


def test_names_are_removed():
    assert redact("Arvind has cataract; ARVIND KULKARNI aged 61", ["Arvind Kulkarni", None]) == "[patient] has cataract; [patient] [patient] aged 61"
    assert redact("no name", [None]) == "no name"


def test_claim_gets_verified_suggestions_and_the_same_decision(tmp_path):
    http = Http()
    app = _run(tmp_path, http)
    plain = _run(tmp_path / "off", None).state.store.get_claim("CR005")
    c = app.state.store.get_claim("CR005")
    assert (c["decision"], c["payable"]) == (plain["decision"], plain["payable"]) == ("partial", 21000)
    assert c["result"]["explanation"] == plain["result"]["explanation"]
    got, dated = c["result"]["llm"]["clauses"]["relevant"]                                      # invented and repeated clauses are dropped
    assert dated["clause"] == "3.2" and dated["why"] == ""                                # it was given no dates to say that
    assert got["clause"] == "4.3" and got["quote"].startswith("Cataract sub-limit.")      # quoted from the policy, not by the model
    (url, headers, body), = http.sent                                                     # one call: clauses only, no explanation call
    text = json.dumps(body, ensure_ascii=False)
    assert "Cataract" in text and KEY not in text
    for private in ("Arvind", "Kulkarni", "STH2402664", "50,000.00", "CR005"):
        assert private not in text
    with TestClient(app) as cl:
        a = cl.post("/api/claims/CR005/chat", json={"question": "why was it reduced?"}).json()
        assert a["mode"] == "retrieval" and len(http.sent) == 1                           # chat never sends the documents
        assert KEY not in cl.get("/healthz").text + cl.get("/api/claims/CR005").text + cl.get("/api/metrics").text
        assert cl.get("/api/metrics").json()["external_spend"]["calls"] == 1
        hook = cl.get("/api/eval/claims/CR005").json()["result"]
        assert "llm" not in hook
        sent = [x for x in cl.get("/api/claims/CR005").json()["audit"] if x["action"] == "clauses_suggested"]
        assert sent[0]["detail"]["clauses"] == ["4.3", "3.2"]


@pytest.mark.parametrize("http,cap,why", [(Http(status=402), (5, 50), "HTTP 402"), (Http(), (0, 50), "spending cap reached"), (Http("not json"), (5, 50), "ValueError")])
def test_claim_is_decided_without_the_service(tmp_path, http, cap, why):
    c = _run(tmp_path, http, cap).state.store.get_claim("CR005")
    assert (c["status"], c["decision"], c["payable"]) == ("ready", "partial", 21000)
    assert c["result"]["llm"]["clauses"] == {"error": why}
    assert len(http.sent) == (0 if "cap" in why else 1)
