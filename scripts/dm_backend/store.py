"""SQLite (WAL) persistent queue, idempotency, debounce merging, quotas, and circuit breaker."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from threading import Lock
import uuid

MAX_INBOUND_TEXT_CHARS = 500
MAX_MERGED_PROMPT_CHARS = 1200


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat(timespec="microseconds")


def sanitize_user_text(text: str, limit: int = MAX_INBOUND_TEXT_CHARS) -> str:
    cleaned = " ".join((text or "").replace("\r", "\n").split())
    if len(cleaned) > limit:
        return cleaned[:limit] + "…[已截断]"
    return cleaned


@dataclass
class InboundResult:
    status: str  # ACCEPTED | DUPLICATE | SKIPPED_NON_TEXT | SKIPPED_SELF | RATE_LIMITED | INVALID
    inbound_id: str | None
    job_id: str | None = None
    reason: str = ""


class DMStore:
    def __init__(
        self,
        db_path: Path,
        *,
        bot_uid: str = "bot_mymissraspbi",
        debounce_seconds: float = 15.0,
        per_user_daily_limit: int = 10,
        max_retries: int = 3,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.bot_uid = bot_uid
        self.debounce_seconds = debounce_seconds
        self.per_user_daily_limit = per_user_daily_limit
        self.max_retries = max_retries
        self._lock = Lock()
        self._conn = sqlite3.connect(self.db_path, timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=30000;")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @contextmanager
    def _connect(self):
        if self._conn is None:
            raise RuntimeError("DMStore connection is closed")
        yield self._conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS inbound_messages (
                    inbound_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    source_id TEXT NOT NULL,
                    external_msg_id TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    msg_type TEXT NOT NULL,
                    raw_text TEXT NOT NULL,
                    sanitized_text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    job_id TEXT,
                    received_at TEXT NOT NULL,
                    UNIQUE(platform, source_id, external_msg_id)
                );

                CREATE TABLE IF NOT EXISTS inference_jobs (
                    job_id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    sender_id TEXT NOT NULL,
                    sender_name TEXT NOT NULL,
                    inbound_ids_json TEXT NOT NULL,
                    merged_count INTEGER NOT NULL,
                    merged_text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    ready_after TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    worker_name TEXT NOT NULL DEFAULT '',
                    draft_reply TEXT NOT NULL DEFAULT '',
                    final_reply TEXT NOT NULL DEFAULT '',
                    reviewer TEXT NOT NULL DEFAULT '',
                    review_note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT '',
                    drafted_at TEXT NOT NULL DEFAULT '',
                    reviewed_at TEXT NOT NULL DEFAULT '',
                    sent_at TEXT NOT NULL DEFAULT '',
                    queue_wait_ms REAL,
                    infer_ms REAL
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_status_ready
                    ON inference_jobs(status, ready_after, created_at);

                CREATE TABLE IF NOT EXISTS circuit_breakers (
                    platform TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    opened_at TEXT NOT NULL DEFAULT '',
                    until_at TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    ref_id TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );
                """
            )
            conn.commit()

    def record_event(self, conn: sqlite3.Connection, kind: str, ref_id: str, detail: dict) -> None:
        conn.execute(
            "INSERT INTO audit_events (ts, kind, ref_id, detail_json) VALUES (?, ?, ?, ?)",
            (iso_now(), kind, ref_id, json.dumps(detail, ensure_ascii=False)),
        )

    def ingest_inbound(
        self,
        *,
        platform: str,
        source_id: str,
        external_msg_id: str,
        sender_id: str,
        sender_name: str = "",
        msg_type: str = "text",
        text: str = "",
    ) -> InboundResult:
        if not platform or not source_id or not external_msg_id or not sender_id:
            return InboundResult("INVALID", None, reason="missing required routing fields")

        now = utc_now()
        now_s = now.isoformat(timespec="microseconds")
        inbound_id = f"in_{uuid.uuid4().hex[:14]}"
        sanitized = sanitize_user_text(text)

        with self._lock, self._connect() as conn:
            dup = conn.execute(
                "SELECT inbound_id, job_id FROM inbound_messages WHERE platform=? AND source_id=? AND external_msg_id=?",
                (platform, source_id, external_msg_id),
            ).fetchone()
            if dup:
                return InboundResult("DUPLICATE", dup["inbound_id"], dup["job_id"], reason="duplicate external_msg_id")

            if sender_id == self.bot_uid:
                conn.execute(
                    """
                    INSERT INTO inbound_messages (
                        inbound_id, platform, source_id, external_msg_id, sender_id, sender_name,
                        msg_type, raw_text, sanitized_text, status, job_id, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'SKIPPED_SELF', NULL, ?)
                    """,
                    (inbound_id, platform, source_id, external_msg_id, sender_id, sender_name, msg_type, text, sanitized, now_s),
                )
                conn.commit()
                return InboundResult("SKIPPED_SELF", inbound_id, reason="self message ignored")

            if msg_type != "text" or not sanitized:
                conn.execute(
                    """
                    INSERT INTO inbound_messages (
                        inbound_id, platform, source_id, external_msg_id, sender_id, sender_name,
                        msg_type, raw_text, sanitized_text, status, job_id, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'SKIPPED_NON_TEXT', NULL, ?)
                    """,
                    (inbound_id, platform, source_id, external_msg_id, sender_id, sender_name, msg_type, text, sanitized, now_s),
                )
                conn.commit()
                return InboundResult("SKIPPED_NON_TEXT", inbound_id, reason=f"non-text or empty ({msg_type})")

            # Check per-user daily quota (UTC rolling 24h)
            day_ago = (now - timedelta(hours=24)).isoformat(timespec="microseconds")
            recent_jobs = conn.execute(
                """
                SELECT COUNT(*) FROM inference_jobs
                WHERE platform=? AND sender_id=? AND created_at >= ?
                """,
                (platform, sender_id, day_ago),
            ).fetchone()[0]

            # Debounce: check if sender already has a PENDING job still waiting in debounce window
            pending_job = conn.execute(
                """
                SELECT job_id, inbound_ids_json, merged_count, merged_text
                FROM inference_jobs
                WHERE platform=? AND sender_id=? AND status='PENDING'
                ORDER BY created_at DESC LIMIT 1
                """,
                (platform, sender_id),
            ).fetchone()

            ready_after = (now + timedelta(seconds=self.debounce_seconds)).isoformat(timespec="microseconds")

            if pending_job is not None:
                job_id = pending_job["job_id"]
                in_ids = json.loads(pending_job["inbound_ids_json"])
                in_ids.append(inbound_id)
                merged_text = pending_job["merged_text"] + "\n" + sanitized
                if len(merged_text) > MAX_MERGED_PROMPT_CHARS:
                    merged_text = merged_text[:MAX_MERGED_PROMPT_CHARS] + "…[合并消息已截断]"
                conn.execute(
                    """
                    UPDATE inference_jobs
                    SET inbound_ids_json=?, merged_count=?, merged_text=?, ready_after=?
                    WHERE job_id=?
                    """,
                    (json.dumps(in_ids, ensure_ascii=False), len(in_ids), merged_text, ready_after, job_id),
                )
                conn.execute(
                    """
                    INSERT INTO inbound_messages (
                        inbound_id, platform, source_id, external_msg_id, sender_id, sender_name,
                        msg_type, raw_text, sanitized_text, status, job_id, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'MERGED_INTO_JOB', ?, ?)
                    """,
                    (inbound_id, platform, source_id, external_msg_id, sender_id, sender_name, msg_type, text, sanitized, job_id, now_s),
                )
                self.record_event(conn, "DEBOUNCE_MERGE", job_id, {"inbound_id": inbound_id, "merged_count": len(in_ids)})
                conn.commit()
                return InboundResult("ACCEPTED", inbound_id, job_id, reason="merged into pending debounce job")

            if recent_jobs >= self.per_user_daily_limit:
                conn.execute(
                    """
                    INSERT INTO inbound_messages (
                        inbound_id, platform, source_id, external_msg_id, sender_id, sender_name,
                        msg_type, raw_text, sanitized_text, status, job_id, received_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'RATE_LIMITED', NULL, ?)
                    """,
                    (inbound_id, platform, source_id, external_msg_id, sender_id, sender_name, msg_type, text, sanitized, now_s),
                )
                self.record_event(conn, "RATE_LIMITED", inbound_id, {"sender_id": sender_id, "recent_jobs": recent_jobs})
                conn.commit()
                return InboundResult("RATE_LIMITED", inbound_id, reason="per-user daily limit reached")

            job_id = f"job_{uuid.uuid4().hex[:14]}"
            conn.execute(
                """
                INSERT INTO inference_jobs (
                    job_id, platform, sender_id, sender_name, inbound_ids_json,
                    merged_count, merged_text, status, ready_after, created_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, 'PENDING', ?, ?)
                """,
                (job_id, platform, sender_id, sender_name, json.dumps([inbound_id]), sanitized, ready_after, now_s),
            )
            conn.execute(
                """
                INSERT INTO inbound_messages (
                    inbound_id, platform, source_id, external_msg_id, sender_id, sender_name,
                    msg_type, raw_text, sanitized_text, status, job_id, received_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?)
                """,
                (inbound_id, platform, source_id, external_msg_id, sender_id, sender_name, msg_type, text, sanitized, job_id, now_s),
            )
            conn.commit()
            return InboundResult("ACCEPTED", inbound_id, job_id)

    def recover_stale_processing(self) -> int:
        """Reset any PROCESSING jobs left over from a crash/restart back to FAILED_RETRYABLE."""
        now_s = iso_now()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE inference_jobs
                SET status='FAILED_RETRYABLE', ready_after=?, last_error='recovered after process restart'
                WHERE status='PROCESSING'
                """,
                (now_s,),
            )
            conn.commit()
            return cur.rowcount

    def claim_next_job(self, worker_name: str) -> dict | None:
        now_s = iso_now()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM inference_jobs
                WHERE status IN ('PENDING', 'FAILED_RETRYABLE') AND ready_after <= ?
                ORDER BY created_at ASC LIMIT 1
                """,
                (now_s,),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                """
                UPDATE inference_jobs
                SET status='PROCESSING', attempts=attempts+1, worker_name=?, started_at=?
                WHERE job_id=?
                """,
                (worker_name, now_s, row["job_id"]),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM inference_jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            return dict(updated)

    def mark_draft_ready(self, job_id: str, draft_reply: str, queue_wait_ms: float, infer_ms: float) -> None:
        now_s = iso_now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE inference_jobs
                SET status='DRAFT_READY', draft_reply=?, drafted_at=?, queue_wait_ms=?, infer_ms=?, last_error=''
                WHERE job_id=?
                """,
                (draft_reply, now_s, round(queue_wait_ms, 2), round(infer_ms, 2), job_id),
            )
            self.record_event(conn, "DRAFT_READY", job_id, {"queue_wait_ms": round(queue_wait_ms, 2), "infer_ms": round(infer_ms, 2)})
            conn.commit()

    def mark_job_failed(self, job_id: str, error: str, retry_delay_s: float) -> str:
        now = utc_now()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT attempts FROM inference_jobs WHERE job_id=?", (job_id,)).fetchone()
            attempts = row["attempts"] if row else self.max_retries
            if attempts >= self.max_retries:
                next_status = "DEAD_LETTER"
                ready_after = now.isoformat(timespec="microseconds")
            else:
                next_status = "FAILED_RETRYABLE"
                ready_after = (now + timedelta(seconds=retry_delay_s)).isoformat(timespec="microseconds")
            conn.execute(
                """
                UPDATE inference_jobs
                SET status=?, ready_after=?, last_error=?
                WHERE job_id=?
                """,
                (next_status, ready_after, error[:500], job_id),
            )
            self.record_event(conn, next_status, job_id, {"attempts": attempts, "error": error[:300], "retry_delay_s": retry_delay_s})
            conn.commit()
            return next_status

    def list_jobs(self, status: str | None = None, limit: int = 100) -> list[dict]:
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM inference_jobs WHERE status=? ORDER BY created_at ASC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM inference_jobs ORDER BY created_at ASC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def approve_draft(self, job_id: str, *, edited_reply: str | None = None, reviewer: str = "human", review_note: str = "") -> dict:
        now_s = iso_now()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM inference_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown job_id: {job_id}")
            if row["status"] != "DRAFT_READY":
                raise ValueError(f"Job {job_id} is in status {row['status']}, not DRAFT_READY")
            final_text = (edited_reply if edited_reply is not None else row["draft_reply"]).strip()
            if not final_text:
                raise ValueError("Final reply cannot be empty.")
            conn.execute(
                """
                UPDATE inference_jobs
                SET status='APPROVED', final_reply=?, reviewer=?, review_note=?, reviewed_at=?
                WHERE job_id=?
                """,
                (final_text, reviewer, review_note, now_s, job_id),
            )
            self.record_event(conn, "APPROVED", job_id, {"reviewer": reviewer, "edited": edited_reply is not None})
            conn.commit()
            return dict(conn.execute("SELECT * FROM inference_jobs WHERE job_id=?", (job_id,)).fetchone())

    def reject_draft(self, job_id: str, *, reviewer: str = "human", review_note: str = "") -> dict:
        now_s = iso_now()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM inference_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown job_id: {job_id}")
            if row["status"] != "DRAFT_READY":
                raise ValueError(f"Job {job_id} is in status {row['status']}, not DRAFT_READY")
            conn.execute(
                """
                UPDATE inference_jobs
                SET status='REJECTED', reviewer=?, review_note=?, reviewed_at=?
                WHERE job_id=?
                """,
                (reviewer, review_note, now_s, job_id),
            )
            self.record_event(conn, "REJECTED", job_id, {"reviewer": reviewer, "reason": review_note})
            conn.commit()
            return dict(conn.execute("SELECT * FROM inference_jobs WHERE job_id=?", (job_id,)).fetchone())

    def mark_sent(self, job_id: str, detail: dict | None = None) -> None:
        now_s = iso_now()
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE inference_jobs SET status='SENT', sent_at=? WHERE job_id=?", (now_s, job_id))
            self.record_event(conn, "SENT", job_id, detail or {})
            conn.commit()

    def open_circuit(self, platform: str, reason: str, cooldown_hours: float = 24.0) -> None:
        now = utc_now()
        until = now + timedelta(hours=cooldown_hours)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO circuit_breakers (platform, state, opened_at, until_at, reason)
                VALUES (?, 'OPEN', ?, ?, ?)
                """,
                (platform, now.isoformat(timespec="microseconds"), until.isoformat(timespec="microseconds"), reason[:300]),
            )
            self.record_event(conn, "CIRCUIT_OPEN", platform, {"reason": reason[:300], "until_at": until.isoformat()})
            conn.commit()

    def is_circuit_open(self, platform: str) -> tuple[bool, str]:
        now_s = iso_now()
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM circuit_breakers WHERE platform=?", (platform,)).fetchone()
            if row is None or row["state"] != "OPEN":
                return False, ""
            if row["until_at"] and row["until_at"] <= now_s:
                return False, ""
            return True, row["reason"]

    def stats(self) -> dict:
        with self._lock, self._connect() as conn:
            inbound_counts = dict(
                conn.execute("SELECT status, COUNT(*) FROM inbound_messages GROUP BY status").fetchall()
            )
            job_counts = dict(
                conn.execute("SELECT status, COUNT(*) FROM inference_jobs GROUP BY status").fetchall()
            )
            breakers = [dict(r) for r in conn.execute("SELECT * FROM circuit_breakers").fetchall()]
            total_in = conn.execute("SELECT COUNT(*) FROM inbound_messages").fetchone()[0]
            total_jobs = conn.execute("SELECT COUNT(*) FROM inference_jobs").fetchone()[0]
            return {
                "total_inbound": total_in,
                "inbound_by_status": inbound_counts,
                "total_jobs": total_jobs,
                "jobs_by_status": job_counts,
                "circuit_breakers": breakers,
            }
