"""Build the private PC review catalog from recorded R2 inference attempts."""
from hashlib import sha256
import json
import re

from archive import PI, ROOT, read_lines
from formats import utc_now

CATALOG = "review-catalog"
# Frozen identity from docs/2026-12-01-R2-results.md. Early HTTP records
# only reported this path. Never derive stable review IDs from the current list of runs.
R2_MODEL = "/home/phsw/models/Qwen3-0.6B-Q4_K_M.gguf"
R2_SHA = "ac2d97712095a558e31573f62f466a3f9d93990898b0ec79d7c974c1780d524a"


def identity(*parts):
    encoded = json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def legacy_trials():
    """trial1 predates manifests. Its runner and results report freeze these values."""
    path = PI / "R2/results/trial1.jsonl"
    if not path.is_file():
        return
    design = (ROOT / "docs/2026-12-01-R2-questions.md").read_text(encoding="utf-8-sig")
    questions = [{"id": key, "question": text, "purpose": purpose}
                 for key, text, purpose in re.findall(r"^\| ([DH]\d+) \| (.+?) \| (.+?) \|$", design, re.M)]
    manifest = {"suffix": " /no_think", "model_path": R2_MODEL, "model_sha256": R2_SHA}
    yield "R2/trial1", {"questions": questions, "manifest": manifest, "records": read_lines(path)}


def prompts(row, manifest):
    messages = row.get("request", {}).get("messages")
    if messages is None:
        system = row["system"] if "system" in row else manifest["systems"][row["version"]]
        return system, row["question"] + manifest["suffix"]
    if [m["role"] for m in messages] != ["system", "user"]:
        raise ValueError("当前总题集支持单轮 system/user 推理。")
    return messages[0]["content"], messages[1]["content"]


def build_catalog(batches, reviews_for):
    items = {}
    datasets = {}
    counts = dict(batches=0, attempts=0, successful=0, failed=0, warmups=0)
    for run, batch in batches:
        counts["batches"] += 1
        manifest = batch["manifest"]
        if manifest.get("dataset"):
            datasets[run] = manifest["dataset"]
        descriptions = {q["id"]: q for q in batch["questions"]}
        reviews = {(r["question"], r["variant"]): r for r in reviews_for(run)}
        for index, row in enumerate(batch["records"], 1):
            if row["phase"] == "warmup":
                counts["warmups"] += 1
                continue
            key, variant = row["id"], row["version"]
            if key not in descriptions or row["phase"] not in ("formal", "D", "H"):
                raise ValueError(f"{run} 第 {index} 条记录的题号或阶段无法识别。")
            system, user = prompts(row, manifest)
            qid = identity(system, user)
            item = items.setdefault(qid, {"id": qid, "system": system, "user": user,
                                          "answers": {}, "sources": []})
            source = {"run": run, "record": index, "question_id": key, "variant": variant,
                      "description": descriptions[key], "group_note": batch.get("note", ""),
                      "candidate_note": manifest.get("candidate_notes", {}).get(variant, "")}
            item["sources"].append(source)
            if row.get("reasoning_content"):
                source["reasoning_content"] = row["reasoning_content"]
            counts["attempts"] += 1
            answer = row.get("answer")
            if row.get("error") or not isinstance(answer, str) or not answer.strip():
                counts["failed"] += 1
                source["error"] = row.get("error") or (
                    "输出达到 token 上限，尚无最终回答" if row.get("finish") == "length" else "缺少有效回答")
                continue
            counts["successful"] += 1
            model = row.get("response_model") or manifest.get("model_path")
            if not model or model == "端点默认模型":
                model = f"未标识模型（{run}）"
            digest = manifest.get("model_sha256") if model == manifest.get("model_path") else None
            model_key = digest or (R2_SHA if model == R2_MODEL else model)
            kind = "mock" if manifest.get("target") == "mock" else "model"
            aid = identity(kind, model_key, answer)
            item["answers"].setdefault(aid, {"id": aid, "model": model, "answer": answer})
            source.update(answer_id=aid, model=model, model_sha256=digest)
            # The original editor attached its review to the first successful record.
            review = reviews.pop((key, variant), None)
            if review:
                source["review"] = review
        if reviews:
            raise ValueError(f"{run} 有无法匹配到成功回答的明评，请核对原批次。")
    for item in items.values():
        item["answers"] = list(item["answers"].values())
    counts.update(questions=len(items), answers=sum(len(item["answers"]) for item in items.values()))
    return {"schema_version": 1, "updated_at": utc_now().isoformat(),
            "counts": counts, "datasets": datasets, "questions": list(items.values())}
