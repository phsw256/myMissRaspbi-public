"""Unit and chaos tests for the SQLite-backed asynchronous DM reply backend."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
from threading import Event
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from dm_backend.outbox import OutboxDispatcher, PlatformRiskError, check_outbound_safety
from dm_backend.store import DMStore
from dm_backend.stress_test import run_stress
from dm_backend.workers import HighLatencyMockWorker, QueueRunner


class DMBackendTests(unittest.TestCase):
    def test_dedup_nontext_self_debounce_and_crash_recovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = DMStore(Path(tmp) / "dm.sqlite3", debounce_seconds=0.05, per_user_daily_limit=2)

            # 1. Self & non-text ignored
            r_self = store.ingest_inbound(
                platform="bilibili", source_id="s1", external_msg_id="m0", sender_id="bot_mymissraspbi", text="hi"
            )
            self.assertEqual(r_self.status, "SKIPPED_SELF")

            r_img = store.ingest_inbound(
                platform="bilibili", source_id="s1", external_msg_id="m1", sender_id="u1", msg_type="image", text="[img]"
            )
            self.assertEqual(r_img.status, "SKIPPED_NON_TEXT")

            # 2. Rapid burst from u1 merges into ONE job; duplicate external_msg_id ignored
            r1 = store.ingest_inbound(platform="bilibili", source_id="s1", external_msg_id="m2", sender_id="u1", text="第一句")
            r1_dup = store.ingest_inbound(platform="bilibili", source_id="s1", external_msg_id="m2", sender_id="u1", text="第一句")
            r2 = store.ingest_inbound(platform="bilibili", source_id="s1", external_msg_id="m3", sender_id="u1", text="第二句")
            self.assertEqual(r1.status, "ACCEPTED")
            self.assertEqual(r1_dup.status, "DUPLICATE")
            self.assertEqual(r2.status, "ACCEPTED")
            self.assertEqual(r1.job_id, r2.job_id)

            jobs = store.list_jobs()
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["merged_count"], 2)
            self.assertIn("第一句\n第二句", jobs[0]["merged_text"])

            # 3. Crash recovery resets PROCESSING back to FAILED_RETRYABLE
            time.sleep(0.08)
            claimed = store.claim_next_job("test-worker")
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["status"], "PROCESSING")

            recovered = store.recover_stale_processing()
            self.assertEqual(recovered, 1)
            self.assertEqual(store.list_jobs()[0]["status"], "FAILED_RETRYABLE")
            store.close()

    def test_human_approval_gate_safety_guard_and_412_circuit_breaker(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = DMStore(Path(tmp) / "dm.sqlite3", debounce_seconds=0.0)
            r1 = store.ingest_inbound(platform="bilibili", source_id="s1", external_msg_id="m1", sender_id="u1", text="你好")
            r2 = store.ingest_inbound(platform="bilibili", source_id="s1", external_msg_id="m2", sender_id="u2", text="在吗")
            runner = QueueRunner(store, HighLatencyMockWorker(min_latency_s=0.01, max_latency_s=0.02, time_scale=1.0))
            self.assertTrue(runner.process_one())
            self.assertTrue(runner.process_one())

            # Before human approval, dispatcher must send ZERO messages
            disp = OutboxDispatcher(store, dry_run=True)
            self.assertEqual(disp.dispatch_approved()["sent"], 0)

            # Outbound safety filter blocks links / contact info
            self.assertIsNotNone(check_outbound_safety("加我微信看详情 https://example.com"))
            self.assertIsNone(check_outbound_safety("你好呀，我是小树莓，很高兴认识你！"))

            # Approve both; first triggers 412 risk -> circuit opens immediately, second stays unsent!
            store.approve_draft(r1.job_id, edited_reply="你好呀！我是小树莓。")
            store.approve_draft(r2.job_id, edited_reply="在的呢！")

            def fail_412(_job):
                raise PlatformRiskError(412, "blocked")

            res = OutboxDispatcher(store, sender_fn=fail_412, dry_run=False).dispatch_approved()
            self.assertEqual(res["sent"], 0)
            self.assertEqual(res["blocked_circuit"], 1)
            is_open, _ = store.is_circuit_open("bilibili")
            self.assertTrue(is_open)
            store.close()

    def test_fast_scaled_concurrent_stress_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            rep = run_stress(Path(tmp), num_sources=32, debounce_s=0.1, min_latency_s=3.0, max_latency_s=25.0, time_scale=0.01)
            self.assertEqual(rep["counts"]["real_jobs_total"], 24)  # 18 normal + 6 merged bursts
            self.assertEqual(rep["counts"]["debounce_merged_jobs"], 6)
            self.assertEqual(rep["counts"]["debounce_merged_total_msgs"], 18)
            self.assertEqual(rep["counts"]["real_jobs_draft_ready"], 24)
            self.assertEqual(rep["counts"]["real_jobs_dead_letter"], 0)
            self.assertEqual(rep["counts"]["sent_before_human_review"], 0)
            self.assertTrue(rep["outbox_verification"]["circuit_open_after_412"])
            # Spammer: first 3 accepted, 4th & 5th rate limited (429)
            self.assertEqual(rep["counts"]["spam_quota_results"], [
                (202, "ACCEPTED"), (202, "ACCEPTED"), (202, "ACCEPTED"),
                (429, "RATE_LIMITED"), (429, "RATE_LIMITED"),
            ])


if __name__ == "__main__":
    unittest.main()
