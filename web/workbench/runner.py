"""PC-side inference adapter for an existing OpenAI-compatible loopback endpoint."""
import json
from threading import Lock, Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from formats import json_lines, json_text, request_body, token_limit, utc_now
import board_runs
from archive import archive_data, read_json
from completion import decode_completion

def mock_infer(body):
    question = body["messages"][1]["content"].removesuffix(" /no_think")
    return {"answer": "模拟回执：" + question[:24], "finish": "stop",
            "response_model": "workbench-mock"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def validate_endpoint(endpoint):
    url = urlsplit(endpoint)
    if (url.scheme not in ("http", "https") or url.hostname not in ("127.0.0.1", "::1")
            or url.username or url.password or url.query or url.fragment
            or not url.path.rstrip("/").endswith("/v1/chat/completions")):
        raise ValueError("端点须为本机回环上的完整 /v1/chat/completions 地址。")
    return endpoint


def infer(endpoint, key, body):
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    request = Request(endpoint, json.dumps(body, ensure_ascii=False).encode(), headers)
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=180) as response:
        payload = json.load(response)
        return {**decode_completion(payload), "http_status": response.status}


def atomic_text(path, contents):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(contents, encoding="utf-8")
    temporary.replace(path)


class Runner:
    def __init__(self, root, endpoint, model, key):
        self.root = root
        self.endpoint = endpoint
        self.model = model
        self.key = key
        self.lock = Lock()
        self.active = None

    def start(self, group, inputs, suffix, target=None, pi_endpoint=None, pi_model=None,
              *, pairs=None, retry_of=None, port=8080, metadata=None, max_tokens=None):
        target = target or ("endpoint" if self.endpoint else "pi")
        if target == "mock":
            model, request_model, execute = "workbench-mock", "", mock_infer
        elif target == "pi" and pi_endpoint:
            model, request_model = pi_model, ""
            execute = lambda body: infer(pi_endpoint, None, body)
        elif target == "endpoint" and self.endpoint:
            model = request_model = self.model
            execute = lambda body: infer(self.endpoint, self.key, body)
        else:
            raise ValueError("所选推理目标尚未连接或配置。")
        token_limit(max_tokens)
        with self.lock:
            if self.active is not None:
                raise ValueError("已有一批正在运行，请在结果页查看进度。")
            if target == "pi" and any(not (p / "board-complete").exists() and not (p / "board-stopped").exists()
                    for p in self.root.glob("run-*") if (p / "board-job.json").exists()
                    and not (p / "board-unavailable").exists()):
                raise ValueError("还有板端批次未完成回传。请在该批次点击「重连并取回」。")
            created = utc_now()
            stamp = created.strftime("%Y%m%dT%H%M%S%fZ")
            path = self.root / f"run-{stamp}"
            path.mkdir(parents=True)
            manifest = {
                "created_at": created.isoformat(),
                "origin": "workbench",
                "model_path": model or "端点默认模型",
                "target": target,
                "systems": {item["id"]: item["system"] for item in group["candidates"]},
                "prompt_note": group["note"],
                "candidate_notes": {item["id"]: item["note"] for item in group["candidates"]},
                "temperature": 0, "max_tokens": max_tokens, "suffix": suffix,
                "dataset": metadata or {"schema_version": 2},
                "total": len(group["candidates"]) * len(inputs),
            }
            if target == "pi":
                if pairs is None:
                    versions = list(manifest["systems"])
                    pairs = []
                    for index, item in enumerate(inputs):
                        offset = index % len(versions)
                        pairs.extend([item["id"], version]
                                     for version in versions[offset:] + versions[:offset])
                if retry_of:
                    manifest["retry_of"] = retry_of
                manifest["total"] = len(pairs)
                payload = board_runs.prepare(path, manifest, inputs, pairs, port)
            (path / "questions.jsonl").write_text(json_lines(inputs), encoding="utf-8")
            (path / f"system-prompts-{stamp}.json").write_text(
                json_text({"created_at": created.isoformat(), **group}), encoding="utf-8")
            (path / "records.jsonl").touch()
            (path / "manifest.json").write_text(json_text(manifest), encoding="utf-8")
            self.active = path
            if target == "pi":
                Thread(target=self.board_run, args=(path, payload), daemon=True).start()
            else:
                Thread(target=self.run, args=(path, group, inputs, suffix, request_model, execute,
                                              manifest["max_tokens"]), daemon=True).start()
            return path.name

    def board_run(self, path, payload):
        try:
            board_runs.launch(path, payload)
            while True:
                result = board_runs.recover(path)
                if result["finished"] or result.get("unavailable"):
                    break
                sleep(2)
        except (ValueError, OSError) as error:
            atomic_text(path / "transfer-error.txt", str(error))
        finally:
            with self.lock:
                if self.active == path:
                    self.active = None

    def retry_missing(self, path, pi):
        data = self.snapshot(path, archive_data)
        manifest = data["manifest"]
        if manifest.get("target") != "pi" or data["state"] not in ("complete", "interrupted", "stopped"):
            raise ValueError("请选择已结束的真实 Pi 批次；板端执行中或待回传时请先取回。")
        for child in self.archives().values():
            if read_json(child / "manifest.json").get("retry_of") == path.name:
                return child.name
        systems = manifest["systems"]
        expected = (read_json(path / "board-job.json")["pairs"] if "board_job_sha256" in manifest
                    else [[q["id"], v] for q in data["questions"] for v in systems])
        success = {(r["id"], r["version"]) for r in data["records"]
                   if r.get("phase") == "formal" and not r.get("error")
                   and isinstance(r.get("answer"), str) and r["answer"].strip()}
        missing = [pair for pair in expected if tuple(pair) not in success]
        if not missing:
            raise ValueError("此批次没有缺项。")
        if manifest["temperature"] != 0 or manifest["model_path"] != pi.model:
            raise ValueError("当前模型或推理参数与原批不一致。")
        candidates = [{"id": v, "system": s, "note": manifest.get("candidate_notes", {}).get(v, "")}
                      for v, s in systems.items()]
        ids = {qid for qid, version in missing}
        inputs = [q for q in data["questions"] if q["id"] in ids]
        return self.start({"note": manifest.get("prompt_note", ""), "candidates": candidates},
                          inputs, manifest["suffix"], "pi", pi.connect(), pi.model,
                          pairs=missing, retry_of=path.name, port=pi.port,
                          max_tokens=manifest["max_tokens"], metadata=manifest.get("dataset"))

    def stop(self, path):
        if (path / "board-job.json").exists():
            receipt = board_runs.stop(path)
            if receipt["finished"]:
                with self.lock:
                    if self.active == path:
                        self.active = None
            return receipt
        with self.lock:
            if self.active != path:
                raise ValueError("这批本机请求已结束。")
            (path / "stop-requested").touch()
        return {"message": "已请求停止，当前请求结束后停止发题。"}

    def run(self, path, group, inputs, suffix, model, execute, max_tokens):
        try:
            variants = group["candidates"]
            for index, item in enumerate(inputs):
                offset = index % len(variants)
                for candidate in variants[offset:] + variants[:offset]:
                    if (path / "stop-requested").exists():
                        (path / "stopped").touch()
                        return
                    self.record(path, item, candidate, suffix, model, execute, max_tokens)
            atomic_text(path / "complete.json", json_text({"ended_at": utc_now().isoformat()}))
        finally:
            with self.lock:
                self.active = None

    def record(self, path, item, candidate, suffix, model, execute, max_tokens):
        body = request_body(candidate["system"], item["question"], suffix, model, max_tokens)
        row = {"phase": "formal", "id": item["id"], "question": item["question"],
               "version": candidate["id"], "system": candidate["system"], "request": body,
               "started_at": utc_now().isoformat()}
        started = monotonic()
        try:
            row.update(execute(body))
        except HTTPError as error:
            row.update(http_status=error.code, error=f"模型端点返回 HTTP {error.code}")
            error.close()
        except (URLError, OSError, ValueError, KeyError, IndexError, TypeError) as error:
            row["error"] = str(error)
        row.update(seconds=monotonic() - started, ended_at=utc_now().isoformat())
        with self.lock, (path / "records.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json_lines([row]))

    def archives(self):
        with self.lock:
            return {p.name: p for p in sorted(self.root.glob("run-*"), reverse=True)
                    if (p / "manifest.json").is_file()}

    def snapshot(self, path, read):
        with self.lock:
            data = read(path)
            if data["manifest"].get("board_job_sha256"):
                data["records"].extend(board_runs.received(path))
                data["state"] = ("complete" if (path / "board-complete").exists() else
                                 "stopped" if (path / "board-stopped").exists() else
                                 "interrupted" if (path / "board-unavailable").exists() else
                                 "running" if self.active == path else "awaiting_transfer")
                if data["state"] == "awaiting_transfer" and (path / "transfer-error.txt").exists():
                    data["transfer_error"] = (path / "transfer-error.txt").read_text(encoding="utf-8")
                return data
            data["state"] = ("stopped" if (path / "stopped").exists() else
                             "stopping" if self.active == path and (path / "stop-requested").exists() else
                             "running" if self.active == path else
                             "complete" if (path / "complete.json").is_file() else "interrupted")
            return data
