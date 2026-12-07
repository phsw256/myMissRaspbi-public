"""Validate versioned workbench inputs and adapt legacy experiment files."""
from datetime import datetime, timezone
import io
import json
import re
import zipfile

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def json_text(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def json_lines(rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def utc_now():
    return datetime.now(timezone.utc)


def text_field(value, label, limit, *, required=True):
    if (not isinstance(value, str) or len(value) > limit
            or (required and not value.strip())):
        raise ValueError(f"{label}须为{'非空' if required else ''}文本，最多 {limit} 字符。")
    value.encode("utf-8")
    return value


def valid_id(value, label):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError(f"{label}须为 1–64 位字母、数字、下划线或连字符，以字母或数字开头。")
    return value


def prompt_group(data):
    if not isinstance(data, dict):
        raise ValueError("提示词组须为 JSON 对象。")
    if "schema_version" not in data and not isinstance(data.get("candidates"), list):
        data = {"note": "", "candidates": [{"id": key, "system": value} for key, value in data.items()]}
    if data.get("schema_version", 1) != 1:
        raise ValueError("提示词组格式版本须为 1。")
    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates or len(candidates) > 100:
        raise ValueError("每组须有 1–100 条系统提示。")
    seen, result = set(), []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            raise ValueError("每条系统提示须为对象。")
        key = valid_id(candidate.get("id"), "候选编号")
        if key in seen or key.casefold() == "all":
            raise ValueError(f"候选编号重复或为保留字 All（{key}）。")
        seen.add(key)
        result.append({
            "id": key,
            "system": text_field(candidate.get("system"), f"{key} 系统提示", 20000),
            "note": text_field(candidate.get("note", ""), f"{key} 说明", 2000, required=False),
        })
    return {"schema_version": 1, "note": text_field(data.get("note", ""), "组说明", 4000, required=False),
            "candidates": result}


def parse_uploaded(text):
    text = text.lstrip("\ufeff")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return [json.loads(line) for line in text.splitlines() if line.strip()]


def question_set(data):
    if isinstance(data, str):
        data = parse_uploaded(data)
    metadata = {}
    if isinstance(data, dict):
        if "questions" in data:
            if type(data.get("schema_version", 1)) is not int or data.get("schema_version", 1) not in (1, 2):
                raise ValueError("题集格式版本须为 1 或 2。")
            metadata = {k: v for k, v in data.items() if k not in ("schema_version", "questions")}
            for key in ("title", "note", "license"):
                if key in metadata:
                    text_field(metadata[key], key, 20000, required=False)
            if "split" in metadata and metadata["split"] not in ("train", "dev", "test", "holdout"):
                raise ValueError("split 须为 train、dev、test 或 holdout。")
            if "source" in metadata:
                if not isinstance(metadata["source"], dict):
                    raise ValueError("source 须为对象。")
                for key in ("url", "commit", "license", "citation"):
                    if key in metadata["source"]:
                        text_field(metadata["source"][key], key, 20000, required=False)
            data = data["questions"]
        else:
            data = [data]
    if not isinstance(data, list) or not data:
        raise ValueError("题集至少需要一道题。")
    seen, result = set(), []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError("每道题须为对象。")
        key = valid_id(item.get("id"), "题号")
        if key in seen:
            raise ValueError(f"题号重复（{key}）。")
        seen.add(key)
        if "tags" in item and (not isinstance(item["tags"], list) or
                               not all(isinstance(t, str) and t.strip() for t in item["tags"])):
            raise ValueError(f"{key} tags 须为非空字符串组成的数组。")
        if "meta" in item and not isinstance(item["meta"], dict):
            raise ValueError(f"{key} meta 须为对象。")
        if "eval" in item:
            spec = item["eval"]
            if not isinstance(spec, dict) or spec.get("type") not in ("exact", "mc", "regex", "rubric"):
                raise ValueError(f"{key} eval.type 须为 exact、mc、regex 或 rubric。")
            for field in ("expected", "analysis", "rubric"):
                if field in spec:
                    text_field(spec[field], f"{key} eval.{field}", 20000)
            if spec["type"] == "rubric":
                if not (spec.get("analysis") or spec.get("rubric")):
                    raise ValueError(f"{key} 需要 rubric 或 analysis。")
            elif "expected" not in spec:
                raise ValueError(f"{key} 缺少 eval.expected。")
            elif spec["type"] == "regex":
                try:
                    re.compile(spec["expected"])
                except re.error as error:
                    raise ValueError(f"{key} 正则表达式无效：{error}") from error
        result.append({
            **item,
            "id": key,
            "scenario": text_field(item.get("scenario", ""), f"{key} 场景", 200, required=False),
            "purpose": text_field(item.get("purpose", ""), f"{key} 目的", 2000, required=False),
            "note": text_field(item.get("note", ""), f"{key} 说明", 2000, required=False),
            "question": text_field(item.get("question"), f"{key} 用户提示", 20000),
        })
    return {**metadata, "schema_version": 2, "questions": result}


def questions(data):
    return question_set(data)["questions"]


def token_limit(value):
    if value is not None and (type(value) is not int or value < 1):
        raise ValueError("max_tokens 须为正整数或 null。")
    return value


def request_body(system, question, suffix, model="", max_tokens=None):
    body = {"messages": [{"role": "system", "content": system},
                         {"role": "user", "content": question + suffix}],
            "temperature": 0}
    if token_limit(max_tokens) is not None:
        body["max_tokens"] = max_tokens
    if model:
        body["model"] = model
    return body


def board_bundle(group, inputs, metadata=None, max_tokens=None):
    """Prepare the inputs expected by the existing Pi run_batch.py CLI."""
    created = utc_now()
    stamp = created.strftime("%Y%m%dT%H%M%S%fZ")
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"system-prompts-{stamp}-legacy.json", json_text({
            item["id"]: item["system"] for item in group["candidates"]
        }))
        archive.writestr(f"system-prompts-{stamp}.json",
                         json_text({"created_at": created.isoformat(), **group}))
        archive.writestr(f"user-prompts-{stamp}.jsonl", json_lines(inputs))
        archive.writestr(f"user-prompts-{stamp}.json", json_text({**(metadata or {}), "schema_version": 2,
                                                                  "questions": inputs}))
        archive.writestr("decode.json", json_text({"max_tokens": token_limit(max_tokens)}))
    return data.getvalue()
