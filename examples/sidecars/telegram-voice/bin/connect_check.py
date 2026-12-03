#!/usr/bin/env python3
"""Connect-only check: take the session lock, connect, verify the account is the spare, start py-tgcalls, disconnect.

Places no call and sends no message. Prints only booleans and the numeric account id.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgvoice.__main__ import make_manager  # noqa: E402
from tgvoice.config import Config  # noqa: E402
from tgvoice.handoff import HandoffError  # noqa: E402
from tgvoice.secrets import telegram_api  # noqa: E402
from tgvoice.transport import CallError, PyTgCallsTransport  # noqa: E402


async def main() -> int:
    cfg = Config.from_env()
    manager = make_manager(cfg)
    handoff = manager.handoff
    try:
        await handoff.acquire()
    except HandoffError as exc:
        print(f"BLOCKED at handoff: {exc}")
        return 2
    print("handoff: session lock acquired (messaging adapter released it)")
    transport = None
    code = 1
    try:
        api_id, api_hash = telegram_api(cfg.profile_env)
        transport = PyTgCallsTransport(cfg.session_path, api_id, api_hash, in_rate=cfg.in_rate, out_rate=cfg.out_rate)
        await transport.start()
        print(f"connected + authorized: True | account id: {transport.account_id}")
        print(f"is the spare ({cfg.expected_account_id}): {transport.account_id == cfg.expected_account_id}")
        print(f"is the owner ({cfg.owner_id}): {transport.account_id == cfg.owner_id}")
        print("py-tgcalls started on the Telethon client: True")
        code = 0 if transport.account_id == cfg.expected_account_id else 3
    except CallError as exc:
        print(f"FAILED: {exc}")
    except Exception as exc:
        print(f"FAILED: {type(exc).__name__}")
    finally:
        if transport is not None:
            await transport.close()
        await handoff.release()
        print("disconnected; lock released; flag restored to its previous value")
    return code


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
