"""SQLite persistence: claims, files, step timings, fingerprints (cross-claim duplicate memory), audit, overrides,
core pushes and the policy cache.  WAL mode, one connection per thread.

The audit table is append-only by construction (no update/delete helpers exist) and each row is hash-chained to the
previous one, so tampering with history is detectable (``verify_audit_chain``).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS claims(
  claim_id TEXT PRIMARY KEY, policy_number TEXT, status TEXT NOT NULL, created_at REAL, updated_at REAL,
  submitted_at REAL, decided_at REAL, attempts INTEGER DEFAULT 0, error TEXT, source TEXT DEFAULT 'upload',
  decision TEXT, payable INTEGER, result_json TEXT, extraction_json TEXT, adjudication_json TEXT, fraud_json TEXT,
  core_json TEXT, review_status TEXT DEFAULT 'pending', reviewer TEXT, final_decision TEXT, final_payable INTEGER,
  claim_type TEXT, cost_inr REAL DEFAULT 0, version INTEGER DEFAULT 1,
  stage TEXT, progress REAL DEFAULT 0, files_total INTEGER DEFAULT 0, files_done INTEGER DEFAULT 0, network INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY AUTOINCREMENT, claim_id TEXT, name TEXT, sha256 TEXT, path TEXT, bytes INTEGER, source_url TEXT,
  UNIQUE(claim_id, name));
CREATE TABLE IF NOT EXISTS steps(
  id INTEGER PRIMARY KEY AUTOINCREMENT, claim_id TEXT, run INTEGER, step TEXT, status TEXT, started REAL, ms REAL,
  cost_inr REAL DEFAULT 0, detail TEXT);
CREATE TABLE IF NOT EXISTS fingerprints(
  id INTEGER PRIMARY KEY AUTOINCREMENT, claim_id TEXT, kind TEXT, key TEXT, meta TEXT, created_at REAL);
CREATE INDEX IF NOT EXISTS fp_key ON fingerprints(kind, key);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, claim_id TEXT, actor TEXT, actor_type TEXT, action TEXT, detail TEXT,
  prev_hash TEXT, hash TEXT);
CREATE INDEX IF NOT EXISTS audit_claim ON audit(claim_id);
CREATE TABLE IF NOT EXISTS overrides(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, claim_id TEXT, officer TEXT, reason TEXT,
  from_decision TEXT, from_payable INTEGER, to_decision TEXT, to_payable INTEGER);
CREATE TABLE IF NOT EXISTS core_pushes(
  request_id TEXT PRIMARY KEY, claim_id TEXT, decision TEXT, payable INTEGER, remarks TEXT, status TEXT, reference TEXT,
  attempts INTEGER DEFAULT 0, last_error TEXT, created_at REAL, updated_at REAL, reconciled TEXT, core_status TEXT, core_payable REAL);
CREATE TABLE IF NOT EXISTS policy_cache(policy_number TEXT PRIMARY KEY, json TEXT, fetched_at REAL);
CREATE TABLE IF NOT EXISTS corrections(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, claim_id TEXT, officer TEXT, field TEXT, old TEXT, new TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS chat(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, claim_id TEXT, role TEXT, content TEXT, cites TEXT);
CREATE TABLE IF NOT EXISTS api_spend(day TEXT PRIMARY KEY, calls INTEGER NOT NULL, inr REAL NOT NULL);
"""


# Additive migrations for databases created by an earlier release: new nullable columns only, never a rewrite,
# so claims already queued or decided keep their rows untouched (see docs/CHANGE_REQUEST.md, rollout).
MIGRATIONS = [
    ("claims", "network_source", "TEXT"),   # where the hospital-network status came from: submitted | network list | officer
    ("claims", "rules_version", "TEXT"),    # rule set the decision was made under (2026.0, 2027.1, ...)
]


class Store:
    def __init__(self, path: Path):
        self.path = str(path)
        self._local = threading.local()
        with self.conn() as c:
            c.executescript(SCHEMA)
            for table, col, typ in MIGRATIONS:
                have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
                if col not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA busy_timeout=30000")
            self._local.c = c
        return c

    # ------------------------------------------------------------------ claims
    def upsert_claim(self, claim_id: str, **cols: Any) -> None:
        now = time.time()
        c = self.conn()
        row = c.execute("SELECT claim_id FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
        cols["updated_at"] = now
        if row is None:
            cols.setdefault("created_at", now)
            cols.setdefault("status", "queued")
            keys = ["claim_id"] + list(cols)
            c.execute(f"INSERT INTO claims({','.join(keys)}) VALUES({','.join('?' * len(keys))})", [claim_id] + list(cols.values()))
        else:
            sets = ",".join(f"{k}=?" for k in cols)
            c.execute(f"UPDATE claims SET {sets} WHERE claim_id=?", list(cols.values()) + [claim_id])

    def get_claim(self, claim_id: str) -> dict | None:
        r = self.conn().execute("SELECT * FROM claims WHERE claim_id=?", (claim_id,)).fetchone()
        return self._claim_dict(r) if r else None

    @staticmethod
    def _claim_dict(r: sqlite3.Row) -> dict:
        d = dict(r)
        for k in ("result_json", "extraction_json", "adjudication_json", "fraud_json", "core_json"):
            d[k[:-5]] = json.loads(d.pop(k)) if d.get(k) else None
        return d

    def list_claims(self, status: str | None = None, limit: int = 500) -> list[dict]:
        q = "SELECT claim_id, policy_number, status, stage, progress, created_at, updated_at, decided_at, decision, payable, review_status, reviewer, final_decision, final_payable, claim_type, cost_inr, error, source, fraud_json FROM claims"
        args: list = []
        if status:
            q += " WHERE status=?"
            args.append(status)
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        out = []
        for r in self.conn().execute(q, args):
            d = dict(r)
            fj = json.loads(d.pop("fraud_json")) if d.get("fraud_json") else None
            d["fraud_flags"] = [f["flag"] for f in (fj or {}).get("flags", [])]
            out.append(d)
        return out

    def claims_in_status(self, *statuses: str) -> list[str]:
        q = f"SELECT claim_id FROM claims WHERE status IN ({','.join('?' * len(statuses))}) ORDER BY created_at"
        return [r[0] for r in self.conn().execute(q, statuses)]

    # ------------------------------------------------------------------ files
    def add_file(self, claim_id: str, name: str, sha: str, path: str, nbytes: int, source_url: str | None = None) -> None:
        self.conn().execute("INSERT OR REPLACE INTO files(claim_id,name,sha256,path,bytes,source_url) VALUES(?,?,?,?,?,?)",
                            (claim_id, name, sha, path, nbytes, source_url))

    def files(self, claim_id: str) -> list[dict]:
        return [dict(r) for r in self.conn().execute("SELECT * FROM files WHERE claim_id=? ORDER BY id", (claim_id,))]

    def clear_files(self, claim_id: str) -> None:
        self.conn().execute("DELETE FROM files WHERE claim_id=?", (claim_id,))

    # ------------------------------------------------------------------ steps (latency + cost per step)
    def add_step(self, claim_id: str, run: int, step: str, status: str, started: float, ms: float, cost_inr: float = 0.0, detail: str = "") -> None:
        self.conn().execute("INSERT INTO steps(claim_id,run,step,status,started,ms,cost_inr,detail) VALUES(?,?,?,?,?,?,?,?)",
                            (claim_id, run, step, status, started, ms, cost_inr, detail))

    def steps(self, claim_id: str) -> list[dict]:
        return [dict(r) for r in self.conn().execute("SELECT * FROM steps WHERE claim_id=? ORDER BY id", (claim_id,))]

    # ------------------------------------------------------------------ fingerprints (duplicate memory)
    def replace_fingerprints(self, claim_id: str, items: list[tuple[str, str, dict]]) -> None:
        c = self.conn()
        c.execute("DELETE FROM fingerprints WHERE claim_id=?", (claim_id,))
        now = time.time()
        c.executemany("INSERT INTO fingerprints(claim_id,kind,key,meta,created_at) VALUES(?,?,?,?,?)",
                      [(claim_id, k, key, json.dumps(m), now) for k, key, m in items])

    def find_fingerprints(self, kind: str, key: str, exclude_claim: str) -> list[dict]:
        rows = self.conn().execute("SELECT claim_id, meta FROM fingerprints WHERE kind=? AND key=? AND claim_id<>? AND claim_id<>?",
                                   (kind, key, exclude_claim, "SEED:" + exclude_claim)).fetchall()
        return [{"claim_id": r["claim_id"], **json.loads(r["meta"])} for r in rows]

    # ------------------------------------------------------------------ spend on external APIs (see spend.py)
    def reserve_spend(self, day: str, inr: float, daily_cap: float, total_cap: float) -> bool:
        """Atomically book ``inr`` unless that would pass a cap."""
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            today, total, _ = self.spend(day)
            ok = today + inr <= daily_cap and total + inr <= total_cap
            if ok:
                c.execute("INSERT INTO api_spend(day,calls,inr) VALUES(?,1,?) ON CONFLICT(day) DO UPDATE SET calls=calls+1, inr=inr+excluded.inr", (day, inr))
            c.execute("COMMIT")
            return ok
        except Exception:
            c.execute("ROLLBACK")
            raise

    def adjust_spend(self, day: str, delta_inr: float) -> None:
        self.conn().execute("UPDATE api_spend SET inr=MAX(0, inr+?) WHERE day=?", (delta_inr, day))

    def spend(self, day: str) -> tuple[float, float, int]:
        """(INR booked on ``day``, INR booked in total, calls in total)."""
        r = self.conn().execute("SELECT COALESCE(SUM(CASE WHEN day=? THEN inr END),0), COALESCE(SUM(inr),0), COALESCE(SUM(calls),0) FROM api_spend", (day,)).fetchone()
        return r[0], r[1], r[2]

    # ------------------------------------------------------------------ audit (hash chained, append-only)
    def audit(self, claim_id: str | None, actor: str, actor_type: str, action: str, detail: dict | None = None) -> int:
        c = self.conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            prev = c.execute("SELECT hash FROM audit ORDER BY id DESC LIMIT 1").fetchone()
            prev_hash = prev[0] if prev else "GENESIS"
            ts = time.time()
            body = json.dumps(detail or {}, sort_keys=True, default=str)
            h = hashlib.sha256(f"{prev_hash}|{ts}|{claim_id}|{actor}|{actor_type}|{action}|{body}".encode()).hexdigest()
            cur = c.execute("INSERT INTO audit(ts,claim_id,actor,actor_type,action,detail,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?)",
                            (ts, claim_id, actor, actor_type, action, body, prev_hash, h))
            c.execute("COMMIT")
            return cur.lastrowid
        except Exception:
            c.execute("ROLLBACK")
            raise

    def audit_trail(self, claim_id: str | None = None, limit: int = 1000) -> list[dict]:
        q, a = "SELECT * FROM audit", []
        if claim_id:
            q += " WHERE claim_id=?"
            a.append(claim_id)
        q += " ORDER BY id DESC LIMIT ?"
        a.append(limit)
        rows = [dict(r) for r in self.conn().execute(q, a)]
        for r in rows:
            r["detail"] = json.loads(r["detail"]) if r["detail"] else {}
        return list(reversed(rows))

    def verify_audit_chain(self) -> dict:
        prev = "GENESIS"
        n = 0
        for r in self.conn().execute("SELECT * FROM audit ORDER BY id"):
            h = hashlib.sha256(f"{prev}|{r['ts']}|{r['claim_id']}|{r['actor']}|{r['actor_type']}|{r['action']}|{r['detail']}".encode()).hexdigest()
            if r["prev_hash"] != prev or r["hash"] != h:
                return {"ok": False, "broken_at": r["id"], "checked": n}
            prev = r["hash"]
            n += 1
        return {"ok": True, "checked": n}

    # ------------------------------------------------------------------ overrides / corrections
    def add_override(self, claim_id: str, officer: str, reason: str, frm: tuple[str, int], to: tuple[str, int]) -> None:
        self.conn().execute("INSERT INTO overrides(ts,claim_id,officer,reason,from_decision,from_payable,to_decision,to_payable) VALUES(?,?,?,?,?,?,?,?)",
                            (time.time(), claim_id, officer, reason, frm[0], frm[1], to[0], to[1]))

    def overrides(self, claim_id: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM overrides", []
        if claim_id:
            q += " WHERE claim_id=?"
            a.append(claim_id)
        return [dict(r) for r in self.conn().execute(q + " ORDER BY id", a)]

    def add_correction(self, claim_id: str, officer: str, field: str, old: Any, new: Any, reason: str) -> None:
        self.conn().execute("INSERT INTO corrections(ts,claim_id,officer,field,old,new,reason) VALUES(?,?,?,?,?,?,?)",
                            (time.time(), claim_id, officer, field, json.dumps(old, default=str), json.dumps(new, default=str), reason))

    def corrections(self, claim_id: str) -> list[dict]:
        return [dict(r) for r in self.conn().execute("SELECT * FROM corrections WHERE claim_id=? ORDER BY id", (claim_id,))]

    # ------------------------------------------------------------------ core pushes
    def get_push(self, request_id: str) -> dict | None:
        r = self.conn().execute("SELECT * FROM core_pushes WHERE request_id=?", (request_id,)).fetchone()
        return dict(r) if r else None

    def pushes(self, claim_id: str | None = None) -> list[dict]:
        q, a = "SELECT * FROM core_pushes", []
        if claim_id:
            q += " WHERE claim_id=?"
            a.append(claim_id)
        return [dict(r) for r in self.conn().execute(q + " ORDER BY created_at", a)]

    def upsert_push(self, request_id: str, **cols: Any) -> None:
        now = time.time()
        c = self.conn()
        cols["updated_at"] = now
        if c.execute("SELECT 1 FROM core_pushes WHERE request_id=?", (request_id,)).fetchone() is None:
            cols.setdefault("created_at", now)
            keys = ["request_id"] + list(cols)
            c.execute(f"INSERT INTO core_pushes({','.join(keys)}) VALUES({','.join('?' * len(keys))})", [request_id] + list(cols.values()))
        else:
            c.execute(f"UPDATE core_pushes SET {','.join(f'{k}=?' for k in cols)} WHERE request_id=?", list(cols.values()) + [request_id])

    # ------------------------------------------------------------------ policy cache
    def cached_policy(self, number: str, max_age_s: float) -> dict | None:
        r = self.conn().execute("SELECT json, fetched_at FROM policy_cache WHERE policy_number=?", (number,)).fetchone()
        if r and time.time() - r["fetched_at"] <= max_age_s:
            return json.loads(r["json"])
        return None

    def cache_policy(self, number: str, rec: dict) -> None:
        self.conn().execute("INSERT OR REPLACE INTO policy_cache(policy_number,json,fetched_at) VALUES(?,?,?)", (number, json.dumps(rec), time.time()))

    # ------------------------------------------------------------------ chat
    def add_chat(self, claim_id: str, role: str, content: str, cites: list | None = None) -> None:
        self.conn().execute("INSERT INTO chat(ts,claim_id,role,content,cites) VALUES(?,?,?,?,?)",
                            (time.time(), claim_id, role, content, json.dumps(cites or [])))

    def chat(self, claim_id: str) -> list[dict]:
        rows = [dict(r) for r in self.conn().execute("SELECT * FROM chat WHERE claim_id=? ORDER BY id", (claim_id,))]
        for r in rows:
            r["cites"] = json.loads(r["cites"] or "[]")
        return rows
