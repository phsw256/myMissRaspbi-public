"""Submit detached jobs and add verified Pi results to independent PC files."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
from threading import Lock

from archive import read_json, read_lines
from formats import json_lines, json_text, request_body
from pi import HOST, SSH, WINDOW

WORKER = Path(__file__).with_name("board_worker.py")
BOARD_ROOT = ".local/share/myMissRaspbi/runs"
TRANSFER = Lock()


def ssh(command, data=None):
    try:
        result = subprocess.run([*SSH, "-T", HOST, command], input=data or b"",
                                capture_output=True, timeout=30, creationflags=WINDOW)
    except subprocess.TimeoutExpired as error:
        raise ValueError("SSH 超时。可重连后再次取回同一批次。") from error
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip() or "SSH 连接或板端命令失败")
    return result.stdout


def prepare(path, manifest, inputs, pairs, port):
    job = {k: manifest[k] for k in ("systems", "suffix", "temperature", "max_tokens")}
    if "dataset" in manifest:
        job["dataset"] = manifest["dataset"]
    job.update(run=path.name, questions=inputs, pairs=pairs,
               endpoint=f"http://127.0.0.1:{port}/v1/chat/completions")
    payload = json_text(job).encode()
    (path / "board-job.json").write_bytes(payload)
    manifest["board_job_sha256"] = hashlib.sha256(payload).hexdigest()
    return payload


def remote_dir(path):
    if not re.fullmatch(r"run-\d{8}T\d{12}Z", path.name):
        raise ValueError("运行编号无效")
    return f"{BOARD_ROOT}/{path.name}"


def launch(path, payload):
    dest = remote_dir(path)
    # The shell receives only fixed paths and base64, never interpolated user text.
    digest = hashlib.sha256(payload).hexdigest()
    script = f"""set -eu
umask 077
mkdir -p {BOARD_ROOT}
exec 9>{BOARD_ROOT}/.submit.lock
flock -w 10 9
if [ -f {dest}/job.json ]; then
    echo '{digest}  {dest}/job.json' | sha256sum -c - >/dev/null
    if [ -e {dest}/records.jsonl ] || [ -e {dest}/started ]; then exit 0; fi
fi
mkdir -p {dest}
cd {dest}
"""
    for filename, contents in [("job.json", payload), ("worker.py", WORKER.read_bytes()),
                               ("completion.py", WORKER.with_name("completion.py").read_bytes())]:
        script += f"base64 -d >{filename}.tmp <<'DATA'\n{base64.b64encode(contents).decode()}\nDATA\nmv {filename}.tmp {filename}\n"
    script += """nohup python3 -B -u worker.py run >worker.log 2>&1 </dev/null 9>&- &
touch started
for dir in ../run-*; do
    [ "$dir" != "../${PWD##*/}" ] && [ -f "$dir/pc-archived" ] || continue
    [ -f "$dir/complete" ] || [ -f "$dir/stopped" ] || continue
    rm -f -- "$dir/records.jsonl" "$dir/complete" "$dir/stopped" "$dir/pc-archived" "$dir/job.json" "$dir/worker.py" "$dir/completion.py" "$dir/worker.log" "$dir/started"
    rmdir -- "$dir" || true
done
"""
    ssh("sh -s", script.encode())


def received(path):
    if (path / "received.jsonl").is_file():
        return read_lines(path / "received.jsonl")
    folder = path / "received"
    return [read_json(file) for file in sorted(folder.glob("*.json"))]


def publish_complete(path):
    dest = path / "received.jsonl"
    if dest.exists():
        return
    with tempfile.NamedTemporaryFile(dir=path, delete=False) as tmp:
        tmp.write(json_lines(received(path)).encode())
        tmp.flush()
        os.fsync(tmp.fileno())
    try:
        os.link(tmp.name, dest)
    except FileExistsError:
        pass
    finally:
        Path(tmp.name).unlink()


def stop(path):
    digest = hashlib.sha256((path / "board-job.json").read_bytes()).hexdigest()
    if digest != read_json(path / "manifest.json").get("board_job_sha256"):
        raise ValueError("PC 上的冻结任务与清单不一致")
    if not any((path / marker).exists() for marker in ("board-complete", "board-stopped")):
        ssh(f"cd {remote_dir(path)} && flock -w 10 ../.submit.lock python3 - {digest}",
            WORKER.with_name("board_stop.py").read_bytes())
    return recover(path)


def recover(path):
    with TRANSFER:
        manifest = read_json(path / "manifest.json")
        digest = manifest.get("board_job_sha256")
        if not digest:
            return {"added": 0, "message": "旧版由 PC 逐条发起请求，本批没有绑定板端归档。"}
        payload = (path / "board-job.json").read_bytes()
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError("PC 上的冻结任务与清单不一致")
        job = json.loads(payload)
        questions = {q["id"]: q["question"] for q in job["questions"]}
        folder = path / "received"
        folder.mkdir(exist_ok=True)
        offset = len(list(folder.glob("*.json")))
        added = 0
        stopped = (path / "board-stopped").exists()
        if stopped or (path / "board-complete").exists():
            publish_complete(path)
            if (path / "ack-pending").exists():
                dest = remote_dir(path)
                ssh(f"if [ -d {dest} ]; then cd {dest} && touch pc-archived; fi")
                (path / "ack-pending").unlink(missing_ok=True)
            return {"added": 0, "count": offset, "finished": True, "stopped": stopped,
                    "message": ("Pi 已停止。" if stopped else "") + f"PC 已保存 {offset} 条。"}
        while True:
            dest = remote_dir(path)
            command = (f"if [ ! -e {dest} ]; then printf '%s' '{{\"missing\":true}}'; "
                       f"else cd {dest} || exit 1; if [ -f stopped ]; then echo STOPPED; fi; "
                       f"python3 -B worker.py fetch {shlex.quote(digest)} {offset}; fi")
            response = ssh(command)
            stopped = response.startswith(b"STOPPED\n")
            batch = json.loads(response.removeprefix(b"STOPPED\n"))
            if batch.get("missing"):
                # No inference is issued by a retrieval request.
                (path / "board-unavailable").touch(exist_ok=True)
                return {"added": added, "count": offset, "finished": False, "unavailable": True,
                        "message": "Pi 上找不到该批次。PC 已有结果保留，可单独补跑缺项。"}
            if batch["offset"] != offset:
                raise ValueError("板端返回的进度不匹配")
            for row in batch["rows"]:
                if offset >= len(job["pairs"]):
                    raise ValueError("板端结果超出批次范围")
                qid, version = job["pairs"][offset]
                system, question = job["systems"][version], questions[qid]
                body = request_body(system, question, job["suffix"], max_tokens=job["max_tokens"])
                body["temperature"] = job["temperature"]
                if (row.get("board_index") != offset or row.get("phase") != "formal"
                        or (row.get("id"), row.get("version")) != (qid, version)
                        or row.get("system") != system or row.get("question") != question
                        or row.get("request") != body
                        or not (isinstance(row.get("answer"), str) or row.get("error"))):
                    raise ValueError("板端结果与冻结的题目、版本或请求不匹配")
                dest = folder / f"{offset:06d}.json"
                with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
                    tmp.write(json_text(row).encode())
                    tmp.flush()
                    os.fsync(tmp.fileno())
                try:
                    os.link(tmp.name, dest)  # Publish a complete row; never replace an existing one.
                except FileExistsError:
                    if read_json(dest) != row:
                        raise ValueError("同一序号已有不同记录，请核对来源")
                finally:
                    Path(tmp.name).unlink()
                offset += 1
                added += 1
            if len(batch["rows"]) < 100:
                break
        if batch.get("error") and not stopped:
            (path / "board-unavailable").touch(exist_ok=True)
            return {"added": added, "count": offset, "finished": False, "unavailable": True,
                    "message": f"已取回 {offset} 条，板端进程已中止，可另存补跑。{batch['error']}"}
        (path / "board-unavailable").unlink(missing_ok=True)
        finished = stopped or (batch["finished"] and offset == len(job["pairs"]))
        if finished:
            # Acknowledge only after all immutable PC rows are published. If the
            # acknowledgement reply is lost, the complete local set is sufficient.
            publish_complete(path)
            (path / "ack-pending").touch(exist_ok=True)
            (path / ("board-stopped" if stopped else "board-complete")).touch(exist_ok=True)
            ssh(f"cd {remote_dir(path)} && touch pc-archived")
            (path / "ack-pending").unlink(missing_ok=True)
        return {"added": added, "count": offset, "finished": finished, "stopped": stopped,
                "message": ("Pi 已停止。" if stopped else "") +
                           f"已回传 {offset}/{len(job['pairs'])} 条，本次新增 {added} 条。"}
