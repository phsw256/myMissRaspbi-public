"""High-intensity multi-source concurrent + heavy-tail high-latency Mock stress test.

Simulates 30-40 concurrent external sources sending DMs simultaneously to the
live HTTP `/api/inbound` bridge while a single-concurrency HighLatencyMockWorker
processes them with real 3-25s heavy-tail latency, injected timeouts, HTTP 500s,
and a simulated Pi offline window with automatic recovery.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import statistics
import sys
from threading import Event, Thread
import time
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dm_backend.outbox import OutboxDispatcher, PlatformRiskError
from dm_backend.server import DMBridgeServer
from dm_backend.store import DMStore
from dm_backend.workers import HighLatencyMockWorker, QueueRunner


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


def post_json(url: str, payload: dict) -> tuple[int, dict]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        with opener.open(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def run_stress(
    out_dir: Path,
    *,
    num_sources: int = 32,
    debounce_s: float = 0.8,
    min_latency_s: float = 3.0,
    max_latency_s: float = 25.0,
    time_scale: float = 1.0,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    db_path = out_dir / "stress-dm.sqlite3"
    if db_path.exists():
        db_path.unlink()

    store = DMStore(
        db_path,
        debounce_seconds=debounce_s,
        per_user_daily_limit=3,
        max_retries=4,
    )
    offline_event = Event()
    mock_worker = HighLatencyMockWorker(
        seed=20261207,
        min_latency_s=min_latency_s,
        max_latency_s=max_latency_s,
        tail_prob=0.22,
        timeout_rate=0.10,
        http500_rate=0.08,
        offline_event=offline_event,
        time_scale=time_scale,
    )
    runner = QueueRunner(store, mock_worker, poll_interval_s=0.1)
    server = DMBridgeServer(0, store)
    port = server.server_port
    srv_thread = Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    runner.start()

    inbound_url = f"http://127.0.0.1:{port}/api/inbound"
    t_start = time.monotonic()

    # Construct multi-source workload across 32 concurrent sources:
    # - 18 normal unique text users (1 msg each -> 18 jobs)
    # - 6 burst users (each sends 3 rapid msgs within 0.2s -> should debounce-merge into 6 jobs!)
    # - 4 duplicate-delivery sources (resend identical external_msg_id -> should dedup!)
    # - 3 non-text sources (image / sticker / video_card -> SKIPPED_NON_TEXT)
    # - 1 self-message source (sender_id = bot_mymissraspbi -> SKIPPED_SELF)
    # Plus 1 dedicated spammer sent after debounce flush to test per-user daily quota (limit=3)
    tasks = []
    for i in range(18):
        tasks.append(("normal", f"src_norm_{i:02d}", f"uid_norm_{i:02d}", f"网友{i:02d}", f"msg_n_{i:02d}", "text", f"小树莓你好，请问树莓派第{i}个传感器怎么接线？"))
    for i in range(6):
        for b in range(3):
            tasks.append(("burst", f"src_burst_{i:02d}", f"uid_burst_{i:02d}", f"连发网友{i:02d}", f"msg_b_{i:02d}_{b}", "text", f"连发第{b+1}句：小树莓在吗？"))
    for i in range(4):
        tasks.append(("dup", f"src_norm_{i:02d}", f"uid_norm_{i:02d}", f"网友{i:02d}", f"msg_n_{i:02d}", "text", f"小树莓你好，请问树莓派第{i}个传感器怎么接线？"))
    for i, mtype in enumerate(("image", "sticker", "video_card")):
        tasks.append(("nontext", f"src_nt_{i:02d}", f"uid_nt_{i:02d}", f"表情网友{i}", f"msg_nt_{i:02d}", mtype, ""))
    tasks.append(("self", "src_self", "bot_mymissraspbi", "小树莓", "msg_self_01", "text", "我自己的历史回复"))

    http_latencies_ms = []
    http_statuses = {}

    def send_one(item):
        kind, src_id, uid, uname, ext_id, mtype, text = item
        if kind == "dup":
            time.sleep(0.15)
        t0 = time.monotonic()
        code, body = post_json(
            inbound_url,
            {
                "platform": "bilibili",
                "source_id": src_id,
                "external_msg_id": ext_id,
                "sender_id": uid,
                "sender_name": uname,
                "msg_type": mtype,
                "text": text,
            },
        )
        return kind, code, body, (time.monotonic() - t0) * 1000.0

    # Launch all concurrent senders simultaneously!
    with ThreadPoolExecutor(max_workers=num_sources) as pool:
        futs = [pool.submit(send_one, item) for item in tasks]
        for fut in as_completed(futs):
            kind, code, body, ms = fut.result()
            http_latencies_ms.append(ms)
            key = f"{code}:{body.get('status')}"
            http_statuses[key] = http_statuses.get(key, 0) + 1

    ingest_elapsed_s = time.monotonic() - t_start
    print(f"[STRESS] Ingested {len(tasks)} concurrent requests in {ingest_elapsed_s:.3f}s; statuses={http_statuses}", flush=True)

    # Trigger a simulated Pi offline window mid-run (e.g. 5s offline, then recover!)
    time.sleep(2.0 * time_scale)
    print("[STRESS] Injecting simulated Pi OFFLINE window...", flush=True)
    offline_event.set()
    time.sleep(4.0 * time_scale)
    offline_event.clear()
    print("[STRESS] Simulated Pi back ONLINE; waiting for queue drain...", flush=True)

    # Wait until all jobs reach terminal inference states (DRAFT_READY or DEAD_LETTER)
    deadline = time.monotonic() + max(60.0, 420.0 * time_scale)
    while time.monotonic() < deadline:
        st = store.stats()["jobs_by_status"]
        in_flight = st.get("PENDING", 0) + st.get("PROCESSING", 0) + st.get("FAILED_RETRYABLE", 0)
        if in_flight == 0:
            break
        time.sleep(0.5)

    # Test per-user daily quota enforcement AFTER previous jobs are no longer PENDING
    # Send 4 sequential messages (spaced past debounce? No, test with already-exhausted user uid_spam)
    spam_results = []
    for k in range(5):
        code, body = post_json(
            inbound_url,
            {
                "platform": "bilibili",
                "source_id": f"src_spam_{k}",
                "external_msg_id": f"msg_spam_{k}",
                "sender_id": "uid_spammer",
                "sender_name": "高频刷屏号",
                "msg_type": "text",
                "text": f"刷屏消息第{k+1}条",
            },
        )
        spam_results.append((code, body.get("status")))
        # Force job out of PENDING so next message tests daily quota instead of debounce merge
        if body.get("job_id"):
            with store._lock, store._connect() as conn:
                conn.execute("UPDATE inference_jobs SET status='DRAFT_READY' WHERE job_id=?", (body["job_id"],))
                conn.commit()

    runner.stop()
    server.shutdown()
    server.server_close()

    total_wall_s = time.monotonic() - t_start
    final_stats = store.stats()
    all_jobs = store.list_jobs(limit=500)

    # Verify strict human-in-the-loop gate: ZERO jobs should be SENT before human approval!
    sent_before_review = final_stats["jobs_by_status"].get("SENT", 0)
    assert sent_before_review == 0, f"Human-in-the-loop violated: {sent_before_review} SENT without approval!"

    # Test human approval + dry-run outbox + HTTP 412 circuit breaker on approved drafts
    draft_jobs = [j for j in all_jobs if j["status"] == "DRAFT_READY" and j["sender_id"] != "uid_spammer"]
    approved_ids = []
    for j in draft_jobs[:3]:
        store.approve_draft(j["job_id"], reviewer="user_stress_test", review_note="核验放行")
        approved_ids.append(j["job_id"])

    # Dispatch 1st approved job in dry_run -> SENT; then inject HTTP 412 on 2nd -> CIRCUIT_OPEN!
    disp_dry = OutboxDispatcher(store, dry_run=True)
    dry_res = disp_dry.dispatch_approved(limit=1)

    def risk_412_sender(_job):
        raise PlatformRiskError(412, "Bilibili risk control HTTP 412")

    disp_412 = OutboxDispatcher(store, sender_fn=risk_412_sender, dry_run=False, cooldown_hours=24.0)
    risk_res = disp_412.dispatch_approved(limit=10)
    circuit_open, circuit_reason = store.is_circuit_open("bilibili")

    real_jobs = [j for j in all_jobs if j["sender_id"] != "uid_spammer"]
    infer_ms = [j["infer_ms"] for j in real_jobs if j["infer_ms"] is not None]
    wait_ms = [j["queue_wait_ms"] for j in real_jobs if j["queue_wait_ms"] is not None]
    merged_jobs = [j for j in real_jobs if j["merged_count"] > 1]
    retried_jobs = [j for j in real_jobs if j["attempts"] > 1]

    report = {
        "config": {
            "num_concurrent_sources": num_sources,
            "total_concurrent_requests": len(tasks),
            "debounce_s": debounce_s,
            "min_latency_s": min_latency_s,
            "max_latency_s": max_latency_s,
            "time_scale": time_scale,
            "timeout_rate": mock_worker.timeout_rate,
            "http500_rate": mock_worker.http500_rate,
        },
        "timings": {
            "total_wall_seconds": round(total_wall_s, 2),
            "http_ingest_wall_seconds": round(ingest_elapsed_s, 3),
            "http_ingest_p50_ms": percentile(http_latencies_ms, 50),
            "http_ingest_p95_ms": percentile(http_latencies_ms, 95),
            "http_ingest_max_ms": round(max(http_latencies_ms), 2),
            "infer_p50_ms": percentile(infer_ms, 50),
            "infer_p95_ms": percentile(infer_ms, 95),
            "infer_max_ms": round(max(infer_ms), 2) if infer_ms else 0.0,
            "queue_wait_p50_ms": percentile(wait_ms, 50),
            "queue_wait_p95_ms": percentile(wait_ms, 95),
            "queue_wait_max_ms": round(max(wait_ms), 2) if wait_ms else 0.0,
        },
        "counts": {
            "http_statuses": http_statuses,
            "worker_total_attempts": mock_worker.calls,
            "real_jobs_total": len(real_jobs),
            "real_jobs_draft_ready": sum(1 for j in real_jobs if j["status"] == "DRAFT_READY"),
            "real_jobs_dead_letter": sum(1 for j in real_jobs if j["status"] == "DEAD_LETTER"),
            "debounce_merged_jobs": len(merged_jobs),
            "debounce_merged_total_msgs": sum(j["merged_count"] for j in merged_jobs),
            "retried_and_recovered_jobs": sum(1 for j in retried_jobs if j["status"] == "DRAFT_READY"),
            "spam_quota_results": spam_results,
            "sent_before_human_review": sent_before_review,
        },
        "outbox_verification": {
            "dry_run_dispatch": dry_res,
            "http412_dispatch": risk_res,
            "circuit_open_after_412": circuit_open,
            "circuit_reason": circuit_reason,
        },
        "final_store_stats": store.stats(),
    }
    store.close()

    (out_dir / "stress_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return report


def main() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description="Run high-latency multi-source DM backend stress test.")
    parser.add_argument("--out-dir", type=Path, default=repo_root / "build/dm-stress-run")
    parser.add_argument("--time-scale", type=float, default=1.0, help="1.0 = real 3-25s delays")
    args = parser.parse_args()
    run_stress(args.out_dir, time_scale=args.time_scale)


if __name__ == "__main__":
    main()
