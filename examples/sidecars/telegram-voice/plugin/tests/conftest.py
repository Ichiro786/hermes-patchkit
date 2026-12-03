"""Load the plugin package from its directory and provide a fake ctx and a fake loopback sidecar."""

from __future__ import annotations

import importlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "tok-SECRET-0123456789"


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(PLUGIN_ROOT))
    monkeypatch.setenv("TGV_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("TGV_LISTEN", raising=False)
    for name in [n for n in sys.modules if n == "telegram_voice" or n.startswith("telegram_voice.")]:
        del sys.modules[name]
    module = importlib.import_module("telegram_voice")
    for sub in ("sidecar_client", "tools"):
        importlib.import_module(f"telegram_voice.{sub}")
    yield module
    for name in [n for n in sys.modules if n == "telegram_voice" or n.startswith("telegram_voice.")]:
        del sys.modules[name]


class FakeCtx:
    def __init__(self):
        self.tools = {}
        self.other = []

    def register_tool(self, name, toolset, schema, handler, **kwargs):
        self.tools[name] = {"toolset": toolset, "schema": schema, "handler": handler, **kwargs}

    def __getattr__(self, name):
        if name.startswith("register_"):
            def record(*args, **kwargs):
                self.other.append(name)
            return record
        raise AttributeError(name)


class FakeSidecar:
    """Loopback HTTP server; `statuses` is the sequence a placed call walks through."""

    def __init__(self, statuses=("ringing", "in_progress"), token=TOKEN, post_code=202):
        self.statuses = list(statuses)
        self.token = token
        self.post_code = post_code
        self.requests = []
        self.auth_headers = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _authorized(self):
                fake.auth_headers.append(self.headers.get("Authorization"))
                if self.headers.get("Authorization") != f"Bearer {fake.token}":
                    self._send(401, {"error": "bad or missing token"})
                    return False
                return True

            def do_POST(self):
                if not self._authorized():
                    return
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.requests.append(("POST", self.path, body))
                if fake.post_code == 409:
                    return self._send(409, {"error": "a call is already active"})
                self._send(fake.post_code, {"id": "c1", "status": fake.statuses[0] if fake.statuses else "queued"})

            def do_GET(self):
                if not self._authorized():
                    return
                fake.requests.append(("GET", self.path, None))
                if self.path.startswith("/calls/c1"):
                    status = fake.statuses.pop(0) if len(fake.statuses) > 1 else fake.statuses[0]
                    record = {"id": "c1", "status": status, "transcript": [{"role": "owner", "text": "ok", "t": 1.0}]}
                    if status == "failed":
                        record["end_reason"] = "boom"
                    self._send(200, record)
                elif self.path.startswith("/calls"):
                    self._send(200, {"calls": [{"id": "c1", "status": "completed"}]})
                else:
                    self._send(200, {"ok": True, "state": "idle", "owner_configured": True})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.listen = f"127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def make_sidecar(plugin, tmp_path, monkeypatch):
    created = []

    def factory(*args, write_token=True, **kwargs):
        sidecar = FakeSidecar(*args, **kwargs)
        created.append(sidecar)
        monkeypatch.setenv("TGV_LISTEN", sidecar.listen)
        if write_token:
            (tmp_path / "sidecar.token").write_text(TOKEN + "\n")
        return sidecar

    yield factory
    for sidecar in created:
        sidecar.close()
