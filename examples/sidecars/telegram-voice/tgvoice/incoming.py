"""A ringing call, forwarded by the messaging adapter as the raw Telegram update it received.

The adapter owns the Telegram session while the call rings, so it hands the exact `UpdatePhoneCall` to the sidecar
(base64 of its TL serialisation). Who is calling comes from that update, never from the request around it.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from typing import Any, Optional

MAX_UPDATE_BYTES = 4096
FUTURE_TOLERANCE_S = 5.0


class IncomingError(Exception):
    """The forwarded ring is not something this sidecar may answer."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class Incoming:
    caller_id: int
    call_id: int
    date: float
    update: Any


def encode_update(update: Any) -> str:
    return base64.b64encode(bytes(update)).decode("ascii")


def decode_update(encoded: Any) -> Any:
    from telethon.extensions import BinaryReader
    from telethon.tl.types import PhoneCallRequested, UpdatePhoneCall

    if not isinstance(encoded, str) or not encoded or len(encoded) > MAX_UPDATE_BYTES * 2:
        raise IncomingError("update must be a base64 string")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise IncomingError("update is not valid base64") from None
    if len(raw) > MAX_UPDATE_BYTES:
        raise IncomingError("update is too large")
    try:
        obj = BinaryReader(raw).tgread_object()
    except Exception:
        raise IncomingError("update is not a Telegram object") from None
    if not isinstance(obj, UpdatePhoneCall) or not isinstance(obj.phone_call, PhoneCallRequested):
        raise IncomingError("update is not a ringing call")
    return obj


def validate(encoded: Any, *, owner_id: int, account_id: int, max_age_s: float, now: float) -> Incoming:
    """Decode and check a forwarded ring. Raises IncomingError (status 403 for a wrong caller, 400 otherwise)."""
    update = decode_update(encoded)
    call = update.phone_call
    if getattr(call, "video", False):
        raise IncomingError("video calls are not answered", 400)
    if int(call.admin_id) != int(owner_id):
        raise IncomingError("only a call from the owner is answered", 403)
    if account_id and int(call.participant_id) != int(account_id):
        raise IncomingError("the call is not addressed to the assistant account", 403)
    date: Optional[float] = call.date.timestamp() if getattr(call, "date", None) else None
    if date is None:
        raise IncomingError("the call has no date", 400)
    age = now - date
    if age > max_age_s:
        raise IncomingError("the call stopped ringing", 410)
    if age < -FUTURE_TOLERANCE_S:
        raise IncomingError("the call date is in the future", 400)
    return Incoming(caller_id=int(call.admin_id), call_id=int(call.id), date=date, update=update)
