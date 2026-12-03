"""Loopback HTTP client for the Telegram voice sidecar (stdlib only)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_DATA_DIR = str(Path.home() / ".local/state/tgvoice")
DEFAULT_LISTEN = "127.0.0.1:8798"
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


class SidecarError(Exception):
    """A sidecar call failed; the message never contains the token."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def data_dir() -> Path:
    return Path(os.environ.get("TGV_DATA_DIR") or DEFAULT_DATA_DIR)


def listen_address() -> str:
    return os.environ.get("TGV_LISTEN") or DEFAULT_LISTEN


def token_path() -> Path:
    return data_dir() / "sidecar.token"


def token_available() -> bool:
    return token_path().is_file()


def read_token() -> str:
    try:
        value = token_path().read_text().strip()
    except OSError as e:
        raise SidecarError("sidecar token file is missing; the voice sidecar has never been started") from e
    if not value:
        raise SidecarError("sidecar token file is empty")
    return value


class Client:
    def __init__(self, listen: str, auth_token: str, timeout: float = 10.0):
        host = listen.rsplit(":", 1)[0]
        if host not in _LOOPBACK_HOSTS:
            raise SidecarError("sidecar address must be a loopback address")
        self.listen = listen
        self.base = f"http://{listen}"
        self._token = auth_token
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> Client:
        return cls(listen_address(), read_token())

    def __repr__(self) -> str:
        return f"Client({self.listen})"

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                detail = str(json.loads(e.read()).get("error", e.reason))
            except (ValueError, AttributeError):
                detail = str(e.reason)
            raise SidecarError(f"sidecar returned {e.code}: {self._scrub(detail)[:300]}", status=e.code) from None
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise SidecarError(f"sidecar not reachable at {self.base} ({self._scrub(str(e))[:200]})") from None

    def _scrub(self, text: str) -> str:
        return text.replace(self._token, "[redacted]") if self._token else text

    def health(self) -> dict:
        return self._request("GET", "/health")

    def start_call(self, reason: str, details: str = "", delay_s: float = 0.0, source: str = "tool") -> dict:
        body = {"reason": reason, "details": details}
        if delay_s:
            body["delay_s"] = delay_s
            body["source"] = source
        return self._request("POST", "/calls", body)

    def get_call(self, call_id: str) -> dict:
        return self._request("GET", f"/calls/{urllib.parse.quote(call_id, safe='')}")

    def recent_calls(self, limit: int = 5) -> list[dict]:
        return self._request("GET", f"/calls?limit={int(limit)}").get("calls", [])
