"""M7 end to end: real OCR + extraction + rules on the change-request eval pack, through the HTTP API."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from copilot.api import create_app
from copilot.config import Settings
from copilot.fixtures import FixtureCore

ROOT = Path(__file__).resolve().parent.parent
PACK = ROOT / "evals" / "cr_pack"
IDX = {c["claim_id"]: c for c in json.loads((PACK / "claims_index.json").read_text(encoding="utf-8"))}
HOOK_RESULT_KEYS = {"decision", "payable_amount", "fields", "fraud_flags", "claim_type"}


@pytest.fixture()
def app(tmp_path):
    reg = tmp_path / "network.json"     # Greenfield (CR002) is listed as non-network; Silverbrook (CR003) is not listed
    reg.write_text(json.dumps({"in_network": [], "out_of_network": ["Greenfield Harbor Hospital"]}), encoding="utf-8")
    s = Settings(data_dir=tmp_path / "var", enable_eval_hook=True, workers=1, network_hospitals=reg)
    s.ensure_dirs()
    return create_app(s, core=FixtureCore(ROOT / "evals/fixtures/policies.json"))


def _submit(app, cid, network, as_id=None):
    meta = IDX[cid]
    files = [(f, (PACK / "claims" / cid / f).read_bytes()) for f in meta["files"]]
    pipe = app.state.pipeline
    pipe.submit(as_id or cid, meta["policy_number"], files, network=network, enqueue=False)
    pipe.process(as_id or cid)


def test_hook_reports_daycare_claim_type(app):
    _submit(app, "CR004", network=False)                 # same-day dialysis, non-network, Smart member aged 66
    with TestClient(app) as c:
        r = c.get("/api/eval/claims/CR004").json()
    assert r["status"] == "ready"
    res = r["result"]
    assert HOOK_RESULT_KEYS <= set(res)
    assert res["claim_type"] == "daycare" and res["decision"] == "partial" and res["payable_amount"] == 15000
    assert res["fraud_flags"] == []                      # a 2027 admission is not an impossible date


def test_workbench_network_from_list_unknown_and_officer(app):
    _submit(app, "CR002", network=None)                  # upload: hospital found in the network list as non-network
    _submit(app, "CR003", network=None)                  # upload: hospital in neither list -> unknown
    with TestClient(app) as c:
        listed = c.get("/api/claims/CR002").json()
        assert listed["result"]["network_source"] == "network list" and listed["result"]["network"] is False
        assert listed["decision"] == "partial" and listed["payable"] == 28900

        unknown = c.get("/api/claims/CR003").json()
        assert unknown["network"] is None and unknown["decision"] == "query"
        assert any("network status unknown" in x for x in unknown["result"]["reasons"])

        bad = c.post("/api/claims/CR003/network", json={"officer": "asha", "network": False, "reason": ""})
        assert bad.status_code == 422
        ok = c.post("/api/claims/CR003/network", json={"officer": "asha", "network": False, "reason": "not on provider list"}).json()
        # before: Senior 20% age co-pay only (48,000 -> 38,400), held as query; after: 20% + 15% capped at 30% -> 33,600
        assert ok["before"] == {"decision": "query", "payable": 38400} and ok["after"] == {"decision": "partial", "payable": 33600}
        d = c.get("/api/claims/CR003").json()
        assert d["network"] == 0 and d["network_source"] == "officer" and d["result"]["network_source"] == "officer"
        assert any(a["action"] == "network_status_set" and a["detail"]["reason"] for a in d["audit"])
        assert c.get("/api/audit/verify").json()["ok"] is True
