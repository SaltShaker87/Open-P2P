"""SQLite storage: cases, briefs, users, sessions, access record, rule rejections, call logs.

Identified data lives only here, on the Spark (spec 13). The de-identified call log is permanent;
everything else is deleted by the retention rules.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL,
    pw_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    admin INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    source TEXT NOT NULL,
    patient_name TEXT NOT NULL,
    mrn TEXT NOT NULL,
    encounter_id TEXT,
    payer TEXT,
    payer_type TEXT,
    nurse_message TEXT,
    request_type TEXT,
    request_type_confirmed INTEGER DEFAULT 0,
    status TEXT NOT NULL,
    error TEXT,
    bundle_json TEXT NOT NULL,
    raw_facts_json TEXT,
    brief_json TEXT,
    hospital_day INTEGER,
    decision TEXT,
    decision_at TEXT,
    decided_by TEXT,
    pa_comment TEXT,
    monitoring INTEGER DEFAULT 0,
    follow_up_date TEXT,
    review_snapshot_json TEXT,
    last_reviewed_at TEXT,
    final_determination TEXT,
    final_determination_at TEXT
);
CREATE INDEX IF NOT EXISTS cases_created ON cases (created_at, id);
CREATE INDEX IF NOT EXISTS cases_monitoring ON cases (created_at, id) WHERE monitoring = 1;
CREATE TABLE IF NOT EXISTS access_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    username TEXT NOT NULL,
    case_id TEXT,
    action TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rejections (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    case_id TEXT,
    extractor TEXT,
    rule INTEGER,
    code TEXT,
    stage TEXT,
    action TEXT,
    message TEXT,
    item TEXT
);
CREATE TABLE IF NOT EXISTS call_logs (
    id INTEGER PRIMARY KEY,
    case_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    username TEXT NOT NULL,
    data_json TEXT NOT NULL,
    excel_row TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deid_log (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    payer TEXT,
    payer_type TEXT,
    request_type TEXT,
    diagnosis_category TEXT,
    length_of_stay_days INTEGER,
    day_challenged INTEGER,
    arguments_json TEXT,
    presented_items_json TEXT,
    accepted_items_json TEXT,
    accepted_facts_json TEXT,
    outcome TEXT
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT
);
"""


# What one queue row needs. The chart and brief blobs are left out.
QUEUE_COLUMNS = (
    "id, created_at, source, patient_name, mrn, payer, payer_type, request_type, request_type_confirmed, "
    "status, error, hospital_day, decision, monitoring, follow_up_date, final_determination"
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, _ = stored.split("$")
    except ValueError:
        return False
    return secrets.compare_digest(hash_password(password, bytes.fromhex(salt_hex)), stored)


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._deid_cache: dict[Callable[..., Any], tuple[int | None, Any, int]] = {}
        self._deid_build_lock = threading.Lock()  # one rebuild at a time, without holding self.lock
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()
        self._migrate()

    def _migrate(self) -> None:
        cols = {row["name"] for row in self.db.execute("PRAGMA table_info(users)")}
        if "admin" not in cols:
            self.db.execute("ALTER TABLE users ADD COLUMN admin INTEGER NOT NULL DEFAULT 0")
            self.db.commit()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            try:
                yield self.db
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------ users and sessions

    def create_user(
        self, username: str, password: str, display_name: str | None = None, *, admin: bool = False
    ) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO users (username, display_name, pw_hash, created_at, admin) VALUES (?,?,?,?,?)",
                (username, display_name or username, hash_password(password), _now(), 1 if admin else 0),
            )

    def set_admin(self, username: str, admin: bool) -> None:
        with self.tx() as db:
            db.execute("UPDATE users SET admin=? WHERE username=?", (1 if admin else 0, username))

    def ensure_dev_user(self) -> str:
        """Make the practice account an admin.

        Creates dev/dev when the database has no accounts yet. If dev already
        exists, marks that account as an admin. Returns "created", "marked",
        or "absent" when other accounts exist and there is no dev account.
        """
        if self.user_count() == 0:
            self.create_user("dev", "dev", "Dev Advisor", admin=True)
            return "created"
        if self.has_user("dev"):
            self.set_admin("dev", True)
            return "marked"
        return "absent"

    def user_count(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def has_user(self, username: str) -> bool:
        with self.lock:
            row = self.db.execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone()
        return row is not None

    def login(self, username: str, password: str, hours: int = 12) -> str | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not row or not verify_password(password, row["pw_hash"]):
            return None
        token = secrets.token_urlsafe(32)
        with self.tx() as db:
            db.execute(
                "INSERT INTO sessions VALUES (?,?,?,?)",
                (token, row["id"], _now(), (datetime.now() + timedelta(hours=hours)).isoformat()),
            )
        return token

    def session_user(self, token: str | None) -> dict[str, Any] | None:
        if not token:
            return None
        with self.lock:
            row = self.db.execute(
                "SELECT u.username, u.display_name, u.admin, s.expires_at FROM sessions s "
                "JOIN users u ON u.id=s.user_id WHERE s.token=?",
                (token,),
            ).fetchone()
        if not row or datetime.fromisoformat(row["expires_at"]) < datetime.now():
            return None
        return {"username": row["username"], "display_name": row["display_name"], "admin": bool(row["admin"])}

    def logout(self, token: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM sessions WHERE token=?", (token,))

    # ------------------------------------------------------------ access record

    def log_access(self, username: str, case_id: str | None, action: str) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO access_log (ts, username, case_id, action) VALUES (?,?,?,?)",
                (_now(), username, case_id, action),
            )

    def access_log(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM access_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ cases

    def create_case(
        self,
        *,
        created_by: str,
        source: str,
        patient_name: str,
        mrn: str,
        encounter_id: str | None,
        payer: str,
        nurse_message: str,
        request_type: str,
        bundle_json: str,
    ) -> str:
        cid = uuid.uuid4().hex[:12]
        with self.tx() as db:
            db.execute(
                "INSERT INTO cases (id, created_at, created_by, source, patient_name, mrn, encounter_id, payer, "
                "nurse_message, request_type, status, bundle_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cid,
                    _now(),
                    created_by,
                    source,
                    patient_name,
                    mrn,
                    encounter_id,
                    payer,
                    nurse_message,
                    request_type,
                    "queued",
                    bundle_json,
                ),
            )
        return cid

    def update_case(self, case_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as db:
            db.execute(f"UPDATE cases SET {cols} WHERE id=?", (*fields.values(), case_id))

    def get_case(self, case_id: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute("SELECT * FROM cases WHERE id=?", (case_id,)).fetchone()
        return dict(row) if row else None

    def case_status(self, case_id: str) -> dict[str, Any] | None:
        """Polled about once a second while a brief builds, so it skips the blobs."""
        with self.lock:
            row = self.db.execute("SELECT status, error FROM cases WHERE id=?", (case_id,)).fetchone()
        return dict(row) if row else None

    def list_cases(self, limit: int = 100, before: tuple[str, str] | None = None) -> list[dict[str, Any]]:
        """One page of the queue, newest first. `before` is (created_at, id) of the last row already shown."""
        where = "WHERE (created_at, id) < (?, ?) " if before else ""
        with self.lock:
            rows = self.db.execute(
                f"SELECT {QUEUE_COLUMNS} FROM cases {where}ORDER BY created_at DESC, id DESC LIMIT ?",
                (*(before or ()), limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def count_cases(self) -> int:
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM cases").fetchone()[0]

    def follow_up_cases(self, today: str) -> list[dict[str, Any]]:
        """Every Monitoring case that is due, however old: the queue's page limit does not apply."""
        with self.lock:
            rows = self.db.execute(
                f"SELECT {QUEUE_COLUMNS} FROM cases WHERE monitoring = 1 AND COALESCE(follow_up_date, '') <= ? "
                "ORDER BY created_at DESC, id DESC",
                (today,),
            ).fetchall()
        return [dict(r) for r in rows]

    def delete_case(self, case_id: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM cases WHERE id=?", (case_id,))
            db.execute("DELETE FROM call_logs WHERE case_id=?", (case_id,))
            db.execute("DELETE FROM rejections WHERE case_id=?", (case_id,))

    def purge(self, days_after_final: int, max_age_days: int, now: datetime | None = None) -> list[str]:
        """Retention (spec 13): 30 days after final determination, 120 days maximum."""
        now = now or datetime.now()
        with self.lock:
            rows = self.db.execute("SELECT id, created_at, final_determination_at FROM cases").fetchall()
        doomed = []
        for r in rows:
            created = datetime.fromisoformat(r["created_at"])
            final = datetime.fromisoformat(r["final_determination_at"]) if r["final_determination_at"] else None
            if created < now - timedelta(days=max_age_days) or (
                final and final < now - timedelta(days=days_after_final)
            ):
                doomed.append(r["id"])
        for cid in doomed:
            self.delete_case(cid)
        return doomed

    # ------------------------------------------------------------ rejections (evaluation set)

    def log_rejections(self, case_id: str | None, extractor: str, violations: list[dict[str, Any]]) -> None:
        with self.tx() as db:
            db.executemany(
                "INSERT INTO rejections (ts, case_id, extractor, rule, code, stage, action, message, item) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                [
                    (
                        _now(),
                        case_id,
                        extractor,
                        v["rule"],
                        v["code"],
                        v.get("stage"),
                        v.get("action"),
                        v["message"],
                        v["item"],
                    )
                    for v in violations
                ],
            )

    def rejections(self, case_id: str | None = None) -> list[dict[str, Any]]:
        with self.lock:
            if case_id:
                rows = self.db.execute("SELECT * FROM rejections WHERE case_id=? ORDER BY id", (case_id,)).fetchall()
            else:
                rows = self.db.execute("SELECT * FROM rejections ORDER BY id DESC LIMIT 2000").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ call logs

    def save_call_log(self, case_id: str, username: str, data: dict[str, Any], excel_row: str) -> int:
        with self.tx() as db:
            cur = db.execute(
                "INSERT INTO call_logs (case_id, created_at, username, data_json, excel_row) VALUES (?,?,?,?,?)",
                (case_id, _now(), username, json.dumps(data), excel_row),
            )
            return int(cur.lastrowid or 0)

    def call_logs(self, case_id: str) -> list[dict[str, Any]]:
        with self.lock:
            rows = self.db.execute("SELECT * FROM call_logs WHERE case_id=? ORDER BY id", (case_id,)).fetchall()
        return [dict(r) for r in rows]

    def save_deid(self, rec: dict[str, Any]) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO deid_log (created_at, payer, payer_type, request_type, diagnosis_category, "
                "length_of_stay_days, day_challenged, arguments_json, presented_items_json, accepted_items_json, "
                "accepted_facts_json, outcome) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    _now(),
                    rec["payer"],
                    rec["payer_type"],
                    rec["request_type"],
                    rec["diagnosis_category"],
                    rec["length_of_stay_days"],
                    rec["day_challenged"],
                    json.dumps(rec["arguments"]),
                    json.dumps(rec["presented_items"]),
                    json.dumps(rec["accepted_items"]),
                    json.dumps(rec["accepted_facts"]),
                    rec["outcome"],
                ),
            )

    def deid_log(self) -> list[dict[str, Any]]:
        with self.lock:
            rows = self._deid_rows()
        return self._parse_deid(rows)

    def deid_derived(self, build: Callable[[list[dict[str, Any]]], T]) -> tuple[T, int]:
        """(build(deid_log()), row count), recomputed only after a row is added.

        The log is permanent and grows forever, so it is not re-read on every request. Rows are only
        ever appended, so the newest id (read from the database, so another process's writes count)
        tells whether the cached result is current. The result is shared between requests: do not
        mutate it.
        """
        with self._deid_build_lock:
            with self.lock:
                newest = self.db.execute("SELECT max(id) FROM deid_log").fetchone()[0]
                cached = self._deid_cache.get(build)
                if cached and cached[0] == newest:
                    return cached[1], cached[2]
                rows = self._deid_rows()
            value = build(self._parse_deid(rows))  # outside self.lock: other requests keep running
            self._deid_cache[build] = (newest, value, len(rows))
            return value, len(rows)

    def _deid_rows(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM deid_log ORDER BY id DESC").fetchall()

    @staticmethod
    def _parse_deid(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        out = []
        for r in rows:
            d = dict(r)
            for k in ("arguments_json", "presented_items_json", "accepted_items_json", "accepted_facts_json"):
                d[k.removesuffix("_json")] = json.loads(d.pop(k) or "[]")
            out.append(d)
        return out

    # ------------------------------------------------------------ persisted settings

    def get_setting(self, key: str) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute("SELECT value_json FROM app_settings WHERE key=?", (key,)).fetchone()
        if not row:
            return None
        data = json.loads(row["value_json"])
        return data if isinstance(data, dict) else None

    def set_setting(self, key: str, value: dict[str, Any], username: str | None = None) -> None:
        with self.tx() as db:
            db.execute(
                "INSERT INTO app_settings (key, value_json, updated_at, updated_by) VALUES (?,?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, "
                "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                (key, json.dumps(value), _now(), username),
            )

    def delete_setting(self, key: str) -> None:
        with self.tx() as db:
            db.execute("DELETE FROM app_settings WHERE key=?", (key,))
