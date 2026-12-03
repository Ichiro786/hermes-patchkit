"""Audition Gemini Live voices: speak one fixed line per voice, save a WAV, measure pitch, pace and latency."""
from __future__ import annotations

import asyncio
import json
import sys
import time
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tgvoice.config import Config  # noqa: E402
from tgvoice.gemini_live import LiveError, LiveSession, LiveSetup  # noqa: E402
from tgvoice.secrets import gemini_key  # noqa: E402

LINE = "Good evening, sir. All systems are running normally. Shall I begin with tomorrow's schedule?"
INSTRUCTION = "You are a voice actor. When the user gives you a line, speak exactly that line in a calm, dry, refined butler-like manner, nothing more."


def median_f0(pcm: bytes, rate: int = 24000) -> float:
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    frame, hop = int(rate * 0.04), int(rate * 0.02)
    lo, hi = int(rate / 300), int(rate / 65)
    estimates = []
    peak = np.abs(x).max() if x.size else 0
    for start in range(0, len(x) - frame, hop):
        w = x[start : start + frame]
        if np.sqrt(np.mean(w * w)) < 0.08 * peak:
            continue
        w = w - w.mean()
        ac = np.correlate(w, w, mode="full")[frame - 1 :]
        if ac[0] <= 0:
            continue
        lag = lo + int(np.argmax(ac[lo:hi]))
        if ac[lag] / ac[0] > 0.45:
            estimates.append(rate / lag)
    return float(np.median(estimates)) if estimates else 0.0


async def audition(cfg: Config, key: str, model: str, voice: str, out_dir: Path) -> dict:
    setup = LiveSetup(model=model, voice=voice, system_instruction=INSTRUCTION, pause_ms=600)
    session = LiveSession(cfg.gemini_url, key, setup, connect_timeout=15)
    result = {"voice": voice, "ok": False}
    pcm = bytearray()
    try:
        await session.start()
        sent = time.monotonic()
        session.send_text(f"Say exactly this line: {LINE}")
        first = None
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            event = await asyncio.wait_for(session.events.get(), max(0.1, deadline - time.monotonic()))
            if event.kind == "audio":
                first = first or time.monotonic()
                pcm.extend(event.data)
            elif event.kind == "turn_complete":
                break
            elif event.kind == "closed":
                result["error"] = event.data
                break
        if pcm:
            path = out_dir / f"{voice}.wav"
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(24000)
                wav.writeframes(bytes(pcm))
            seconds = len(pcm) / 2 / 24000
            result.update(ok=True, seconds=round(seconds, 2), f0_hz=round(median_f0(bytes(pcm)), 1), first_audio_ms=int((first - sent) * 1000), wav=str(path))
    except LiveError as exc:
        result["error"] = exc.kind
    except asyncio.TimeoutError:
        result["error"] = "timeout"
    finally:
        await session.stop()
    return result


async def main(argv) -> int:
    model = argv[0]
    voices = argv[1:]
    cfg = Config.from_env()
    key = gemini_key(cfg.profile_env, environ={})
    out_dir = Path(sys.argv[0]).resolve().parent.parent / "data" / "voice-auditions"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_dir.chmod(0o700)
    for voice in voices:
        res = await audition(cfg, key, model, voice, out_dir)
        print(json.dumps(res))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
