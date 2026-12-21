"""SOAP adapter behaviour against a scripted fake core (no network)."""
import re

import pytest
import requests

from copilot.core_soap import CoreClient, CoreError, make_request_id

NS = "http://starrhealth.example/core/v1"


def ok(op, inner):
    return (f'<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:core="{NS}">'
            f"<soapenv:Body><core:{op}Response>{inner}</core:{op}Response></soapenv:Body></soapenv:Envelope>")


def fault(code):
    return (f'<?xml version="1.0"?><soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" xmlns:core="{NS}">'
            f"<soapenv:Body><soapenv:Fault><faultcode>soapenv:Client</faultcode><faultstring>x</faultstring><detail><core:ErrorCode>{code}</core:ErrorCode></detail></soapenv:Fault></soapenv:Body></soapenv:Envelope>")


class Resp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text


class FakeCore:
    """Behaves like the sandbox: sessions valid for N calls, SubmitClaimDecision de-duplicates on RequestId."""

    def __init__(self, session_calls=25, script=None):
        self.session_calls, self.script = session_calls, list(script or [])
        self.tokens: dict[str, int] = {}
        self.n = 0
        self.log: list[str] = []
        self.submissions: dict[str, str] = {}
        self.created = 0

    def post(self, url, data, **kw):
        body = data.decode()
        op = re.search(r"<c:(\w+)>", body).group(1)
        self.log.append(op)
        if self.script:
            nxt = self.script.pop(0)
            if nxt == "timeout":
                raise requests.Timeout("slow")
            if nxt:
                return Resp(500, fault(nxt))
        if op == "Login":
            self.n += 1
            tok = f"tok{self.n}"
            self.tokens[tok] = 0
            return Resp(200, ok("Login", f"<core:SessionToken>{tok}</core:SessionToken><core:ExpiresInSeconds>300</core:ExpiresInSeconds>"))
        tok = re.search(r"<c:SessionToken>(.*?)</c:SessionToken>", body).group(1)
        if tok not in self.tokens or self.tokens[tok] >= self.session_calls:
            return Resp(500, fault("SESSION_EXPIRED"))
        self.tokens[tok] += 1
        if op == "SubmitClaimDecision":
            rid = re.search(r"<c:RequestId>(.*?)</c:RequestId>", body).group(1)
            if rid not in self.submissions:
                self.created += 1
                self.submissions[rid] = f"REF{self.created:04d}"
            return Resp(200, ok(op, f"<core:ReferenceNumber>{self.submissions[rid]}</core:ReferenceNumber><core:Status>DECIDED</core:Status>"))
        if op == "GetPolicy":
            return Resp(200, ok(op, "<core:Policy><core:PolicyNumber>P1</core:PolicyNumber><core:Plan>SMART</core:Plan><core:MemberName>A B</core:MemberName>"
                                    "<core:Age>40</core:Age><core:Gender>F</core:Gender><core:DateOfBirth>1986-01-02</core:DateOfBirth>"
                                    "<core:SumInsured>500000</core:SumInsured><core:FirstPolicyStartDate>2024-01-20</core:FirstPolicyStartDate></core:Policy>"))
        return Resp(200, ok(op, "<core:Status>DECIDED</core:Status><core:ReferenceNumber>R</core:ReferenceNumber><core:PayableAmount>100</core:PayableAmount>"))


def client(fake, **kw):
    return CoreClient("http://x/core", "u", "p", session=fake, sleep=lambda s: None, **kw)


def test_get_policy_parses_record():
    c = client(FakeCore())
    p = c.get_policy("P1")
    assert (p.plan, p.member_name, p.sum_insured, p.age) == ("SMART", "A B", 500000.0, 40)
    assert p.first_policy_start.isoformat() == "2024-01-20"


def test_session_expiry_relogs_in_transparently():
    f = FakeCore(session_calls=1)          # every session dies after one call
    c = client(f)
    for _ in range(3):
        c.get_policy("P1")
    assert f.log.count("Login") >= 2 and f.log.count("GetPolicy") >= 3


def test_proactive_refresh_before_25_calls():
    f = FakeCore(session_calls=25)
    c = client(f)
    for _ in range(40):
        c.get_policy("P1")
    assert c.metrics["session_expired"] == 0      # refreshed *before* the core rejected us
    assert c.metrics["logins"] >= 2


def test_system_busy_retried_then_succeeds():
    f = FakeCore(script=[None, "SYSTEM_BUSY", "SYSTEM_BUSY", None])   # login ok, 2 busy, then ok
    c = client(f)
    assert c.get_policy("P1").plan == "SMART"
    assert c.metrics["retries"] == 2


def test_busy_gives_up_after_max_attempts():
    f = FakeCore(script=[None] + ["SYSTEM_BUSY"] * 10)
    c = client(f, max_attempts=3)
    with pytest.raises(CoreError) as e:
        c.get_policy("P1")
    assert e.value.code == "SYSTEM_BUSY"


def test_policy_not_found_is_not_retried():
    f = FakeCore(script=[None, "POLICY_NOT_FOUND"])
    c = client(f)
    with pytest.raises(CoreError) as e:
        c.get_policy("NOPE")
    assert e.value.code == "POLICY_NOT_FOUND" and c.metrics["retries"] == 0


def test_idempotent_submit_after_timeout():
    """Ambiguous timeout: the first attempt *did* reach the core.  Retrying with the same RequestId must not create a 2nd submission."""
    f = FakeCore()
    c = client(f)
    rid = make_request_id("CLM1", "approve", 1000)
    c.login()
    r1 = c.submit_decision("CLM1", "approve", 1000, "ok", rid)
    f.script = ["timeout"]                                  # pretend the response to the next call was lost
    r2 = c.submit_decision("CLM1", "approve", 1000, "ok", rid)
    assert r1.reference_number == r2.reference_number and f.created == 1


def test_request_id_is_deterministic_and_version_sensitive():
    a = make_request_id("C", "approve", 100, 1)
    assert a == make_request_id("C", "approve", 100, 1)
    assert a != make_request_id("C", "approve", 100, 2) and a != make_request_id("C", "partial", 100, 1)
