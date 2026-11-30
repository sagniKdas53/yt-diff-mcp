"""Fixtures: a stub yt-diff API on localhost and the MCP server as a child
process talking newline-delimited JSON over stdio, the way an agent runs it."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "src" / "yt_diff_mcp" / "server.py"

Responder = Callable[[dict[str, Any], dict[str, str]], tuple[int, Any, dict[str, str]]]


class StubApi:
    """Answers POSTs under /ytdiff. Each path has a list of responders, used in
    order; the last one repeats. Every request is recorded."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.routes: dict[str, list[Responder]] = {}
        self.tokens_issued = 0
        self.valid_tokens: set[str] = set()
        self.on("/login", self._login)

    def _login(self, body: dict[str, Any], headers: dict[str, str]):
        if body.get("userName") == "agent" and body.get("password") == "pw":
            self.tokens_issued += 1
            token = f"tok-{self.tokens_issued}"
            self.valid_tokens.add(token)
            return 200, {"status": "success", "token": token}, {}
        return 401, {"status": "error", "message": "Invalid credentials"}, {}

    def on(self, path: str, *responders: Responder | tuple[int, Any]) -> None:
        self.routes[path] = [
            r if callable(r) else (lambda _b, _h, r=r: (r[0], r[1], {}))
            for r in responders
        ]

    def authed(self, path: str, status: int, body: Any) -> None:
        """A route that answers 401 to a token it did not issue."""
        def respond(_body, headers):
            token = headers.get("authorization", "").removeprefix("Bearer ")
            if token not in self.valid_tokens:
                return 401, {"status": "error", "message": "Token expired"}, {}
            return status, body, {}
        self.on(path, respond)

    def calls(self, path: str) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["path"] == path]


@pytest.fixture()
def api():
    stub = StubApi()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            headers = {k.lower(): v for k, v in self.headers.items()}
            path = self.path.removeprefix("/ytdiff")
            stub.requests.append({"path": path, "body": body, "headers": headers})
            responders = stub.routes.get(path)
            if not responders:
                status, out, extra = 404, {"status": "error", "message": "no route"}, {}
            else:
                responder = responders.pop(0) if len(responders) > 1 else responders[0]
                status, out, extra = responder(body, headers)
            data = json.dumps(out).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    stub.base = f"http://127.0.0.1:{httpd.server_address[1]}/ytdiff"
    try:
        yield stub
    finally:
        httpd.shutdown()
        httpd.server_close()


class McpClient:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.proc = proc
        self.next_id = 0

    def write(self, raw: bytes) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(raw)
        self.proc.stdin.flush()

    def send(self, obj: Any) -> None:
        self.write(json.dumps(obj).encode() + b"\n")

    def recv(self) -> Any:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("server closed stdout: " + self.proc.stderr.read().decode())  # type: ignore[union-attr]
        return json.loads(line)

    def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}})
        resp = self.recv()
        assert resp["id"] == self.next_id
        return resp

    def initialize(self, version: str = "2025-06-18") -> Any:
        resp = self.request("initialize", {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return resp

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[dict[str, Any], Any]:
        """Returns (tool result, the parsed JSON of its text content)."""
        result = self.request("tools/call", {"name": name, "arguments": arguments or {}})["result"]
        return result, json.loads(result["content"][0]["text"])


@pytest.fixture()
def spawn(api, tmp_path):
    procs: list[subprocess.Popen[bytes]] = []

    def start(**env_overrides: str) -> McpClient:
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith("YT_DIFF_")},
            "YT_DIFF_BASE": api.base,
            "YT_DIFF_USERNAME": "agent",
            "YT_DIFF_PASSWORD": "pw",
            "YT_DIFF_TOKEN_CACHE": str(tmp_path / "token.json"),
            "YT_DIFF_TIMEOUT": "5",
            **env_overrides,
        }
        proc = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
        )
        procs.append(proc)
        return McpClient(proc)

    yield start
    for proc in procs:
        proc.kill()
        proc.wait(timeout=5)
