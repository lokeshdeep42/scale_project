"""SOAP adapter for the Starr core system.

Behaviour the sandbox imposes (and this client handles):

* every call takes 2-6 s                       -> generous timeout, calls made from worker threads, policy cache
* sessions die after 5 min or 25 calls         -> proactive re-login *and* reactive re-login on SESSION_EXPIRED
* SYSTEM_BUSY / 5xx / timeouts                 -> bounded retries, exponential back-off with jitter
* SubmitClaimDecision creates a new submission unless RequestId is repeated
                                               -> a deterministic RequestId is generated and *persisted before* the
                                                  first network call (outbox pattern), so an ambiguous timeout is
                                                  retried with the same id and the core de-duplicates it.

Faults arrive as HTTP 500 + SOAP Fault; the machine code is in ``detail/ErrorCode``.
"""
from __future__ import annotations

import logging
import random
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Callable
from xml.sax.saxutils import escape

import requests
from lxml import etree

log = logging.getLogger("copilot.core")

NS = "http://starrhealth.example/core/v1"
DECISION_MAP = {"approve": "APPROVE", "partial": "PARTIAL", "reject": "REJECT", "query": "QUERY"}

# the sandbox contract: 5 minutes or 25 calls.  Refresh a little early so a slow call never straddles expiry.
SESSION_TTL_S = 300
SESSION_MAX_CALLS = 25
SESSION_SAFETY_S = 30
SESSION_SAFETY_CALLS = 2


class CoreError(Exception):
    def __init__(self, code: str, message: str = "", retryable: bool = False):
        super().__init__(f"{code}: {message}")
        self.code, self.message, self.retryable = code, message, retryable


class SessionExpired(CoreError):
    def __init__(self, message: str = ""):
        super().__init__("SESSION_EXPIRED", message, retryable=True)


@dataclass
class PolicyRecord:
    policy_number: str
    plan: str
    member_name: str
    age: int | None
    gender: str
    dob: date | None
    sum_insured: float
    first_policy_start: date | None

    def to_dict(self) -> dict:
        return {"policy_number": self.policy_number, "plan": self.plan, "member_name": self.member_name, "age": self.age,
                "gender": self.gender, "dob": self.dob.isoformat() if self.dob else None, "sum_insured": self.sum_insured,
                "first_policy_start": self.first_policy_start.isoformat() if self.first_policy_start else None}


@dataclass
class SubmitResult:
    reference_number: str
    status: str
    request_id: str
    attempts: int


def _d(s: str | None) -> date | None:
    try:
        return date.fromisoformat(s.strip()) if s else None
    except ValueError:
        return None


def make_request_id(claim_id: str, decision: str, amount: int, version: int = 1) -> str:
    """Deterministic: same claim + same decision + same amount + same decision-version => same id."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"starr-claims-copilot/{claim_id}/{decision}/{amount}/v{version}"))


class CoreClient:
    def __init__(self, url: str, username: str, password: str, *, http_auth: tuple[str, str] | None = None,
                 timeout: float = 30.0, max_attempts: int = 5, base_backoff: float = 0.8,
                 sleep: Callable[[float], None] = time.sleep, session: requests.Session | None = None):
        self.url, self.username, self.password = url, username, password
        self.http_auth = http_auth
        self.timeout, self.max_attempts, self.base_backoff = timeout, max_attempts, base_backoff
        self._sleep = sleep
        self._http = session or requests.Session()
        self._lock = threading.RLock()          # one live session shared by all workers; serialise (sandbox is slow anyway)
        self._token: str | None = None
        self._token_at = 0.0
        self._calls = 0
        self.metrics = {"calls": 0, "logins": 0, "retries": 0, "session_expired": 0, "busy": 0}

    # ------------------------------------------------------------------ transport
    def _envelope(self, op: str, params: dict[str, str]) -> bytes:
        inner = "".join(f"<c:{k}>{escape(str(v))}</c:{k}>" for k, v in params.items())
        return (f'<?xml version="1.0" encoding="UTF-8"?><soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/" '
                f'xmlns:c="{NS}"><soap:Body><c:{op}>{inner}</c:{op}></soap:Body></soap:Envelope>').encode("utf-8")

    @staticmethod
    def _parse(text: str) -> tuple[etree._Element, etree._Element | None]:
        root = etree.fromstring(text.encode("utf-8"), parser=etree.XMLParser(resolve_entities=False, no_network=True))
        body = root.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
        fault = body.find("{http://schemas.xmlsoap.org/soap/envelope/}Fault") if body is not None else None
        return body, fault

    @staticmethod
    def _local(el: etree._Element) -> str:
        return etree.QName(el).localname

    def _raw_call(self, op: str, params: dict[str, str]) -> etree._Element:
        self.metrics["calls"] += 1
        try:
            r = self._http.post(self.url, data=self._envelope(op, params), timeout=self.timeout, auth=self.http_auth,
                                headers={"Content-Type": "text/xml; charset=utf-8", "SOAPAction": f'"{NS}/{op}"'})
        except (requests.Timeout, requests.ConnectionError) as e:
            raise CoreError("TRANSPORT", str(e), retryable=True) from e
        try:
            body, fault = self._parse(r.text)
        except etree.XMLSyntaxError:
            if r.status_code >= 500:
                raise CoreError("HTTP_%d" % r.status_code, r.text[:120], retryable=True)
            raise CoreError("BAD_RESPONSE", r.text[:120])
        if fault is not None:
            code = ""
            for el in fault.iter():
                if self._local(el) == "ErrorCode":
                    code = (el.text or "").strip()
            msg = (fault.findtext("faultstring") or "").strip()
            if code == "SESSION_EXPIRED":
                raise SessionExpired(msg)
            if code == "SYSTEM_BUSY":
                self.metrics["busy"] += 1
                raise CoreError(code, msg, retryable=True)
            raise CoreError(code or "FAULT", msg, retryable=r.status_code >= 502)
        if r.status_code >= 500:
            raise CoreError("HTTP_%d" % r.status_code, "", retryable=True)
        return body[0]

    # ------------------------------------------------------------------ session handling
    def _session_stale(self) -> bool:
        if not self._token:
            return True
        age = time.monotonic() - self._token_at
        return age > SESSION_TTL_S - SESSION_SAFETY_S or self._calls >= SESSION_MAX_CALLS - SESSION_SAFETY_CALLS

    def login(self) -> str:
        with self._lock:
            self.metrics["logins"] += 1
            resp = self._raw_call("Login", {"Username": self.username, "Password": self.password})
            tok = next((e.text for e in resp.iter() if self._local(e) == "SessionToken"), None)
            if not tok:
                raise CoreError("LOGIN_FAILED", "no SessionToken in response")
            self._token, self._token_at, self._calls = tok.strip(), time.monotonic(), 0
            return self._token

    def call(self, op: str, params: dict[str, str]) -> etree._Element:
        """Authenticated call with session refresh + bounded retry."""
        attempt = 0
        relogged = False
        while True:
            attempt += 1
            with self._lock:
                try:
                    if self._session_stale():
                        self.login()
                    self._calls += 1
                    tok = self._token
                    return self._raw_call(op, {"SessionToken": tok, **params})
                except SessionExpired:
                    self.metrics["session_expired"] += 1
                    self._token = None
                    if relogged:               # expired twice in a row: do not loop forever
                        raise
                    relogged = True
                    attempt -= 1               # a re-login is not a "failed attempt"
                    continue
                except CoreError as e:
                    if not e.retryable or attempt >= self.max_attempts:
                        raise
                    err = e
            # sleep outside the lock so other workers may proceed
            self.metrics["retries"] += 1
            delay = self.base_backoff * (2 ** (attempt - 1)) * (0.5 + random.random())
            log.warning("core %s failed (%s), retry %d in %.1fs", op, err.code, attempt, delay)
            self._sleep(delay)

    # ------------------------------------------------------------------ operations
    def get_policy(self, policy_number: str) -> PolicyRecord:
        resp = self.call("GetPolicy", {"PolicyNumber": policy_number})
        v = {self._local(e): (e.text or "").strip() for e in resp.iter() if len(e) == 0}
        try:
            return PolicyRecord(
                policy_number=v["PolicyNumber"], plan=v["Plan"], member_name=v["MemberName"],
                age=int(v["Age"]) if v.get("Age") else None, gender=v.get("Gender", ""), dob=_d(v.get("DateOfBirth")),
                sum_insured=float(v["SumInsured"]), first_policy_start=_d(v.get("FirstPolicyStartDate")))
        except KeyError as e:
            raise CoreError("BAD_RESPONSE", f"GetPolicy missing {e}") from e

    def submit_decision(self, claim_id: str, decision: str, payable: int, remarks: str, request_id: str) -> SubmitResult:
        resp = self.call("SubmitClaimDecision", {
            "ClaimId": claim_id, "Decision": DECISION_MAP[decision], "PayableAmount": str(int(payable)),
            "Remarks": remarks[:500], "RequestId": request_id})
        v = {self._local(e): (e.text or "").strip() for e in resp.iter() if len(e) == 0}
        return SubmitResult(v.get("ReferenceNumber", ""), v.get("Status", ""), request_id, 1)

    def get_claim_status(self, claim_id: str) -> dict:
        resp = self.call("GetClaimStatus", {"ClaimId": claim_id})
        v = {self._local(e): (e.text or "").strip() for e in resp.iter() if len(e) == 0}
        return {"status": v.get("Status", ""), "reference_number": v.get("ReferenceNumber", ""),
                "payable_amount": float(v["PayableAmount"]) if v.get("PayableAmount") else None}
