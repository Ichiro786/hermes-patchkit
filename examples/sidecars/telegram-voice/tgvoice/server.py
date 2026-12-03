"""Loopback HTTP API for the sidecar. Bearer token, owner-only, strict request bodies."""
from __future__ import annotations

import hmac
import os
import time
import secrets as pysecrets
from pathlib import Path

from aiohttp import web

from . import __version__
from .call_manager import Busy, CallManager, Cooldown
from .config import Config
from .incoming import IncomingError, validate

ALLOWED_BODY_KEYS = {"reason", "details", "delay_s", "source", "caller_id"}
SOURCES = {"tool", "missed_call"}


def ensure_token(path: Path) -> str:
    if path.is_symlink():
        raise RuntimeError("token path is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    if path.exists():
        return path.read_text().strip()
    value = pysecrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(value)
    return value


def _err(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def build_app(cfg: Config, manager: CallManager, token: str) -> web.Application:
    expected = f"Bearer {token}"

    @web.middleware
    async def auth(request: web.Request, handler):
        given = request.headers.get("Authorization", "")
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return _err(401, "bad or missing token")
        return await handler(request)

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, "state": manager.state, "owner_configured": bool(cfg.owner_id), "version": __version__})

    async def start_call(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except ValueError:
            return _err(400, "body must be JSON")
        if not isinstance(body, dict):
            return _err(400, "body must be an object")
        extra = set(body) - ALLOWED_BODY_KEYS
        if extra:
            return _err(400, "unsupported fields: this API only places a call to the owner")
        reason = body.get("reason")
        details = body.get("details", "")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            return _err(400, "reason is required (1-500 characters)")
        if not isinstance(details, str) or len(details) > 4000:
            return _err(400, "details must be text up to 4000 characters")
        delay = body.get("delay_s", 0)
        if isinstance(delay, bool) or not isinstance(delay, (int, float)) or not 0 <= delay <= 60:
            return _err(400, "delay_s must be a number from 0 to 60")
        source = body.get("source", "tool")
        if source not in SOURCES:
            return _err(400, "unsupported source")
        caller = body.get("caller_id")
        if source == "missed_call":
            if isinstance(caller, bool) or caller != cfg.owner_id:
                return _err(403, "a call back is only placed for a missed call from the owner")
        elif caller is not None:
            return _err(400, "caller_id is only valid for a missed_call")
        try:
            record = await manager.start_call(reason, details, float(delay), source)
        except Busy:
            return _err(409, "a call is already in progress")
        except Cooldown:
            return _err(429, "a call was placed moments ago")
        return web.json_response({"id": record.id, "status": record.status}, status=202)

    async def incoming(request: web.Request) -> web.Response:
        if not cfg.answer_incoming:
            return _err(403, "answering incoming calls is disabled")
        try:
            body = await request.json()
        except ValueError:
            return _err(400, "body must be JSON")
        if not isinstance(body, dict) or set(body) != {"update"}:
            return _err(400, "body must be exactly {\"update\": <base64>}")
        try:
            ring = validate(
                body["update"], owner_id=cfg.owner_id, account_id=cfg.expected_account_id,
                max_age_s=cfg.incoming_max_age_s, now=time.time(),
            )
        except IncomingError as exc:
            return _err(exc.status, str(exc))
        try:
            record = await manager.start_incoming(ring)
        except Busy:
            return _err(409, "a call is already in progress")
        except Cooldown:
            return _err(429, "an incoming call was handled moments ago")
        return web.json_response({"id": record.id, "status": record.status}, status=202)

    async def list_calls(request: web.Request) -> web.Response:
        try:
            limit = max(1, min(20, int(request.query.get("limit", "5"))))
        except ValueError:
            limit = 5
        return web.json_response({"calls": [r.public() for r in manager.recent(limit)]})

    async def get_call(request: web.Request) -> web.Response:
        record = manager.get(request.match_info["id"])
        if record is None:
            return _err(404, "unknown call id")
        return web.json_response(record.public())

    async def hangup(_: web.Request) -> web.Response:
        return web.json_response({"hung_up": await manager.hangup()})

    app = web.Application(middlewares=[auth], client_max_size=64 * 1024)
    app.router.add_get("/health", health)
    app.router.add_post("/calls", start_call)
    app.router.add_post("/incoming", incoming)
    app.router.add_get("/calls", list_calls)
    app.router.add_post("/calls/active/hangup", hangup)
    app.router.add_get("/calls/{id}", get_call)
    return app
