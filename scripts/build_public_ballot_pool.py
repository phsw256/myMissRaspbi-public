"""Build the anonymous public blind-ballot pool (diff-only real Pi pairs) for static hosting.

Strictly strips all A/B variant identities and system prompts so no secret key
ever enters the public static site.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path

BATCHES = [
    {
        "batch_id": "V2-BLANK-WARM",
        "ballot_path": "piworkspace/PUBLIC-V2-BLANK-WARM/ballot.jsonl",
        "questions_path": "piworkspace/PUBLIC-V2-BLANK-WARM/questions.jsonl",
        "batch_label": "树莓派真机实测 · 盲评池 A",
    },
    {
        "batch_id": "V2-NAME-CUTE",
        "ballot_path": "piworkspace/PUBLIC-V2-NAME-CUTE/ballot.jsonl",
        "questions_path": "piworkspace/PUBLIC-V2-NAME-CUTE/questions.jsonl",
        "batch_label": "树莓派真机实测 · 盲评池 B",
    },
]

FORBIDDEN_SUBSTRINGS = (
    "回答不超过 25 个字",
    "回答不超过25字",
    "你的名字是小树莓",
    "语气友善自然",
    "可爱风格",
    "聊进展时像同学",
    "直接给结论",
    "ballot-key",
)


def content_hash(pair_id: str, question: str, cand_1: str, cand_2: str) -> str:
    payload = json.dumps([pair_id, question, cand_1, cand_2], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def load_jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]


def build_pool(repo_root: Path, created_at: str | None = None) -> dict:
    items: list[dict] = []
    batch_stats: dict[str, dict] = {}

    for spec in BATCHES:
        bid = spec["batch_id"]
        ballots = load_jsonl(repo_root / spec["ballot_path"])
        questions = {q["id"]: q for q in load_jsonl(repo_root / spec["questions_path"])}
        kept = 0
        skipped_same = 0

        for row in ballots:
            qid = row["id"]
            left = row["left"]
            right = row["right"]
            if left == right:
                skipped_same += 1
                continue
            qmeta = questions.get(qid, {})
            pair_id = f"{bid}:{qid}"
            src = row.get("source") or {}
            items.append(
                {
                    "pair_id": pair_id,
                    "batch_id": bid,
                    "question_id": qid,
                    "scenario": qmeta.get("scenario", "未分类"),
                    "question": row["question"],
                    "cand_1": left,
                    "cand_2": right,
                    "source_label": src.get("label") or spec["batch_label"],
                    "source_kind": src.get("kind") or "model",
                    "content_sha256": content_hash(pair_id, row["question"], left, right),
                }
            )
            kept += 1

        batch_stats[bid] = {
            "total_source_pairs": len(ballots),
            "published_diff_pairs": kept,
            "skipped_identical_pairs": skipped_same,
        }

    pool = {
        "schema_version": "public-ballot-pool-v1",
        "generated_at": created_at or datetime.now(timezone.utc).isoformat(),
        "pool_note": "仅收录树莓派 4B（Qwen3-0.6B-Q4_K_M）真实运行归档中两条回答存在差异的配对；不含模拟题，不含系统提示词或 A/B 身份映射。",
        "total_pairs": len(items),
        "batches": batch_stats,
        "items": items,
    }

    serialized = json.dumps(pool, ensure_ascii=False, indent=2) + "\n"
    for forbidden in FORBIDDEN_SUBSTRINGS:
        if forbidden in serialized:
            raise AssertionError(f"Secret/prompt leakage detected in public pool: {forbidden!r}")
    return pool


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Build anonymous public blind-ballot pool JSON.")
    parser.add_argument(
        "--out",
        type=Path,
        default=repo_root / "site/public-ballot/data/public-pool.json",
    )
    parser.add_argument("--created-at", type=str, default="")
    args = parser.parse_args()

    pool = build_pool(repo_root, args.created_at or None)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(pool, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    digest = hashlib.sha256(args.out.read_bytes()).hexdigest()
    print(f"Built {args.out}: total_pairs={pool['total_pairs']}, batches={pool['batches']}, sha256={digest}")


if __name__ == "__main__":
    main()
