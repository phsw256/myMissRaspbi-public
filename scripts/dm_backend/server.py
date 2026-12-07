"""Local HTTP bridge for plugging external DM adapters (e.g. Vbot-B) and stress testers
into the SQLite-backed asynchronous DM queue without re-implementing platform protocols.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import parse_qs, urlsplit

from .store import DMStore

MAX_BODY = 256 * 1024


class DMBridgeServer(ThreadingHTTPServer):
    def __init__(self, port: int, store: DMStore):
        super().__init__(("127.0.0.1", port), DMBridgeHandler)
        self.store = store


class DMBridgeHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def send_json(self, status: int, data: dict) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > MAX_BODY:
            raise ValueError("Request body empty or exceeds 256 KiB")
        data = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)

        if route == "/api/health":
            return self.send_json(200, {"ok": True, "service": "mymissraspbi-dm-backend"})
        if route == "/api/stats":
            return self.send_json(200, self.server.store.stats())
        if route == "/api/drafts":
            limit = max(1, min(200, int(qs.get("limit", ["50"])[0])))
            return self.send_json(200, {"items": self.server.store.list_jobs("DRAFT_READY", limit=limit)})
        if route == "/api/outbox/ready":
            limit = max(1, min(200, int(qs.get("limit", ["50"])[0])))
            items = self.server.store.list_jobs("APPROVED", limit=limit)
            return self.send_json(200, {"items": items})
        return self.send_json(404, {"error": "Not found"})

    def do_POST(self):
        parsed = urlsplit(self.path)
        route = parsed.path
        try:
            body = self.read_json()
        except Exception as exc:
            return self.send_json(400, {"error": str(exc)})

        if route == "/api/inbound":
            res = self.server.store.ingest_inbound(
                platform=str(body.get("platform") or "bilibili"),
                source_id=str(body.get("source_id") or "default"),
                external_msg_id=str(body.get("external_msg_id") or ""),
                sender_id=str(body.get("sender_id") or ""),
                sender_name=str(body.get("sender_name") or ""),
                msg_type=str(body.get("msg_type") or "text"),
                text=str(body.get("text") or ""),
            )
            code = 400 if res.status == "INVALID" else (429 if res.status == "RATE_LIMITED" else 202)
            return self.send_json(
                code,
                {
                    "status": res.status,
                    "inbound_id": res.inbound_id,
                    "job_id": res.job_id,
                    "reason": res.reason,
                },
            )

        if route.startswith("/api/drafts/") and route.endswith("/approve"):
            job_id = route[len("/api/drafts/") : -len("/approve")]
            try:
                job = self.server.store.approve_draft(
                    job_id,
                    edited_reply=body.get("edited_reply"),
                    reviewer=str(body.get("reviewer") or "human"),
                    review_note=str(body.get("review_note") or ""),
                )
                return self.send_json(200, {"ok": True, "job": job})
            except KeyError as exc:
                return self.send_json(404, {"error": str(exc)})
            except ValueError as exc:
                return self.send_json(400, {"error": str(exc)})

        if route.startswith("/api/drafts/") and route.endswith("/reject"):
            job_id = route[len("/api/drafts/") : -len("/reject")]
            try:
                job = self.server.store.reject_draft(
                    job_id,
                    reviewer=str(body.get("reviewer") or "human"),
                    review_note=str(body.get("review_note") or ""),
                )
                return self.send_json(200, {"ok": True, "job": job})
            except KeyError as exc:
                return self.send_json(404, {"error": str(exc)})
            except ValueError as exc:
                return self.send_json(400, {"error": str(exc)})

        return self.send_json(404, {"error": "Not found"})
