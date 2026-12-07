"""Local static site + Cloudflare Worker collector simulator for end-to-end testing.

Serves `site/public-ballot/` on http://127.0.0.1:<port>/ AND exposes the exact
same `/api/submit`, `/api/pull`, and `/api/health` contract as `site/collector-worker/worker.js`.
When serving `/config.js`, automatically injects `collectorSubmitUrl` pointing at
this local server so you can test the full browser -> collector -> PC pull loop locally.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import re
from threading import Lock
from urllib.parse import parse_qs, urlsplit

MAX_BODY_BYTES = 131072
MAX_VOTES = 200
VALID_CHOICES = {"left", "right", "both", "neither", None}
ID_RE = re.compile(r"^[A-Za-z0-9_:-]{3,80}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def validate_submission(body: object) -> str | None:
    if not isinstance(body, dict):
        return "Payload must be a JSON object."
    if body.get("schema_version") != "public-ballot-submission-v1":
        return "Unsupported schema_version."
    if not isinstance(body.get("submission_id"), str) or not ID_RE.match(body["submission_id"]):
        return "Invalid submission_id."
    if not isinstance(body.get("participant_id"), str) or not ID_RE.match(body["participant_id"]):
        return "Invalid participant_id."
    nick = body.get("nickname", "")
    if not isinstance(nick, str) or len(nick) > 32:
        return "Invalid nickname."
    votes = body.get("votes")
    if not isinstance(votes, list) or not (1 <= len(votes) <= MAX_VOTES):
        return f"votes must contain 1..{MAX_VOTES} entries."

    seen = set()
    for v in votes:
        if not isinstance(v, dict):
            return "Each vote must be an object."
        pid = v.get("pair_id")
        if not isinstance(pid, str) or not ID_RE.match(pid) or pid in seen:
            return f"Invalid or duplicate pair_id: {pid!r}"
        seen.add(pid)
        if not isinstance(v.get("content_sha256"), str) or not SHA256_RE.match(v["content_sha256"]):
            return f"Invalid content_sha256 for {pid}"
        fit, pref = v.get("fit"), v.get("preference")
        if fit not in VALID_CHOICES or pref not in VALID_CHOICES or (fit is None and pref is None):
            return f"Invalid choices for {pid}"
        note = v.get("note", "")
        if not isinstance(note, str) or len(note) > 500:
            return f"Invalid note for {pid}"
        pres = v.get("presentation")
        if not isinstance(pres, dict) or not isinstance(pres.get("flipped"), bool):
            return f"Missing presentation.flipped for {pid}"
    return None


class LocalBallotServer(ThreadingHTTPServer):
    def __init__(self, port: int, site_dir: Path, store_path: Path, admin_token: str):
        super().__init__(("127.0.0.1", port), BallotHandler)
        self.site_dir = site_dir.resolve()
        self.store_path = store_path
        self.admin_token = admin_token
        self.lock = Lock()
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.store_path.exists():
            self.store_path.write_text("", encoding="utf-8")

    def append_record(self, rec: dict) -> None:
        with self.lock:
            with self.store_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def read_records(self) -> list[dict]:
        with self.lock:
            return [
                json.loads(line)
                for line in self.store_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]


class BallotHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        parsed = urlsplit(self.path)
        route = parsed.path

        if route == "/api/health":
            return self.send_json(200, {"ok": True, "service": "local-ballot-mock-collector"})

        if route == "/api/pull":
            auth = self.headers.get("Authorization", "")
            if auth != f"Bearer {self.server.admin_token}":
                return self.send_json(401, {"error": "Unauthorized."})
            qs = parse_qs(parsed.query)
            limit = max(1, min(100, int(qs.get("limit", ["50"])[0])))
            offset = max(0, int(qs.get("cursor", ["0"])[0]))
            all_items = self.server.read_records()
            page = all_items[offset : offset + limit]
            next_offset = offset + len(page)
            done = next_offset >= len(all_items)
            return self.send_json(
                200,
                {
                    "items": page,
                    "list_complete": done,
                    "cursor": None if done else str(next_offset),
                },
            )

        if route == "/config.js":
            js = (
                "window.BALLOT_CONFIG = {\n"
                '  siteVersion: "public-ballot-v1-local-test",\n'
                f'  collectorSubmitUrl: "http://127.0.0.1:{self.server.server_port}/api/submit",\n'
                '  projectRepoUrl: "",\n'
                '  contactHint: "当前运行在本地端到端联调模式。",\n'
                "};\n"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(js)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(js)
            return

        rel = "index.html" if route == "/" else route.lstrip("/")
        target = (self.server.site_dir / rel).resolve()
        if not str(target).startswith(str(self.server.site_dir)) or not target.is_file():
            return self.send_json(404, {"error": "Not found."})
        ctype, _ = mimetypes.guess_type(str(target))
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", (ctype or "application/octet-stream") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        route = urlsplit(self.path).path
        if route != "/api/submit":
            return self.send_json(404, {"error": "Not found."})
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY_BYTES:
            return self.send_json(413, {"error": "Payload too large or empty."})
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return self.send_json(400, {"error": "Invalid JSON."})
        err = validate_submission(payload)
        if err:
            return self.send_json(400, {"error": err})

        received_at = datetime.now(timezone.utc).isoformat()
        rec = {
            "received_at": received_at,
            "submission_id": payload["submission_id"],
            "payload": payload,
        }
        self.server.append_record(rec)
        return self.send_json(
            201,
            {
                "ok": True,
                "submission_id": payload["submission_id"],
                "vote_count": len(payload["votes"]),
                "received_at": received_at,
            },
        )


def main() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description="Serve public ballot static site + local mock collector.")
    parser.add_argument("--port", type=int, default=8788)
    parser.add_argument("--site-dir", type=Path, default=repo_root / "site/public-ballot")
    parser.add_argument("--store", type=Path, default=repo_root / "build/local-collector-store.jsonl")
    parser.add_argument("--token-env", type=str, default="BALLOT_PULL_TOKEN")
    args = parser.parse_args()

    token = os.environ.get(args.token_env, "local-dev-pull-token").strip()
    server = LocalBallotServer(args.port, args.site_dir, args.store, token)
    print(f"Serving static site + mock collector on http://127.0.0.1:{server.server_port}/", flush=True)
    print(f"Store: {args.store}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
