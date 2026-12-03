"""Tool schemas and handlers. Neither tool can address anyone but the owner."""

from __future__ import annotations

import json

from .sidecar_client import Client, SidecarError

CALL_DELAY_SECONDS = 8.0

CALL_OWNER = {
    "name": "telegram_call_owner",
    "description": (
        "Place a live Telegram voice call to the owner. A voice agent with access to Hermes talks "
        "with them in real time. The call goes only to the owner on Telegram; there is no way to "
        "call anyone else. Use it for things that are important or time-sensitive enough to "
        "interrupt the owner, such as an urgent alert or when the owner asked to be called. "
        "This returns immediately: the call is scheduled to start in about eight seconds, so finish "
        "your reply first (tell the owner you are about to call). While the call is active, Telegram "
        "text is unavailable: the messaging session is handed to the call sidecar, so Telegram messages "
        "are not received or sent until the call ends. When it ends, the transcript and a short summary "
        "are added to this same Telegram conversation. Use telegram_call_status with the returned call_id "
        "to see whether it was answered. When it was not answered, fall back to another channel, for "
        "example an urgent reminder or a message."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "What the call is about, in one or two sentences. The voice agent opens the call with this.",
            },
            "details": {
                "type": "string",
                "description": "Optional background the voice agent should know during the call (task details, deadlines, options).",
            },
        },
        "required": ["reason"],
        "additionalProperties": False,
    },
}

CALL_STATUS = {
    "name": "telegram_call_status",
    "description": (
        "Get the status and transcript of a Telegram voice call to the owner. Pass the call_id that "
        "telegram_call_owner returned. Leave it out to list the most recent calls."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "call_id": {"type": "string", "description": "Call id from telegram_call_owner"},
        },
        "additionalProperties": False,
    },
}

_ERROR_HINT = "Could not place the call. Use another channel to reach the owner."


def _result(**fields) -> str:
    return json.dumps(fields)


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def make_handlers(ctx=None):
    """Build the two handlers. Only `reason` and `details` are ever read from the tool args."""

    def call_owner(args: dict, **kwargs) -> str:
        args = args if isinstance(args, dict) else {}
        reason = _text(args.get("reason"))
        if not reason:
            return _result(error="reason is required")
        details = _text(args.get("details"))
        try:
            call = Client.from_env().start_call(reason, details, delay_s=CALL_DELAY_SECONDS, source="tool")
        except SidecarError as e:
            if e.status == 409:
                return _result(
                    error=str(e),
                    hint="A call is already in progress. Do not retry now; use another channel or check telegram_call_status.",
                )
            return _result(error=str(e), hint=_ERROR_HINT)
        return _result(
            call_id=call.get("id"),
            status=call.get("status"),
            note=(
                "The call is scheduled and starts in about eight seconds. Finish your reply now. Telegram text is "
                "unavailable while the call runs. Use telegram_call_status with this call_id to see the outcome; "
                "if it was not answered, use another channel."
            ),
        )

    def call_status(args: dict, **kwargs) -> str:
        args = args if isinstance(args, dict) else {}
        try:
            client = Client.from_env()
            call_id = _text(args.get("call_id"))
            if call_id:
                return _result(call=client.get_call(call_id))
            return _result(calls=client.recent_calls())
        except SidecarError as e:
            return _result(error=str(e))

    return call_owner, call_status
