"""End-to-end: real OCR + extraction + rules on pack claims, offline core fixture, HTTP hook through TestClient."""
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from copilot.api import create_app
from copilot.config import Settings
from copilot.fixtures import FixtureCore

ROOT = Path(__file__).resolve().parent.parent
GOLD = {g["claim_id"]: g for g in json.loads((ROOT / "evals/gold/gold_set_20.json").read_text())}


@pytest.fixture()
def app(tmp_path, monkeypatch):
    s = Settings(data_dir=tmp_path / "var", enable_eval_hook=True, workers=1)
    s.ensure_dirs()
    core = FixtureCore(ROOT / "evals/fixtures/policies.json")
    a = create_app(s, core=core)
    return a


def _files(pack, cid):
    idx = {c["claim_id"]: c for c in json.loads((pack / "claims_index.json").read_text())}
    return idx[cid], [(f, (pack / "claims" / cid / f).read_bytes()) for f in idx[cid]["files"]]


def _wait(client, url, secs=240):
    t = time.time()
    while time.time() - t < secs:
        r = client.get(url).json()
        if r["status"] in ("ready", "failed"):
            return r
        time.sleep(1)
    raise AssertionError("timeout")


@pytest.mark.parametrize("cid", ["CLM001", "CLM003", "CLM008"])
def test_claim_matches_gold(app, pack, cid):
    meta, files = _files(pack, cid)
    pipe = app.state.pipeline
    pipe.submit(cid, meta["policy_number"], files, enqueue=False)
    pipe.process(cid)
    with TestClient(app) as client:
        r = client.get(f"/api/eval/claims/{cid}").json()
    g = GOLD[cid]
    assert r["status"] == "ready"
    res = r["result"]
    assert res["decision"] == g["decision"]
    assert abs(res["payable_amount"] - g["payable_amount"]) <= 1
    for f in ("patient_name", "admission_date", "discharge_date", "diagnosis"):
        assert res["fields"][f] == g[f], f
    assert abs(res["fields"]["total_billed"] - g["total_billed"]) < 0.5
    if cid == "CLM008":
        assert "total_mismatch" in res["fraud_flags"]
    else:
        assert res["fraud_flags"] == []


def test_override_requires_reason_and_is_audited(app, pack):
    meta, files = _files(pack, "CLM001")
    pipe = app.state.pipeline
    pipe.submit("CLM001", meta["policy_number"], files, enqueue=False)
    pipe.process("CLM001")
    with TestClient(app) as c:
        bad = c.post("/api/claims/CLM001/override", json={"officer": "asha", "decision": "partial", "payable": 40000, "reason": ""})
        assert bad.status_code == 422
        ok = c.post("/api/claims/CLM001/override", json={"officer": "asha", "decision": "partial", "payable": 40000, "reason": "non-payable consumables disputed"})
        assert ok.status_code == 200
        d = c.get("/api/claims/CLM001").json()
        assert d["effective_decision"] == "partial" and d["effective_payable"] == 40000 and d["decision"] == "approve"
        assert any(a["action"] == "officer_overridden" and a["detail"]["reason"] for a in d["audit"])
        assert c.get("/api/audit/verify").json()["ok"] is True


def test_duplicate_bill_across_claims_flagged(app, pack):
    meta, files = _files(pack, "CLM001")
    pipe = app.state.pipeline
    pipe.submit("CLM001", meta["policy_number"], files, enqueue=False)
    pipe.process("CLM001")
    # same documents re-submitted under another claim id
    pipe.submit("CLM999", meta["policy_number"], files, enqueue=False)
    pipe.process("CLM999")
    res = app.state.store.get_claim("CLM999")["result"]
    assert "duplicate_bill" in res["fraud_flags"] and res["decision"] == "query"
