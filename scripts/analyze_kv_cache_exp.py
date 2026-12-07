"""Analyze Pi KV cache reuse & precision benchmark results."""
from __future__ import annotations

import argparse
from difflib import SequenceMatcher
import json
from pathlib import Path
import statistics


def norm_text(s: str) -> str:
    return "".join(s.split())


def is_likely_corrupted(s: str) -> bool:
    t = s.strip()
    if not t:
        return True
    # Detect non-CJK/non-ASCII garbled scripts (e.g. Thai, Cyrillic, Arabic) or tiny 1-char junk
    for ch in t:
        code = ord(ch)
        if 0x0E00 <= code <= 0x0E7F or 0x0400 <= code <= 0x04FF or 0x0600 <= code <= 0x06FF:
            return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Summarize Pi KV cache experiment outputs.")
    parser.add_argument("--exp-dir", type=Path, required=True)
    args = parser.parse_args()

    records = [
        json.loads(l)
        for l in (args.exp_dir / "records.jsonl").read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]
    storage = [
        json.loads(l)
        for l in (args.exp_dir / "storage_metrics.jsonl").read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]
    probes = [
        json.loads(l)
        for l in (args.exp_dir / "long_prompt_probe.jsonl").read_text(encoding="utf-8").splitlines()
        if l.strip()
    ]

    by_cond: dict[str, list[dict]] = {}
    for r in records:
        by_cond.setdefault(r["condition"], []).append(r)

    baseline = {(r["prompt_id"], r["question_id"]): r for r in by_cond["nocache_f16"]}
    cond_order = list(by_cond.keys())

    summary = {"conditions": {}, "storage_by_condition": {}, "long_prompt_probes": probes, "diffs": {}}

    for s in storage:
        c = s["condition"]
        if s.get("event") == "condition_summary":
            summary["storage_by_condition"].setdefault(c, {})["summary"] = s
        else:
            summary["storage_by_condition"].setdefault(c, {}).setdefault("prompts", []).append(s)

    for c in cond_order:
        rows = by_cond[c]
        exact = 0
        norm_eq = 0
        sims = []
        corrupted = 0
        truncated = 0
        errors = 0
        cached_list = []
        prompt_ms_list = []
        pred_ms_list = []
        wall_list = []
        diffs = []

        for r in rows:
            b = baseline[(r["prompt_id"], r["question_id"])]
            ans = r.get("answer") or ""
            bans = b.get("answer") or ""
            if r.get("error"):
                errors += 1
            if r.get("finish_reason") == "length":
                truncated += 1
            if is_likely_corrupted(ans):
                corrupted += 1
            if ans == bans:
                exact += 1
            if norm_text(ans) == norm_text(bans):
                norm_eq += 1
            sim = SequenceMatcher(None, bans, ans).ratio()
            sims.append(sim)
            if ans != bans:
                diffs.append(
                    {
                        "prompt_id": r["prompt_id"],
                        "question_id": r["question_id"],
                        "scenario": r["scenario"],
                        "reuse_mode": r["reuse_mode"],
                        "baseline": bans,
                        "candidate": ans,
                        "sim": round(sim, 3),
                        "finish": r.get("finish_reason"),
                    }
                )
            u = r.get("usage") or {}
            cached_list.append((u.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
            tm = r.get("timings") or {}
            if "prompt_ms" in tm:
                prompt_ms_list.append(tm["prompt_ms"])
            if "predicted_ms" in tm:
                pred_ms_list.append(tm["predicted_ms"])
            wall_list.append(r["wall_seconds"])

        summary["conditions"][c] = {
            "count": len(rows),
            "errors": errors,
            "truncated_length": truncated,
            "corrupted_script_or_empty": corrupted,
            "exact_match_vs_nocache_f16": exact,
            "norm_match_vs_nocache_f16": norm_eq,
            "mean_char_similarity": round(statistics.mean(sims), 4),
            "median_char_similarity": round(statistics.median(sims), 4),
            "mean_cached_tokens": round(statistics.mean(cached_list), 2),
            "median_prompt_ms": round(statistics.median(prompt_ms_list), 2) if prompt_ms_list else None,
            "mean_prompt_ms": round(statistics.mean(prompt_ms_list), 2) if prompt_ms_list else None,
            "median_pred_ms": round(statistics.median(pred_ms_list), 2) if pred_ms_list else None,
            "median_wall_s": round(statistics.median(wall_list), 3),
            "mean_wall_s": round(statistics.mean(wall_list), 3),
        }
        summary["diffs"][c] = diffs

    out_json = args.exp_dir / "analysis_summary.json"
    out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("=== CONDITION SUMMARY ===")
    for c, st in summary["conditions"].items():
        mem = summary["storage_by_condition"].get(c, {}).get("summary", {}).get("mem_after_kb", {})
        print(
            f"{c:15s} | exact={st['exact_match_vs_nocache_f16']:2d}/{st['count']} "
            f"| sim={st['mean_char_similarity']:.3f} | corrupt={st['corrupted_script_or_empty']:2d} "
            f"| trunc={st['truncated_length']:2d} | cached={st['mean_cached_tokens']:4.1f} "
            f"| prompt_ms_med={st['median_prompt_ms']:6.1f} | wall_med={st['median_wall_s']:.2f}s "
            f"| VmRSS={mem.get('VmRSS_kB', 0)/1024:.1f}MiB"
        )
    print("\n=== LONG PROMPT PROBES ===")
    for p in probes:
        c = p["condition"]
        pid = p["probe_id"]
        if c == "nocache_f16":
            tm = p.get("cold_timings") or {}
            print(f"{c:15s} | {pid} | cold_tok={tm.get('prompt_n')} | cold_prompt_ms={tm.get('prompt_ms'):.1f} | ans={p['cold_answer'][:40]!r}")
        else:
            tm = p.get("hit_timings") or {}
            sv = (p.get("save_resp") or {}).get("timings", {})
            rs = (p.get("restore_resp") or {}).get("timings", {})
            print(
                f"{c:15s} | {pid} | pref_tok={p.get('prefix_tokens')} | disk={p.get('disk_bytes')/1024/1024:.2f}MiB "
                f"| save={sv.get('save_ms'):.1f}ms | restore={rs.get('restore_ms'):.1f}ms "
                f"| hit_cache={tm.get('cache_n')} hit_prompt_ms={tm.get('prompt_ms'):.1f} | ans={p['hit_answer'][:40]!r}"
            )


if __name__ == "__main__":
    main()
