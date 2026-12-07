"""Start the PC workbench and the existing anonymous ballot together."""
import argparse
from contextlib import ExitStack
import errno
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from threading import Lock, Thread
from urllib.parse import urlsplit

from archive import ARCHIVE_NOTES, ROOT, archive_data, archive_presets, archives, read_json, read_lines
from formats import board_bundle, json_lines, json_text, parse_uploaded, prompt_group, question_set, token_limit, utc_now
from runner import Runner, atomic_text, validate_endpoint
from pi import Pi
import board_runs
from reviews import Reviews
from catalog import CATALOG, build_catalog, legacy_trials
from judge_reports import calibration_results, imported_results

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))
from serve_r2_ballot import make_server
from r2_question_source import file_questions

FILES = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/reviews.js": ("reviews.js", "text/javascript"),
    "/catalog.js": ("catalog.js", "text/javascript"),
    "/design.js": ("design.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/judge-review": ("judge-review.html", "text/html"),
    "/judge-review.js": ("judge-review.js", "text/javascript"),
}
STAMP = r"\d{8}T\d{12}Z"
LIBRARY = {"prompts": "system-prompts", "questions": "user-prompts"}
MAX_BODY = 4 * 1024 * 1024
DATASET_BODY = 32 * 1024 * 1024


def dataset_entry(name, dataset):
    metadata = {k: v for k, v in dataset.items() if k != "questions"}
    return {"id": name, "label": dataset.get("title") or name,
            "value": dataset["questions"], "metadata": metadata}


def library_files(path, kind):
    prefix = LIBRARY[kind]
    return {p.name: p for p in sorted(path.glob(prefix + "-*.json"), reverse=True)
            if re.fullmatch(f"{prefix}-{STAMP}\\.json", p.name)}


class Workbench(ThreadingHTTPServer):
    def __init__(self, port, state, ballot_url, runner, archive_roots):
        super().__init__(("127.0.0.1", port), Handler)
        self.state = state
        self.ballot_url = ballot_url
        self.runner = runner
        self.pi = Pi()
        self.archive_roots = archive_roots
        self.reviews = Reviews(state / "admin-reviews.sqlite3")
        self.catalog_path = state / "review-catalog.json"
        self.catalog_lock = Lock()

    def refresh_catalog(self):
        with self.catalog_lock:
            batches = list(legacy_trials())
            batches.extend((key, archive_data(path)) for key, path in self.historical().items())
            batches.extend((key, self.runner.snapshot(path, archive_data))
                           for key, path in sorted(self.runner.archives().items()))
            result = build_catalog(batches, self.reviews.for_run)
            atomic_text(self.catalog_path, json_text(result))
            return result["counts"]

    def run_data(self, key):
        if key == CATALOG:
            if self.catalog_path.is_file():
                return read_json(self.catalog_path)
            return {"questions": [], "counts": {}, "updated_at": None}
        local = self.runner.archives()
        if key in local:
            return self.runner.snapshot(local[key], archive_data)
        historical = self.historical()
        if key in historical:
            return archive_data(historical[key])
        return None

    def library(self, kind):
        assets = {**self.historical(), **self.runner.archives()}
        if kind == "questions":
            entries = [dataset_entry(name, question_set({**read_json(path / "manifest.json").get("dataset", {}),
                                                         "questions": read_lines(path / "questions.jsonl")}))
                       for name, path in assets.items()]
            for path in sorted((ROOT / "datasets/ruozhibench/v2").glob("user-prompts-*.json")):
                entries.append(dataset_entry("ruozhibench/" + path.name, question_set(read_json(path))))
        else:
            entries = []
            for name, path in assets.items():
                prompts, manifest = archive_presets(path)
                group = prompt_group(prompts)
                group["note"] = manifest.get("prompt_note", ARCHIVE_NOTES.get(name, ""))
                for item in group["candidates"]:
                    item["note"] = manifest.get("candidate_notes", {}).get(item["id"], "")
                entries.append({"id": name, "label": f"{name} · 已运行预设", "value": group})
        for name, path in library_files(self.state / "library", kind).items():
            raw = read_json(path)
            entries.append({"id": name, "label": name, "value": prompt_group(raw)} if kind == "prompts"
                           else dataset_entry(name, question_set(raw)))
        return entries

    def historical(self):
        return archives(self.state / "received", self.archive_roots)

    def save(self, kind, value):
        now = utc_now()
        name = f"{LIBRARY[kind]}-{now.strftime('%Y%m%dT%H%M%S%fZ')}.json"
        folder = self.state / "library"
        folder.mkdir(exist_ok=True)
        data = {"created_at": now.isoformat()}
        if kind == "prompts":
            data.update(value)
        else:
            data = {**value, "created_at": now.isoformat()}
        atomic_text(folder / name, json_text(data))
        return name


class Handler(BaseHTTPRequestHandler):
    def send(self, status, data, content_type="application/json; charset=utf-8", filename=None):
        body = data if isinstance(data, bytes) else json_text(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def same_host(self):
        return self.headers.get("Host") in (
            f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}",
        )

    def do_GET(self):
        if not self.same_host():
            self.send(403, {"error": "请通过工作台的本机地址访问。"})
            return
        try:
            self.get(urlsplit(self.path).path)
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            self.send(500, {"error": f"无法读取工作台数据：{error}"})

    def get(self, route):
        server = self.server
        if route in FILES:
            file, kind = FILES[route]
            return self.send(200, (HERE / file).read_bytes(), kind + "; charset=utf-8")
        if route == "/api/config":
            return self.send(200, {"ballotUrl": server.ballot_url, "canRun": bool(server.runner.endpoint),
                                   "defaultTarget": "endpoint" if server.runner.endpoint else "pi"})
        if route == "/api/pi":
            return self.send(200, server.pi.link_status())
        if route == "/api/library":
            return self.send(200, {kind: server.library(kind) for kind in LIBRARY})
        if route == "/api/judge-report":
            return self.send(200, calibration_results())
        if route == "/api/runs":
            return self.send(200, list(reversed(server.historical())) + list(server.runner.archives()))
        if route.startswith("/api/runs/"):
            key = route.removeprefix("/api/runs/")
            data = server.run_data(key)
            if data is not None:
                data["reviews"] = server.reviews.for_run(key)
                return self.send(200, data)
        self.send(404, {"error": "没有此页面或数据。"})

    def do_POST(self):
        route = urlsplit(self.path).path
        if not self.same_host() or self.headers.get("Origin") != "http://" + self.headers.get("Host", ""):
            return self.send(403, {"error": "请从工作台页面提交。"})
        try:
            length = int(self.headers.get("Content-Length", 0))
            limit = DATASET_BODY if route in ("/api/questions", "/api/parse-questions", "/api/runs", "/api/judge-report",
                                              "/api/board-bundle") else MAX_BODY
            if not 0 < length <= limit or self.headers.get_content_type() != "application/json":
                raise ValueError(f"须提交不超过 {limit // 1048576} MiB 的 JSON。")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("须提交 JSON 对象。")
            self.post(route, data)
        except (ValueError, OSError) as error:
            self.send(400, {"error": str(error)})
        except sqlite3.Error:
            self.send(503, {"error": "明评暂时无法保存，请重试。"})

    def post(self, route, data):
        server = self.server
        if route == "/api/judge-report":
            return self.send(200, imported_results(data.get("file"), server.run_data))
        if route == "/api/refresh-catalog":
            return self.send(200, server.refresh_catalog())
        if route == "/api/pi":
            server.pi.connect()
            return self.send(200, server.pi.status())
        if route == "/api/stop":
            key = data.get("run")
            path = server.runner.archives().get(key) if isinstance(key, str) else None
            if path is None:
                raise ValueError("请选择工作台批次。")
            return self.send(200, server.runner.stop(path))
        if route in ("/api/recover", "/api/retry"):
            key = data.get("run")
            path = server.runner.archives().get(key) if isinstance(key, str) else None
            if path is None or read_json(path / "manifest.json").get("target") != "pi":
                raise ValueError("请选择一批工作台真实 Pi 推理。")
            if route == "/api/retry":
                return self.send(200, {"id": server.runner.retry_missing(path, server.pi)})
            # Records are retrieved over SSH even if llama-server has stopped.
            result = board_runs.recover(path)
            try:
                server.pi.connect()
            except ValueError as error:
                result["message"] += " 模型重连失败：" + str(error)
            return self.send(200, result)
        if route == "/api/reviews":
            run, question, variant = (data.get(key) for key in ("run", "question", "variant"))
            if any(not isinstance(value, str) or not value for value in (run, question, variant)):
                raise ValueError("缺少运行编号、题号或候选编号。")
            archive = server.run_data(run)
            if run == CATALOG:
                available = any(q["id"] == question and any(a["id"] == variant for a in q["answers"])
                                for q in archive["questions"])
            else:
                available = archive is not None and any(
                    row.get("phase") == "formal" and row.get("id") == question
                    and row.get("version") == variant and not row.get("error")
                    and isinstance(row.get("answer"), str) and row["answer"].strip()
                    for row in archive["records"]
                )
            if not available:
                return self.send(404, {"error": "此候选暂无可评价的回答。"})
            server.reviews.save(run, question, variant, data.get("changes"))
            return self.send(200, {"ok": True})
        if route == "/api/prompts":
            value = prompt_group(data)
            name = server.save("prompts", value)
            return self.send(201, {"id": name, "label": name, "value": value})
        if route == "/api/questions":
            value = question_set(data if isinstance(data.get("questions"), list) else data.get("questions"))
            name = server.save("questions", value)
            return self.send(201, dataset_entry(name, value))
        if route == "/api/parse-questions":
            dataset = question_set(data.get("questions"))
            return self.send(200, dataset if data.get("include_metadata") else dataset["questions"])
        if route == "/api/parse-prompts":
            if not isinstance(data.get("file"), str):
                raise ValueError("请选择系统提示词 JSON 文件。")
            return self.send(200, prompt_group(parse_uploaded(data["file"])))
        if route in ("/api/runs", "/api/board-bundle"):
            group = prompt_group(data.get("group"))
            dataset = question_set(data.get("questions"))
            inputs = dataset.pop("questions")
            budget = token_limit(data.get("max_tokens"))
            if route == "/api/board-bundle":
                return self.send(200, board_bundle(group, inputs, dataset, budget), "application/zip", "pi-inference.zip")
            suffix = " /no_think" if data.get("no_think") is True else ""
            target = data.get("target", "endpoint" if server.runner.endpoint else "pi")
            if target not in ("pi", "mock", "endpoint"):
                raise ValueError("未知推理目标。")
            endpoint = server.pi.connect() if target == "pi" else None
            return self.send(202, {"id": server.runner.start(
                group, inputs, suffix, target, endpoint, server.pi.model, port=server.pi.port,
                metadata=dataset, max_tokens=budget)})
        self.send(404, {"error": "没有此操作。"})


def launch_ballot(stack, state, port, directories):
    bank = state / "archive-ballots.jsonl"
    pairs = {}
    for directory in directories:
        path = directory / "ballot.jsonl"
        if not path.is_file():
            continue
        for pair in file_questions(path):
            key = pair["id"]
            if key in pairs and pairs[key] != pair:
                raise ValueError(f"两个匿名归档使用同一题号 {key}。")
            pairs[key] = pair
    atomic_text(bank, json_lines(pairs.values()))
    try:
        ballot = make_server("127.0.0.1", port, state / "ballot.sqlite3", "file", bank)
    except OSError as error:
        unavailable = error.errno in (errno.EADDRINUSE, errno.EACCES)
        if port != 8765 or not unavailable:
            raise
        ballot = make_server("127.0.0.1", 0, state / "ballot.sqlite3", "file", bank)
    stack.enter_context(ballot)
    Thread(target=ballot.serve_forever, daemon=True).start()
    stack.callback(ballot.shutdown)
    return f"http://127.0.0.1:{ballot.server_port}/"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--ballot-port", type=int, default=8765)
    parser.add_argument("--ballot-url", help="复用已经在运行的盲评服务")
    parser.add_argument("--state-dir", type=Path, default=HERE / ".data")
    parser.add_argument("--archive-dir", type=Path, action="append", default=[],
                        help="附加只读目录，包含 R2-* 归档子目录")
    parser.add_argument("--endpoint", help="OpenAI 兼容的本机 /v1/chat/completions 地址")
    parser.add_argument("--model", default="", help="需要 model 参数的端点所用的模型名")
    args = parser.parse_args()
    try:
        if args.endpoint:
            validate_endpoint(args.endpoint)
        if args.ballot_url:
            url = urlsplit(args.ballot_url)
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ValueError("--ballot-url 须为完整的 HTTP(S) 地址。")
        state = args.state_dir.resolve()
        if any(state.is_relative_to(root.resolve()) for root in [ROOT / "piworkspace", *args.archive_dir]):
            raise ValueError("请选择历史归档之外的工作台数据目录。")
        state.mkdir(parents=True, exist_ok=True)
        runner = Runner(state / "runs", args.endpoint, args.model, os.environ.get("WORKBENCH_MODEL_API_KEY"))
        with ExitStack() as stack:
            server = stack.enter_context(Workbench(args.port, state, args.ballot_url, runner, args.archive_dir))
            stack.callback(server.pi.close)
            if not server.ballot_url:
                server.ballot_url = launch_ballot(stack, state, args.ballot_port, server.historical().values())
            print(f"Workbench: http://127.0.0.1:{server.server_port}/", flush=True)
            print(f"Ballot: {server.ballot_url}", flush=True)
            server.serve_forever()
    except (OSError, ValueError) as error:
        parser.exit(1, f"启动失败：{error}\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
