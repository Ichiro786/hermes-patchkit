"""Hermes Telegram voice calls: owner-only live calls through a loopback sidecar."""

from __future__ import annotations

TOOLSET = "telegram_voice"


def register(ctx):
    from . import tools
    from .sidecar_client import token_available

    def available() -> bool:
        """Passive check: the sidecar has created its token file."""
        try:
            return token_available()
        except Exception:  # noqa: BLE001
            return False

    call_owner, call_status = tools.make_handlers(ctx)
    ctx.register_tool(
        name="telegram_call_owner",
        toolset=TOOLSET,
        schema=tools.CALL_OWNER,
        handler=call_owner,
        check_fn=available,
        emoji="📞",
    )
    ctx.register_tool(
        name="telegram_call_status",
        toolset=TOOLSET,
        schema=tools.CALL_STATUS,
        handler=call_status,
        check_fn=available,
        emoji="📞",
    )
