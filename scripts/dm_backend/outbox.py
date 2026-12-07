"""Human-approved outbox dispatcher with content guard, rate limiting, and 412 circuit breaker."""
from __future__ import annotations

import re
import time
from typing import Callable

from .store import DMStore

LINK_RE = re.compile(r"(https?://|www\.|微信|加v|加V|QQ号|vx[:：])", re.IGNORECASE)
DEFAULT_SENSITIVE_TERMS = ("代开发票", "兼职刷单", "赌博", "外挂")


class PlatformRiskError(RuntimeError):
    """Raised when the upstream social platform returns HTTP 412 or a risk/ban code."""

    def __init__(self, code: int | str, message: str):
        super().__init__(f"Platform risk code {code}: {message}")
        self.code = code


def check_outbound_safety(text: str, extra_blocked: tuple[str, ...] = ()) -> str | None:
    if not text or not text.strip():
        return "empty outbound reply"
    if LINK_RE.search(text):
        return "outbound reply contains external link or contact solicitation"
    for term in (*DEFAULT_SENSITIVE_TERMS, *extra_blocked):
        if term and term in text:
            return f"outbound reply contains blocked term: {term}"
    return None


class OutboxDispatcher:
    """Dispatches ONLY human-approved (`APPROVED`) jobs with rate limits and circuit breaker."""

    def __init__(
        self,
        store: DMStore,
        *,
        sender_fn: Callable[[dict], dict] | None = None,
        min_interval_s: float = 0.0,
        dry_run: bool = True,
        cooldown_hours: float = 24.0,
    ) -> None:
        self.store = store
        self.sender_fn = sender_fn
        self.min_interval_s = min_interval_s
        self.dry_run = dry_run
        self.cooldown_hours = cooldown_hours
        self._last_sent_mono = 0.0

    def dispatch_approved(self, limit: int = 50) -> dict:
        summary = {"sent": 0, "blocked_safety": 0, "blocked_circuit": 0, "errors": 0, "dry_run": self.dry_run}
        approved_jobs = self.store.list_jobs(status="APPROVED", limit=limit)
        for job in approved_jobs:
            platform = job["platform"]
            is_open, reason = self.store.is_circuit_open(platform)
            if is_open:
                summary["blocked_circuit"] += 1
                continue

            safety_err = check_outbound_safety(job["final_reply"])
            if safety_err:
                summary["blocked_safety"] += 1
                with self.store._lock, self.store._connect() as conn:
                    self.store.record_event(conn, "OUTBOX_BLOCKED_SAFETY", job["job_id"], {"reason": safety_err})
                    conn.commit()
                continue

            if self.min_interval_s > 0:
                wait = self.min_interval_s - (time.monotonic() - self._last_sent_mono)
                if wait > 0:
                    time.sleep(wait)

            try:
                if self.dry_run or self.sender_fn is None:
                    detail = {"dry_run": True, "reply_len": len(job["final_reply"])}
                else:
                    detail = self.sender_fn(job) or {"dry_run": False}
                self._last_sent_mono = time.monotonic()
                self.store.mark_sent(job["job_id"], detail)
                summary["sent"] += 1
            except PlatformRiskError as exc:
                self.store.open_circuit(platform, str(exc), cooldown_hours=self.cooldown_hours)
                summary["blocked_circuit"] += 1
                break
            except Exception as exc:
                summary["errors"] += 1
                with self.store._lock, self.store._connect() as conn:
                    self.store.record_event(conn, "OUTBOX_ERROR", job["job_id"], {"error": repr(exc)})
                    conn.commit()
        return summary
