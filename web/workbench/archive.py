"""Read the historical archives without changing any evidence."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PI = ROOT / "piworkspace"

ARCHIVE_NOTES = {
    "R2-100": "百题对照。以课程基线和同学式提示比较表达差异；C、D 是后续候选。",
    "R2-ABL-10": "十题联合消融。A 同时删除「直接给结论」和「不要解释」，B 保留两句，其余提示相同。",
}


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def read_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines()
            if line.strip()]


def archives(received, extra_roots):
    result = {}
    for root, pattern in [(PI, "R2-*"), (received, "Pi-*"),
                          *((root, "R2-*") for root in extra_roots)]:
        for path in sorted(root.glob(pattern)):
            if all((path / name).is_file() for name in
                   ("manifest.json", "questions.jsonl", "records.jsonl")):
                result.setdefault(path.name, path)
    return result


def archive_data(path):
    prompts, manifest = archive_presets(path)
    return {
        "questions": read_lines(path / "questions.jsonl"),
        "records": read_lines(path / "records.jsonl"),
        "prompts": prompts,
        "manifest": manifest,
        "note": manifest.get("prompt_note", ARCHIVE_NOTES.get(path.name, "")),
    }


def archive_presets(path):
    # Historical runs retain the frozen text even if the working file changed.
    manifest = read_json(path / "manifest.json")
    presets = read_json(path / "prompts.json") if (path / "prompts.json").is_file() else {}
    return {**presets, **manifest["systems"]}, manifest
