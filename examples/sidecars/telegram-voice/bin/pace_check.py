"""Measure speaking pace (words per second of generated audio) for the real persona instruction, old wording vs new.

Usage: bin/tgvoice-python bin/pace_check.py <voice> [<voice> ...]
Needs the Gemini key in the profile .env (read by tgvoice.secrets). Prints JSON lines; never prints the key.
"""
from __future__ import annotations

import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgvoice.call_manager import CallManager, CallRecord  # noqa: E402
from tgvoice.config import Config  # noqa: E402
from tgvoice.gemini_live import LiveError, LiveSession, LiveSetup  # noqa: E402
from tgvoice.secrets import gemini_key  # noqa: E402

LINES = [
    "Good morning. You have two meetings tomorrow, the first at ten with the design team, and a dentist appointment at four.",
    "I have checked your calendar and your reminders. Nothing is urgent, but the invoice is due on Friday.",
    "Certainly. I will send that over now and let you know the moment it is confirmed.",
]
NEW_MANNER = (
    "Your manner is composed, courteous and precise, with dry, understated wit. Keep a brisk, natural conversational pace: "
    "speak a little quicker than a formal announcer, get to the point at once, and never drawl, pause for effect or trail off. Never gush or ramble. "
)
OLD_MANNER = "Your manner is calm, composed and unhurried, courteous and precise, with dry, understated wit. Never gush or ramble. "
ACTOR = (
    " For this test only: when the user gives you a line, speak exactly that line, in your usual manner, and nothing more."
)


def persona(cfg: Config, style: str) -> str:
    manager = CallManager.__new__(CallManager)
    manager.cfg = cfg
    from tgvoice.thread import Thread

    manager.thread = Thread(cfg.state_db.with_name("none.db"), cfg.thread_key)
    text = manager._setup(CallRecord(id="pace", reason="pace test", details="")).system_instruction
    assert NEW_MANNER in text, "persona wording drifted; update pace_check.py"
    return (text if style == "new" else text.replace(NEW_MANNER, OLD_MANNER)) + ACTOR


async def speak(cfg: Config, key: str, voice: str, style: str, line: str) -> dict:
    setup = LiveSetup(model=cfg.model, voice=voice, system_instruction=persona(cfg, style), pause_ms=600)
    session = LiveSession(cfg.gemini_url, key, setup, connect_timeout=15)
    pcm = bytearray()
    try:
        await session.start()
        session.send_text(f"Say exactly this line: {line}")
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            event = await asyncio.wait_for(session.events.get(), max(0.1, deadline - time.monotonic()))
            if event.kind == "audio":
                pcm.extend(event.data)
            elif event.kind in ("turn_complete", "closed"):
                break
    except (LiveError, asyncio.TimeoutError) as exc:
        return {"ok": False, "error": getattr(exc, "kind", "timeout")}
    finally:
        await session.stop()
    seconds = len(pcm) / 2 / 24000
    words = len(line.split())
    return {"ok": seconds > 0.5, "wps": round(words / seconds, 3) if seconds else 0.0, "seconds": round(seconds, 2)}


async def main(voices) -> int:
    cfg = Config.from_env()
    key = gemini_key(cfg.profile_env, environ={})
    for voice in voices:
        row = {"voice": voice}
        for style in ("old", "new"):
            results = [await speak(cfg, key, voice, style, line) for line in LINES]
            good = [r["wps"] for r in results if r["ok"]]
            row[style] = {"wps_mean": round(statistics.mean(good), 3) if good else None, "n_ok": len(good), "runs": [r.get("wps") for r in results]}
        if row["old"]["wps_mean"] and row["new"]["wps_mean"]:
            row["new_vs_old_pct"] = round((row["new"]["wps_mean"] / row["old"]["wps_mean"] - 1) * 100, 1)
        print(json.dumps(row))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:] or ["en-gb-assistant-2"])))
