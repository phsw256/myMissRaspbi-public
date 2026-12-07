"""PC-side asynchronous pull, verify, deduplicate, and private-key decode pipeline
for myMissRaspbi public blind-ballot submissions.

Supports pulling from:
  1. Deployed Cloudflare Worker (or local mock collector) `/api/pull` with Bearer token
     read from environment variable `BALLOT_PULL_TOKEN` (default).
  2. Offline exported `*.json` files in a local folder (`--from-dir`).

All private A/B mappings (`piworkspace/*/ballot-key.json`) are read ONLY locally on PC.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import urllib.parse
import urllib.request

VALID_CHOICES = {"left", "right", "both", "neither", None}

PRIVATE_KEY_FILES = {
    "V2-BLANK-WARM": "piworkspace/PUBLIC-V2-BLANK-WARM/ballot-key.json",
    "V2-NAME-CUTE": "piworkspace/PUBLIC-V2-NAME-CUTE/ballot-key.json",
    "R2-100": "piworkspace/R2-100/ballot-key.json",
    "R2-ABL-10": "piworkspace/R2-ABL-10/ballot-key.json",
}


def load_pool(pool_path: Path) -> dict[str, dict]:
    pool = json.loads(pool_path.read_text(encoding="utf-8-sig"))
    return {item["pair_id"]: item for item in pool["items"]}


def load_private_keys(repo_root: Path) -> dict[str, dict[str, str]]:
    """Map pair_id -> {'cand_1': 'A'|'B', 'cand_2': 'A'|'B'} strictly on PC."""
    keys: dict[str, dict[str, str]] = {}
    for batch_id, rel in PRIVATE_KEY_FILES.items():
        p = repo_root / rel
        if not p.is_file():
            continue
        rows = json.loads(p.read_text(encoding="utf-8-sig"))
        for row in rows:
            pair_id = f"{batch_id}:{row['id']}"
            keys[pair_id] = {"cand_1": row["left"], "cand_2": row["right"]}
    return keys


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS submissions (
            submission_id TEXT PRIMARY KEY,
            participant_id TEXT NOT NULL,
            nickname TEXT NOT NULL,
            submitted_at TEXT NOT NULL,
            received_at TEXT NOT NULL,
            source_kind TEXT NOT NULL,
            raw_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS votes (
            participant_id TEXT NOT NULL,
            pair_id TEXT NOT NULL,
            submission_id TEXT NOT NULL,
            batch_id TEXT NOT NULL,
            question_id TEXT NOT NULL,
            scenario TEXT NOT NULL,
            flipped INTEGER NOT NULL,
            fit_raw TEXT,
            pref_raw TEXT,
            fit_candidate TEXT,
            pref_candidate TEXT,
            note TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (participant_id, pair_id)
        )
        """
    )
    conn.commit()
    return conn


def pull_from_http(pull_url: str, token: str, limit: int = 50) -> list[dict]:
    host = urllib.parse.urlsplit(pull_url).hostname or ""
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if host in ("127.0.0.1", "localhost")
        else urllib.request.build_opener()
    )
    collected: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()

    while True:
        params = {"limit": str(limit)}
        if cursor:
            params["cursor"] = cursor
        sep = "&" if "?" in pull_url else "?"
        req = urllib.request.Request(
            f"{pull_url}{sep}{urllib.parse.urlencode(params)}",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "myMissRaspbi-BallotPuller/1.0",
            },
        )
        with opener.open(req, timeout=30) as resp:
            if resp.status != 200:
                raise RuntimeError(f"Pull endpoint returned HTTP {resp.status}")
            data = json.loads(resp.read().decode("utf-8"))

        for entry in data.get("items", []):
            if "payload" in entry and isinstance(entry["payload"], dict):
                collected.append(
                    {
                        "received_at": entry.get("received_at") or datetime.now(timezone.utc).isoformat(),
                        "source_kind": "http_pull",
                        "payload": entry["payload"],
                    }
                )
            else:
                collected.append(
                    {
                        "received_at": datetime.now(timezone.utc).isoformat(),
                        "source_kind": "http_pull",
                        "payload": entry,
                    }
                )

        if data.get("list_complete", True) or not data.get("cursor"):
            break
        cursor = str(data["cursor"])
        if cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    return collected


def load_from_dir(folder: Path) -> list[dict]:
    collected: list[dict] = []
    for p in sorted(folder.glob("*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            collected.append(
                {
                    "received_at": datetime.now(timezone.utc).isoformat(),
                    "source_kind": f"file:{p.name}",
                    "payload": None,
                    "parse_error": repr(exc),
                }
            )
            continue
        collected.append(
            {
                "received_at": datetime.now(timezone.utc).isoformat(),
                "source_kind": f"file:{p.name}",
                "payload": obj,
            }
        )
    return collected


def resolve_candidate(choice: str | None, flipped: bool) -> str | None:
    if choice == "left":
        return "cand_2" if flipped else "cand_1"
    if choice == "right":
        return "cand_1" if flipped else "cand_2"
    return None


def ingest_submissions(
    conn: sqlite3.Connection,
    archive_jsonl: Path,
    entries: list[dict],
    pool_by_id: dict[str, dict],
) -> dict:
    stats = {
        "fetched_entries": len(entries),
        "new_submissions": 0,
        "duplicate_submissions": 0,
        "rejected_submissions": 0,
        "accepted_votes": 0,
        "rejected_votes": 0,
        "rejection_reasons": [],
    }

    for entry in entries:
        if entry.get("parse_error") or not isinstance(entry.get("payload"), dict):
            stats["rejected_submissions"] += 1
            stats["rejection_reasons"].append(f"{entry['source_kind']}: invalid JSON ({entry.get('parse_error')})")
            continue

        payload = entry["payload"]
        if payload.get("schema_version") != "public-ballot-submission-v1":
            stats["rejected_submissions"] += 1
            stats["rejection_reasons"].append(f"bad schema_version: {payload.get('schema_version')!r}")
            continue

        sub_id = str(payload.get("submission_id") or "").strip()
        participant_id = str(payload.get("participant_id") or "").strip()
        if not sub_id or not participant_id or not isinstance(payload.get("votes"), list):
            stats["rejected_submissions"] += 1
            stats["rejection_reasons"].append(f"missing core fields in {sub_id!r}")
            continue

        existing = conn.execute("SELECT 1 FROM submissions WHERE submission_id = ?", (sub_id,)).fetchone()
        if existing:
            stats["duplicate_submissions"] += 1
            continue

        valid_votes = []
        for v in payload["votes"]:
            if not isinstance(v, dict):
                stats["rejected_votes"] += 1
                continue
            pid = v.get("pair_id")
            pool_item = pool_by_id.get(pid)
            if not pool_item:
                stats["rejected_votes"] += 1
                stats["rejection_reasons"].append(f"{sub_id}: unknown pair_id {pid!r}")
                continue
            if v.get("content_sha256") != pool_item["content_sha256"]:
                stats["rejected_votes"] += 1
                stats["rejection_reasons"].append(f"{sub_id}: tampered content_sha256 for {pid}")
                continue
            fit = v.get("fit")
            pref = v.get("preference")
            if fit not in VALID_CHOICES or pref not in VALID_CHOICES or (fit is None and pref is None):
                stats["rejected_votes"] += 1
                stats["rejection_reasons"].append(f"{sub_id}: invalid choices for {pid}")
                continue
            pres = v.get("presentation")
            if not isinstance(pres, dict) or not isinstance(pres.get("flipped"), bool):
                stats["rejected_votes"] += 1
                stats["rejection_reasons"].append(f"{sub_id}: missing presentation.flipped for {pid}")
                continue

            flipped = pres["flipped"]
            valid_votes.append(
                {
                    "participant_id": participant_id,
                    "pair_id": pid,
                    "submission_id": sub_id,
                    "batch_id": pool_item["batch_id"],
                    "question_id": pool_item["question_id"],
                    "scenario": pool_item["scenario"],
                    "flipped": 1 if flipped else 0,
                    "fit_raw": fit,
                    "pref_raw": pref,
                    "fit_candidate": resolve_candidate(fit, flipped),
                    "pref_candidate": resolve_candidate(pref, flipped),
                    "note": str(v.get("note") or "").strip()[:500],
                    "updated_at": str(v.get("updated_at") or payload.get("submitted_at") or entry["received_at"]),
                }
            )

        if not valid_votes:
            stats["rejected_submissions"] += 1
            stats["rejection_reasons"].append(f"{sub_id}: zero valid votes after verification")
            continue

        conn.execute(
            """
            INSERT INTO submissions (submission_id, participant_id, nickname, submitted_at, received_at, source_kind, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sub_id,
                participant_id,
                str(payload.get("nickname") or "").strip()[:32],
                str(payload.get("submitted_at") or entry["received_at"]),
                entry["received_at"],
                entry["source_kind"],
                json.dumps(payload, ensure_ascii=False),
            ),
        )

        for vv in valid_votes:
            prev = conn.execute(
                "SELECT updated_at FROM votes WHERE participant_id = ? AND pair_id = ?",
                (vv["participant_id"], vv["pair_id"]),
            ).fetchone()
            if prev is None or vv["updated_at"] >= prev[0]:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO votes (
                        participant_id, pair_id, submission_id, batch_id, question_id, scenario,
                        flipped, fit_raw, pref_raw, fit_candidate, pref_candidate, note, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        vv["participant_id"],
                        vv["pair_id"],
                        vv["submission_id"],
                        vv["batch_id"],
                        vv["question_id"],
                        vv["scenario"],
                        vv["flipped"],
                        vv["fit_raw"],
                        vv["pref_raw"],
                        vv["fit_candidate"],
                        vv["pref_candidate"],
                        vv["note"],
                        vv["updated_at"],
                    ),
                )
            stats["accepted_votes"] += 1

        conn.commit()
        archive_jsonl.parent.mkdir(parents=True, exist_ok=True)
        with archive_jsonl.open("a", encoding="utf-8") as f:
            f.write(
                json.dumps(
                    {
                        "received_at": entry["received_at"],
                        "source_kind": entry["source_kind"],
                        "payload": payload,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        stats["new_submissions"] += 1

    return stats


def decode_and_summarize(
    conn: sqlite3.Connection,
    private_keys: dict[str, dict[str, str]],
    pool_by_id: dict[str, dict],
) -> dict:
    sub_count = conn.execute("SELECT COUNT(*) FROM submissions").fetchone()[0]
    participants = conn.execute("SELECT COUNT(DISTINCT participant_id) FROM votes").fetchone()[0]
    vote_rows = conn.execute(
        """
        SELECT v.participant_id, s.nickname, v.pair_id, v.batch_id, v.question_id, v.scenario,
               v.flipped, v.fit_raw, v.pref_raw, v.fit_candidate, v.pref_candidate, v.note, v.updated_at
        FROM votes v
        LEFT JOIN submissions s ON v.submission_id = s.submission_id
        ORDER BY v.batch_id, v.question_id, v.updated_at
        """
    ).fetchall()

    by_batch: dict[str, dict[str, Counter]] = defaultdict(lambda: {"fit": Counter(), "preference": Counter()})
    by_scenario: dict[str, dict[str, Counter]] = defaultdict(lambda: {"fit": Counter(), "preference": Counter()})
    notes_list = []

    def map_dim(raw_val: str | None, cand_id: str | None, key_map: dict[str, str]) -> str | None:
        if raw_val is None:
            return None
        if raw_val in ("both", "neither"):
            return raw_val
        if cand_id and cand_id in key_map:
            return key_map[cand_id]
        return "unmapped"

    for row in vote_rows:
        (
            participant_id,
            nickname,
            pair_id,
            batch_id,
            question_id,
            scenario,
            flipped,
            fit_raw,
            pref_raw,
            fit_cand,
            pref_cand,
            note,
            updated_at,
        ) = row
        kmap = private_keys.get(pair_id, {})
        fit_decoded = map_dim(fit_raw, fit_cand, kmap)
        pref_decoded = map_dim(pref_raw, pref_cand, kmap)

        if fit_decoded:
            by_batch[batch_id]["fit"][fit_decoded] += 1
            by_scenario[scenario]["fit"][fit_decoded] += 1
        if pref_decoded:
            by_batch[batch_id]["preference"][pref_decoded] += 1
            by_scenario[scenario]["preference"][pref_decoded] += 1

        if note:
            left_variant = kmap.get("cand_2" if flipped else "cand_1", "?")
            right_variant = kmap.get("cand_1" if flipped else "cand_2", "?")
            notes_list.append(
                {
                    "pair_id": pair_id,
                    "scenario": scenario,
                    "question": pool_by_id.get(pair_id, {}).get("question", ""),
                    "participant": nickname or participant_id,
                    "displayed_left_variant": left_variant,
                    "displayed_right_variant": right_variant,
                    "fit_decoded": fit_decoded,
                    "preference_decoded": pref_decoded,
                    "note": note,
                    "updated_at": updated_at,
                }
            )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_submissions": sub_count,
        "unique_participants": participants,
        "deduplicated_votes": len(vote_rows),
        "by_batch": {
            b: {"fit": dict(d["fit"]), "preference": dict(d["preference"])}
            for b, d in sorted(by_batch.items())
        },
        "by_scenario": {
            sc: {"fit": dict(d["fit"]), "preference": dict(d["preference"])}
            for sc, d in sorted(by_scenario.items())
        },
        "notes": notes_list,
    }


def render_markdown(summary: dict, ingest_stats: dict) -> str:
    lines = [
        "# 公开盲评拉取与私有揭晓汇总",
        "",
        f"- 汇总时间（UTC）：`{summary['generated_at']}`",
        f"- 本次拉取：抓取 `{ingest_stats['fetched_entries']}` 份，新增有效提交 `{ingest_stats['new_submissions']}` 份，跳过重复 `{ingest_stats['duplicate_submissions']}` 份，拒绝 `{ingest_stats['rejected_submissions']}` 份（拒绝单题票 `{ingest_stats['rejected_votes']}`）",
        f"- 累计规模：**{summary['unique_participants']}** 位匿名访客，**{summary['total_submissions']}** 次提交，去重后共 **{summary['deduplicated_votes']}** 条有效选票",
        "",
        "## 按批次揭晓（私有密钥本地还原 A / B）",
        "",
        "| 批次 | 维度 | A 胜 | B 胜 | 都满意/符合 | 都不满意/符合 |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for batch_id, dims in summary["by_batch"].items():
        for dim_name, label in (("fit", "符合度"), ("preference", "喜好度")):
            c = dims[dim_name]
            lines.append(
                f"| {batch_id} | {label} | {c.get('A', 0)} | {c.get('B', 0)} | {c.get('both', 0)} | {c.get('neither', 0)} |"
            )

    lines.extend(["", "## 按场景揭晓", "", "| 场景 | 维度 | A 胜 | B 胜 | 都满意/符合 | 都不满意/符合 |", "|---|---|---:|---:|---:|---:|"])
    for sc, dims in summary["by_scenario"].items():
        for dim_name, label in (("fit", "符合度"), ("preference", "喜好度")):
            c = dims[dim_name]
            lines.append(
                f"| {sc} | {label} | {c.get('A', 0)} | {c.get('B', 0)} | {c.get('both', 0)} | {c.get('neither', 0)} |"
            )

    if summary["notes"]:
        lines.extend(["", "## 访客批注（保留原始左右显示对应的私有配置）", ""])
        for n in summary["notes"]:
            lines.append(
                f"- **{n['pair_id']}**（{n['scenario']}｜{n['participant']}｜显示左=`{n['displayed_left_variant']}`、右=`{n['displayed_right_variant']}`｜符合=`{n['fit_decoded']}`、喜好=`{n['preference_decoded']}`）：{n['note']}"
            )
    return "\n".join(lines) + "\n"


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Pull, verify, deduplicate, and decode public blind ballots on PC.")
    parser.add_argument("--pull-url", type=str, default="", help="Collector /api/pull URL")
    parser.add_argument("--token-env", type=str, default="BALLOT_PULL_TOKEN", help="Env var holding Bearer pull token")
    parser.add_argument("--from-dir", type=Path, default=None, help="Optional directory of exported *.json ballots")
    parser.add_argument(
        "--pool",
        type=Path,
        default=repo_root / "site/public-ballot/data/public-pool.json",
    )
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=repo_root / "build/public-ballot-pull",
    )
    args = parser.parse_args()

    if not args.pull_url and not args.from_dir:
        parser.error("请至少指定 --pull-url 或 --from-dir 之一。")

    pool_by_id = load_pool(args.pool)
    private_keys = load_private_keys(repo_root)

    entries: list[dict] = []
    if args.pull_url:
        token = os.environ.get(args.token_env, "").strip()
        if not token:
            parser.error(f"未在环境变量 {args.token_env} 中找到拉取凭据。")
        entries.extend(pull_from_http(args.pull_url, token))
    if args.from_dir:
        entries.extend(load_from_dir(args.from_dir))

    args.state_dir.mkdir(parents=True, exist_ok=True)
    conn = init_db(args.state_dir / "public-ballot.sqlite3")
    try:
        ingest_stats = ingest_submissions(conn, args.state_dir / "submissions.jsonl", entries, pool_by_id)
        summary = decode_and_summarize(conn, private_keys, pool_by_id)
    finally:
        conn.close()

    (args.state_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.state_dir / "summary.md").write_text(render_markdown(summary, ingest_stats), encoding="utf-8")
    print(json.dumps({"ingest": ingest_stats, "summary_counts": {
        "total_submissions": summary["total_submissions"],
        "unique_participants": summary["unique_participants"],
        "deduplicated_votes": summary["deduplicated_votes"],
        "by_batch": summary["by_batch"],
    }}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
