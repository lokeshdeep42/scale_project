"""Offline stand-in for the core system, backed by a JSON snapshot of GetPolicy responses.

Used by the evals (reproducible, no network) and by tests.  Exposes the same surface the pipeline uses.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from .core_soap import CoreError, PolicyRecord


def _d(s):
    return date.fromisoformat(s) if s else None


class FixtureCore:
    def __init__(self, path: str | Path):
        self.data = json.loads(Path(path).read_text(encoding="utf-8"))
        self.submitted: dict[str, dict] = {}

    def get_policy(self, number: str) -> PolicyRecord:
        r = self.data.get(number)
        if not r:
            raise CoreError("POLICY_NOT_FOUND", number)
        return PolicyRecord(r["policy_number"], r["plan"], r["member_name"], r.get("age"), r.get("gender", ""), _d(r.get("dob")),
                            r["sum_insured"], _d(r.get("first_policy_start")))
