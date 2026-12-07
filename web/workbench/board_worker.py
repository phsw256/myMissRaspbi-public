"""Standalone worker copied alongside a frozen job on the Raspberry Pi."""
import hashlib
import json
import os
from pathlib import Path
import sys
from time import monotonic
from datetime import datetime, timezone
from urllib.request import ProxyHandler, Request, build_opener
from completion import decode_completion

ROOT = Path(__file__).resolve().parent


def now():
    return datetime.now(timezone.utc).isoformat()


def process(job):
    opener = build_opener(ProxyHandler({}))
    questions = {q["id"]: q["question"] for q in job["questions"]}
    with (ROOT / "records.jsonl").open("x", encoding="utf-8") as output:
        for index, (qid, version) in enumerate(job["pairs"]):
            if (ROOT / "stopped").exists():
                return
            question, system = questions[qid], job["systems"][version]
            body = {"messages": [{"role": "system", "content": system},
                                 {"role": "user", "content": question + job["suffix"]}],
                    "temperature": job["temperature"]}
            if job["max_tokens"] is not None:
                body["max_tokens"] = job["max_tokens"]
            row = {"phase": "formal", "id": qid, "version": version, "system": system,
                   "question": question, "request": body, "started_at": now(), "board_index": index}
            start = monotonic()
            try:
                request = Request(job["endpoint"], json.dumps(body).encode(),
                                  {"Content-Type": "application/json"})
                with opener.open(request, timeout=180) as response:
                    data = json.load(response)
                    row.update(decode_completion(data), http_status=response.status)
            except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
                row["error"] = str(error)
            row.update(ended_at=now(), seconds=monotonic()-start)
            output.write(json.dumps(row, ensure_ascii=False) + "\n")
            output.flush()
            os.fsync(output.fileno())
    (ROOT / "complete").touch()


def fetch(digest, offset):
    if hashlib.sha256((ROOT / "job.json").read_bytes()).hexdigest() != digest:
        raise ValueError("板端与 PC 任务指纹不一致")
    finished = (ROOT / "complete").is_file()
    rows = []
    records = ROOT / "records.jsonl"
    if records.exists():
        with records.open("rb") as stream:
            for index, line in enumerate(stream):
                if index >= offset and line.endswith(b"\n"):
                    rows.append(json.loads(line))
                    if len(rows) == 100:
                        break
    failed = ROOT / "worker-error.txt"
    print(json.dumps({"rows": rows, "finished": finished, "offset": offset,
                      "error": failed.read_text(encoding="utf-8") if failed.exists() else None}))


if __name__ == "__main__":
    if sys.argv[1] == "run":
        try:
            process(json.loads((ROOT / "job.json").read_bytes()))
        except Exception as error:
            (ROOT / "worker-error.txt").write_text(str(error), encoding="utf-8")
            raise
    elif sys.argv[1] == "fetch":
        fetch(sys.argv[2], int(sys.argv[3]))
