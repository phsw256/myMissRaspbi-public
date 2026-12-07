"""Read judge output alongside its original question without altering the evidence."""
import json

from archive import ROOT, read_lines

RESEARCH = ROOT / "docs" / "research"
CALIBRATION = RESEARCH / "2026-12-06-ruozhibench-judge-calibration.jsonl"
RESULTS = RESEARCH / "2026-12-06-ruozhibench-qwen-judge-results.jsonl"
QUESTIONS = ROOT / "datasets/ruozhibench/v2/user-prompts-20261206T150400000000Z.json"


def calibration_results():
    samples = {sample["sample_id"]: sample for sample in read_lines(CALIBRATION)}
    questions = {q["id"]: q for q in json.loads(QUESTIONS.read_text(encoding="utf-8"))["questions"]}
    rows = read_lines(RESULTS)
    for row in rows:
        sample = samples[row["sample_id"]]
        q = questions[row["id"]]
        if (sample["question_id"] != q["id"] or sample["question_zh"] != q["question"]
                or sample["answer"] != row["answer"] or sample["expected_verdict"] != row["expected"]):
            raise ValueError(f"{row['sample_id']} 与归档的校准样例不一致")
        row.update(question=q["question"], eval=q["eval"], reference_reason=sample["rationale"])
    return rows


def imported_results(text, load_run):
    if not isinstance(text, str):
        raise ValueError("请选择裁判导出的 JSONL 文件。")
    rows, archives = [], {}
    calibration = None
    for line_number, line in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as error:
            raise ValueError(f"第 {line_number} 行不是有效 JSON。") from error
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not isinstance(row.get("run"), str) or row.get("status") not in ("pass", "fail", "error", "skipped")):
            raise ValueError(f"第 {line_number} 行缺少题号、运行编号或裁判状态。")
        rows.append(row)
        if isinstance(row.get("question"), str):
            continue
        run = row["run"]
        if run == "xingying-calibration":
            if calibration is None:
                calibration = {r["sample_id"]: r for r in calibration_results()}
            sample_id = row.get("sample_id")
            match = calibration.get(sample_id) if isinstance(sample_id, str) else None
            if match and all(row.get(k) == match[k] for k in ("id", "variant", "answer")):
                row.update(question=match["question"], eval=match["eval"], reference_reason=match["reference_reason"])
            continue
        if run not in archives:
            archive = load_run(run) or {}
            archives[run] = (archive.get("records", []), {q["id"]: q for q in archive.get("questions", [])})
        records, questions = archives[run]
        index = row.get("record")
        if type(index) is int and 1 <= index <= len(records):
            record = records[index - 1]
            q = questions.get(row["id"])
            if (q and record.get("id") == q["id"] and record.get("question") == q["question"]
                    and record.get("version") == row.get("variant") and record.get("answer") == row.get("answer")):
                row.update(question=q["question"], eval=q.get("eval"))
    if not rows:
        raise ValueError("文件中没有裁判记录。")
    return rows
