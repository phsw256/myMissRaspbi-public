"""Import a copied Pi run into the workbench's result library."""
import argparse
import hashlib
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from archive import ROOT, read_json, read_lines
from formats import json_text, prompt_group, question_set, questions, utc_now

DEFAULT_STATE = Path(__file__).resolve().parent / ".data"


def receive(source, state, question_file, group_file):
    if any(state.resolve().is_relative_to(root.resolve()) for root in (ROOT / "piworkspace", source)):
        raise ValueError("请选择历史归档之外的工作台数据目录。")
    manifest = read_json(source / "manifest.json")
    if hashlib.sha256(question_file.read_bytes()).hexdigest() != manifest["questions_sha256"]:
        raise ValueError("题集 SHA-256 与采集清单不符。")
    inputs = {item["id"]: item["question"] for item in questions(read_lines(question_file))}
    systems = manifest["systems"]
    prompt_group(systems)
    records = read_lines(source / "records.jsonl")
    formal = [row for row in records if row["phase"] == "formal"]
    if not formal:
        raise ValueError("缺少正式跑批记录。")
    for row in formal:
        if (row["id"] not in inputs or row["version"] not in systems
                or inputs[row["id"]] != row["question"] or systems[row["version"]] != row["system"]):
            raise ValueError(f"记录 {row['id']} / {row['version']} 与题集或系统提示不一致。")

    metadata = {}
    sidecar = question_file.with_suffix(".json")
    if sidecar.is_file():
        dataset = question_set(read_json(sidecar))
        if dataset.pop("questions") != questions(read_lines(question_file)):
            raise ValueError("题集 JSON 与已运行的 JSONL 内容不一致。")
        if "dataset" in manifest and dataset != {**manifest["dataset"], "schema_version": 2}:
            raise ValueError("题集来源与运行清单不一致。")
        metadata["dataset"] = dataset
    if group_file:
        group = prompt_group(read_json(group_file))
        if {item["id"]: item["system"] for item in group["candidates"]} != systems:
            raise ValueError("系统提示词组与冻结的运行清单不一致。")
        metadata["prompt_note"] = group["note"]
        metadata["candidate_notes"] = {item["id"]: item["note"] for item in group["candidates"]}

    target = state / "received"
    target.mkdir(parents=True, exist_ok=True)
    name = utc_now().strftime("Pi-%Y%m%dT%H%M%S%fZ")
    with TemporaryDirectory(dir=target) as temporary:
        staging = Path(temporary) / "run"
        staging.mkdir()
        shutil.copyfile(source / "records.jsonl", staging / "records.jsonl")
        shutil.copyfile(question_file, staging / "questions.jsonl")
        shutil.copyfile(source / "manifest.json", staging / "original-manifest.json")
        (staging / "manifest.json").write_text(json_text({**manifest, **metadata}), encoding="utf-8")
        staging.rename(target / name)
    return name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="已复制到 PC 的 Pi 运行目录")
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--questions", type=Path, help="实际传给采集脚本的题集 JSONL")
    parser.add_argument("--group", type=Path, help="下载包中的标准系统提示词组 JSON")
    args = parser.parse_args()
    try:
        print(receive(args.source, args.state_dir, args.questions or args.source / "questions.jsonl", args.group))
    except (OSError, KeyError, ValueError) as error:
        parser.exit(1, f"导入失败：{error}\n")


if __name__ == "__main__":
    main()
