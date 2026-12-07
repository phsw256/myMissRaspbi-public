"""End-to-end integration tests for the public blind-ballot static site & PC pull pipeline."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
import urllib.error
import urllib.request

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build_public_ballot_pool as builder
import local_ballot_test_server as local_srv
import pull_public_ballot as puller


class PublicBallotPipelineTests(unittest.TestCase):
    def test_pool_contains_80_disjoint_diff_pairs_and_no_secrets(self):
        pool = builder.build_pool(REPO_ROOT, "2026-12-07T00:00:00+00:00")
        self.assertEqual(pool["total_pairs"], 80)
        self.assertEqual(pool["batches"]["V2-BLANK-WARM"]["published_diff_pairs"], 40)
        self.assertEqual(pool["batches"]["V2-NAME-CUTE"]["published_diff_pairs"], 40)
        qids = [item["question_id"] for item in pool["items"]]
        self.assertEqual(len(qids), len(set(qids)))
        for item in pool["items"]:
            self.assertNotEqual(item["cand_1"], item["cand_2"])
            self.assertEqual(len(item["content_sha256"]), 64)

    def test_submit_auth_pagination_dedup_unflip_and_private_decode(self):
        pool = builder.build_pool(REPO_ROOT, "2026-12-07T00:00:00+00:00")
        first = pool["items"][0]
        second = pool["items"][-1]  # R2-ABL-10:P10 (or last diff pair)
        private_keys = puller.load_private_keys(REPO_ROOT)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = tmp_dir / "collector.jsonl"
            token = "test-secret-pull-token-123"
            server = local_srv.LocalBallotServer(0, REPO_ROOT / "site/public-ballot", store, token)
            port = server.server_port
            th = Thread(target=server.serve_forever, daemon=True)
            th.start()
            try:
                base = f"http://127.0.0.1:{port}"
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                # 1. Unauthorized pull must return 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(f"{base}/api/pull")
                self.assertEqual(ctx.exception.code, 401)

                # 2. Submit visitor 1 with flipped=True picking "left" (= cand_2 = private right)
                sub1 = {
                    "schema_version": "public-ballot-submission-v1",
                    "submission_id": "sub_test_001",
                    "submitted_at": "2026-12-07T02:20:00Z",
                    "participant_id": "anon_user_001",
                    "nickname": "测试网友1",
                    "votes": [
                        {
                            "pair_id": first["pair_id"],
                            "content_sha256": first["content_sha256"],
                            "fit": "left",
                            "preference": "left",
                            "note": "左边更亲切",
                            "updated_at": "2026-12-07T02:19:50Z",
                            "presentation": {"flipped": True},
                        }
                    ],
                }
                req1 = urllib.request.Request(
                    f"{base}/api/submit",
                    data=json.dumps(sub1).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req1) as r:
                    self.assertEqual(r.status, 201)

                # 3. Same visitor updates first vote later (flipped=True, now picks "right" = cand_1) + adds second vote
                sub2 = {
                    "schema_version": "public-ballot-submission-v1",
                    "submission_id": "sub_test_002",
                    "submitted_at": "2026-12-07T02:25:00Z",
                    "participant_id": "anon_user_001",
                    "nickname": "测试网友1",
                    "votes": [
                        {
                            "pair_id": first["pair_id"],
                            "content_sha256": first["content_sha256"],
                            "fit": "right",
                            "preference": "right",
                            "note": "改选右边",
                            "updated_at": "2026-12-07T02:24:50Z",
                            "presentation": {"flipped": True},
                        },
                        {
                            "pair_id": second["pair_id"],
                            "content_sha256": second["content_sha256"],
                            "fit": "both",
                            "preference": "neither",
                            "note": "",
                            "updated_at": "2026-12-07T02:24:55Z",
                            "presentation": {"flipped": False},
                        },
                    ],
                }
                req2 = urllib.request.Request(
                    f"{base}/api/submit",
                    data=json.dumps(sub2).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with opener.open(req2) as r:
                    self.assertEqual(r.status, 201)

                # 4. Tampered hash vote via offline JSON file must be rejected by PC puller
                offline_dir = tmp_dir / "offline"
                offline_dir.mkdir()
                bad_file = offline_dir / "tampered.json"
                bad_file.write_text(
                    json.dumps(
                        {
                            "schema_version": "public-ballot-submission-v1",
                            "submission_id": "sub_bad_001",
                            "submitted_at": "2026-12-07T02:26:00Z",
                            "participant_id": "anon_bad",
                            "votes": [
                                {
                                    "pair_id": first["pair_id"],
                                    "content_sha256": "0" * 64,
                                    "fit": "left",
                                    "preference": None,
                                    "presentation": {"flipped": False},
                                }
                            ],
                        }
                    ),
                    encoding="utf-8",
                )

                # 5. Pull with small page size=1 to test cursor pagination + idempotency
                pulled = puller.pull_from_http(f"{base}/api/pull", token, limit=1)
                self.assertEqual(len(pulled), 2)
                pulled.extend(puller.load_from_dir(offline_dir))

                pool_map = {x["pair_id"]: x for x in pool["items"]}
                state_dir = tmp_dir / "state"
                conn = puller.init_db(state_dir / "ballot.sqlite3")
                stats1 = puller.ingest_submissions(conn, state_dir / "sub.jsonl", pulled, pool_map)
                self.assertEqual(stats1["new_submissions"], 2)
                self.assertEqual(stats1["rejected_submissions"], 1)
                self.assertEqual(stats1["rejected_votes"], 1)

                # Second pull of exact same records must be idempotent (0 new, 2 duplicates)
                stats2 = puller.ingest_submissions(conn, state_dir / "sub.jsonl", pulled[:2], pool_map)
                self.assertEqual(stats2["new_submissions"], 0)
                self.assertEqual(stats2["duplicate_submissions"], 2)

                summary = puller.decode_and_summarize(conn, private_keys, pool_map)
                conn.close()

                # Deduped to 2 votes total (visitor 1 updated vote 1 + added vote 2)
                self.assertEqual(summary["unique_participants"], 1)
                self.assertEqual(summary["deduplicated_votes"], 2)

                # Verify un-flip decoding on first item:
                # flipped=True, chose "right" -> cand_1 -> private_keys[first]['cand_1']
                expected_variant = private_keys[first["pair_id"]]["cand_1"]
                self.assertEqual(summary["by_batch"][first["batch_id"]]["fit"][expected_variant], 1)
                self.assertEqual(summary["by_batch"][second["batch_id"]]["fit"]["both"], 1)
                self.assertEqual(summary["by_batch"][second["batch_id"]]["preference"]["neither"], 1)
                self.assertEqual(len(summary["notes"]), 1)
                self.assertEqual(summary["notes"][0]["note"], "改选右边")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
