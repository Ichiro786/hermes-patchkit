from __future__ import annotations

import asyncio
import base64

import numpy as np
import pytest

from conftest import FakeGemini, quiet, tone
from tgvoice.audio import OutboundPlayer, SpeechDetector, pcm_rms, resample_pcm16
from tgvoice.gemini_live import LiveError, LiveSession, LiveSetup, parse_server_message, probe
from tgvoice.secrets import SecretError, gemini_key, parse_env_file, team_key, telegram_api


def test_resample_lengths_and_tone():
    src = tone(1000, rate=24000)
    out = resample_pcm16(src, 24000, 16000)
    assert abs(len(out) // 2 - 16000) <= 2
    spectrum = np.abs(np.fft.rfft(np.frombuffer(out, dtype="<i2").astype(float)))
    assert abs(np.argmax(spectrum) - 440) <= 2
    assert resample_pcm16(src, 24000, 24000) == src
    assert resample_pcm16(b"", 24000, 16000) == b""


def test_speech_detector_edges():
    now = [0.0]
    det = SpeechDetector(clock=lambda: now[0], hangover_ms=300)
    started = ended = 0
    for _ in range(10):
        now[0] += 0.02
        s, e = det.feed(quiet(20))
        started += s
        ended += e
    assert started == 0 and not det.active
    for _ in range(10):
        now[0] += 0.02
        s, e = det.feed(tone(20))
        started += s
        ended += e
    assert started == 1 and det.active
    for _ in range(25):
        now[0] += 0.02
        s, e = det.feed(quiet(20))
        started += s
        ended += e
    assert ended == 1 and not det.active
    assert pcm_rms(tone(20)) > 5000 and pcm_rms(quiet(20)) == 0


async def test_player_paces_frames_in_real_time_and_clears():
    sent = []

    async def send(frame):
        sent.append(frame)

    player = OutboundPlayer(send, rate=24000, frame_ms=10)
    player.start()
    player.push(b"\x01\x00" * 2400)
    await asyncio.sleep(0.06)
    assert 3 <= len(sent) <= 9
    assert all(len(f) == 480 for f in sent)
    player.clear()
    count = len(sent)
    await asyncio.sleep(0.05)
    assert len(sent) - count <= 1
    assert await player.wait_drained(0.5)
    player.push(b"\x01\x00" * 240)
    assert await player.wait_drained(1.0)
    assert player.first_frame_at is not None
    await player.stop()


def test_setup_message_shape():
    setup = LiveSetup(model="gemini-3.8-live", voice="Kore", system_instruction="hi", functions=[{"name": "end_call"}], pause_ms=700, speech_language="en-IN")
    msg = setup.message()["setup"]
    assert msg["model"] == "models/gemini-3.8-live"
    assert msg["generationConfig"]["responseModalities"] == ["AUDIO"]
    assert msg["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Kore"
    assert msg["generationConfig"]["speechConfig"]["languageCode"] == "en-IN"
    assert msg["realtimeInputConfig"]["automaticActivityDetection"]["silenceDurationMs"] == 700
    assert msg["tools"][0]["functionDeclarations"][0]["name"] == "end_call"
    assert msg["sessionResumption"] == {}
    assert setup.message("h7")["setup"]["sessionResumption"] == {"handle": "h7"}


def test_parse_server_message():
    pcm = base64.b64encode(b"\x01\x00\x02\x00").decode()
    parsed = parse_server_message(
        {
            "serverContent": {
                "interrupted": True,
                "modelTurn": {"parts": [{"inlineData": {"data": pcm}}]},
                "inputTranscription": {"text": "hi"},
                "outputTranscription": {"text": "hello"},
                "turnComplete": True,
            },
            "toolCall": {"functionCalls": [{"id": "c1", "name": "ask_hermes", "args": {"request": "x"}}]},
            "toolCallCancellation": {"ids": ["c0"]},
            "sessionResumptionUpdate": {"newHandle": "h2", "resumable": True},
            "goAway": {"timeLeft": "5s"},
        }
    )
    kinds = [e.kind for e in parsed.events]
    assert kinds == ["interrupted", "audio", "input_text", "output_text", "turn_complete", "tool_call", "tool_cancel"]
    assert parsed.events[1].data == b"\x01\x00\x02\x00"
    assert parsed.resume_handle == "h2" and parsed.go_away_s == 5.0 and parsed.turn_complete
    assert parse_server_message({"sessionResumptionUpdate": {"newHandle": "h", "resumable": False}}).resume_handle is None


async def test_live_session_sends_the_key_as_a_header_not_in_the_url(gemini):
    setup = LiveSetup(model="gemini-3.8-live", voice="Kore", system_instruction="x")
    session = LiveSession(gemini.url, "SECRET-KEY-VALUE", setup, connect_timeout=2)
    await session.start()
    session.send_audio(tone(20))
    session.send_text("hi")
    session.send_tool_response("c1", "ask_hermes", {"answer": "ok"})
    await asyncio.sleep(0.2)
    assert "SECRET-KEY-VALUE" not in gemini.url
    kinds = [list(m)[0] for m in gemini.received]
    assert kinds == ["realtimeInput", "realtimeInput", "toolResponse"]
    await session.stop()


async def test_key_travels_only_in_the_x_goog_api_key_header(gemini):
    key = "AQ." + "Zz9_-" * 10
    setup = LiveSetup(model="gemini-3.8-live", voice="Kore", system_instruction="x")
    session = LiveSession(gemini.url, key, setup, connect_timeout=2)
    await session.start()
    await session.stop()
    headers = {k.lower(): v for k, v in gemini.request_headers[0].items()}
    assert headers["x-goog-api-key"] == key
    assert "authorization" not in headers
    assert key not in gemini.request_queries[0] and "key=" not in gemini.request_queries[0]


def test_calls_default_to_gemini_4_live_and_the_chosen_voice():
    from tgvoice.call_manager import ASK_HERMES, END_CALL
    from tgvoice.config import Config

    cfg = Config()
    assert cfg.model == "gemini-4-live"
    assert cfg.voice == "en-gb-assistant-2"
    assert ASK_HERMES["behavior"] == "BLOCKING" and END_CALL["behavior"] == "BLOCKING"


async def test_probe_ok_and_http_429_and_unreachable(gemini):
    async def reply():
        for _ in range(100):
            if gemini.ws is not None and any("LIVE-OK" in t for t in gemini.texts()):
                await gemini.say(200, text="LIVE-OK")
                return
            await asyncio.sleep(0.02)

    task = asyncio.create_task(reply())
    result = await probe(gemini.url, "k", "gemini-3.8-live", "Kore", timeout=5)
    await task
    assert result["ok"] and result["got_audio"] and "LIVE-OK" in result["text"]

    limited = await FakeGemini(reject_status=429).start()
    result = await probe(limited.url, "k", "gemini-3.8-live", "Kore", timeout=5)
    await limited.stop()
    assert not result["ok"] and result["error"] == "http_429"

    result = await probe("ws://127.0.0.1:9/live", "k", "gemini-3.8-live", "Kore", timeout=3)
    assert not result["ok"] and result["error"] == "connect_failed"


def write_env(path, text, mode=0o600):
    path.write_text(text)
    path.chmod(mode)
    return path


def test_secrets_read_only_named_entries_and_never_echo_values(tmp_path):
    env = write_env(tmp_path / ".env", "OTHER=nope\nGEMINI_API_KEY=gem-value\nTELEGRAM_USERBOT_API_ID=12345\nTELEGRAM_USERBOT_API_HASH='abc'\n# GOOGLE_API_KEY=commented\n")
    assert parse_env_file(env, ("GEMINI_API_KEY",)) == {"GEMINI_API_KEY": "gem-value"}
    assert gemini_key(env, environ={}) == "gem-value"
    assert gemini_key(env, environ={"GOOGLE_API_KEY": "g-first"}) == "g-first"
    assert telegram_api(env) == (12345, "abc")
    empty = write_env(tmp_path / "e.env", "OTHER=1\n")
    with pytest.raises(SecretError) as err:
        gemini_key(empty, environ={})
    assert "GOOGLE_API_KEY" in str(err.value) and "1" not in str(err.value).replace("GOOGLE_API_KEY", "").replace("GEMINI_API_KEY", "")
    loose = write_env(tmp_path / "loose.env", "GEMINI_API_KEY=v\n", 0o644)
    with pytest.raises(SecretError, match="mode 600"):
        parse_env_file(loose, ("GEMINI_API_KEY",))
    link = tmp_path / "link.env"
    link.symlink_to(env)
    with pytest.raises(SecretError):
        parse_env_file(link, ("GEMINI_API_KEY",))
    keys = write_env(tmp_path / "team.env", "TEAM_API_KEY_ARIA=aria-secret\nTEAM_API_KEY_FORGE=forge-secret\n")
    assert team_key(keys, "TEAM_API_KEY_ARIA") == "aria-secret"
    with pytest.raises(SecretError) as err:
        team_key(keys, "TEAM_API_KEY_NOPE")
    assert "secret" not in str(err.value)
