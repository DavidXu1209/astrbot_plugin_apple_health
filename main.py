"""接收 iPhone 推过来的 Apple Health，写进身体监测插件的库。

手机访问 http://<运行 AstrBot 的电脑>:7790/apple-health
请求头 api-key 与配置里的口令相同。不要把这个端口映射到公网。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from astrbot.api import logger
from astrbot.api.star import Context, Star, StarTools

from .apple_health import Ingest, Ledger, find_body_db, patch_body_monitor, token_ok

PLUGIN = "astrbot_plugin_apple_health"
MAX_BODY = 32 * 1024 * 1024


class AppleHealth(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config = config or {}
        self.data_dir = Path(StarTools.get_data_dir(PLUGIN))
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.ingest: Ingest | None = None

    async def initialize(self) -> None:
        patch = patch_body_monitor(self.data_dir)
        logger.info(f"[AppleHealth] body monitor patch: {patch}")
        ledger = Ledger(self.data_dir / "sent.sqlite3")
        upstream = str(self.config.get("upstream_url") or "http://127.0.0.1:7788/upload")
        self.ingest = Ingest(ledger, lambda: find_body_db(self.data_dir), upstream)
        port = int(self.config.get("listen_port") or 7790)
        token = str(self.config.get("ingest_token") or "")
        handler = _handler(self.ingest, token)
        try:
            self._httpd = ThreadingHTTPServer(("0.0.0.0", port), handler)
        except OSError as exc:
            logger.error(f"[AppleHealth] port {port} unavailable: {exc}")
            return
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="apple-health", daemon=True)
        self._thread.start()
        logger.info(f"[AppleHealth] listening on {port}")

    async def terminate(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        if self.ingest is not None:
            self.ingest.ledger.close()


def _handler(ingest: Ingest, token: str):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path != "/health":
                _reply(self, 404, {"status": "not_found"})
                return
            _reply(self, 200, {"status": "ok"})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path != "/apple-health":
                _reply(self, 404, {"status": "not_found"})
                return
            if not token_ok(token, self.headers):
                _reply(self, 401, {"status": "unauthorized"})
                return
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                _reply(self, 411, {"status": "need_content_length"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                _reply(self, 400, {"status": "bad_length"})
                return
            if length == 0:
                _reply(self, 200, {"accepted": 0, "stored": 0, "skipped": 0})
                return
            if length < 0 or length > MAX_BODY:
                _reply(self, 413, {"status": "too_large"})
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8-sig"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                _reply(self, 400, {"status": "bad_json"})
                return
            if not isinstance(payload, dict):
                _reply(self, 400, {"status": "bad_json"})
                return
            try:
                result = ingest.accept(payload)
            except Exception as exc:
                logger.error(f"[AppleHealth] ingest failed: {type(exc).__name__}")
                _reply(self, 502, {"status": "not_stored"})
                return
            logger.info(
                f"[AppleHealth] accepted={result.get('accepted')} "
                f"stored={result.get('stored')} skipped={result.get('skipped')}"
            )
            _reply(self, 200, result)

        def log_message(self, fmt, *args):
            return

    return Handler


def _reply(handler: BaseHTTPRequestHandler, status: int, payload: dict) -> None:
    body = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
