from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
from pathlib import Path

import numpy as np
import pytest
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True

from tgvoice.call_manager import CallManager  # noqa: E402
from tgvoice.config import Config  # noqa: E402
from tgvoice.gemini_live import LiveSession  # noqa: E402
from tgvoice.handoff import Handoff  # noqa: E402
from tgvoice.hermes_client import HermesError  # noqa: E402
from tgvoice.transport import CallError, CallNoAnswer, CallRejected  # noqa: E402

OWNER = 1000000001
SPARE = 1000000002


async def until(predicate, timeout=5.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(step)
    return False


def tone(ms: int, rate: int = 16000, amp: int = 9000) -> bytes:
    n = rate * ms // 1000
    t = np.arange(n) / rate
    return (amp * np.sin(2 * np.pi * 440 * t)).astype("<i2").tobytes()


def quiet(ms: int, rate: int = 16000) -> bytes:
    return b"\x00\x00" * (rate * ms // 1000)


class FakeGemini:
    def __init__(self, *, resumable: bool = True, reject_status: int | None = None):
        self.resumable = resumable
        self.reject_status = reject_status
        self.request_headers: list[dict] = []
        self.request_queries: list[str] = []
        self.setups: list[dict] = []
        self.received: list[dict] = []
        self.connections = 0
        self.ws = None
        self.url = ""
        self._runner = None

    async def start(self):
        app = web.Application()
        app.router.add_get("/live", self._handler)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/live"
        return self

    async def stop(self):
        if self._runner:
            await self._runner.cleanup()

    async def _handler(self, request):
        if self.reject_status:
            return web.Response(status=self.reject_status)
        self.request_headers.append(dict(request.headers))
        self.request_queries.append(request.query_string)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.connections += 1
        self.ws = ws
        first = await ws.receive()
        self.setups.append(json.loads(first.data))
        await ws.send_str(json.dumps({"setupComplete": {}}))
        if self.resumable:
            await ws.send_str(json.dumps({"sessionResumptionUpdate": {"newHandle": f"h{self.connections}", "resumable": True}}))
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                self.received.append(json.loads(msg.data))
        return ws

    async def send(self, obj: dict):
        await self.ws.send_str(json.dumps(obj))

    async def say(self, ms: int = 200, text: str = "", complete: bool = True):
        pcm = b"\x01\x00" * (24000 * ms // 1000)
        content = {"modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(pcm).decode()}}]}}
        if text:
            content["outputTranscription"] = {"text": text}
        await self.send({"serverContent": content})
        if complete:
            await self.send({"serverContent": {"turnComplete": True}})

    async def heard(self, text: str):
        await self.send({"serverContent": {"inputTranscription": {"text": text}}})

    async def call_tool(self, cid: str, name: str, args: dict):
        await self.send({"toolCall": {"functionCalls": [{"id": cid, "name": name, "args": args}]}})

    async def cancel_tool(self, cid: str):
        await self.send({"toolCallCancellation": {"ids": [cid]}})

    async def drop(self):
        await self.ws.close()

    def texts(self) -> list[str]:
        return [m["realtimeInput"]["text"] for m in self.received if "text" in m.get("realtimeInput", {})]

    def audio_chunks(self) -> int:
        return sum(1 for m in self.received if "audio" in m.get("realtimeInput", {}))

    def tool_responses(self) -> list[dict]:
        out = []
        for m in self.received:
            out.extend(m.get("toolResponse", {}).get("functionResponses", []))
        return out


class FakeTransport:
    def __init__(self, *, account_id: int = SPARE, outcome: str = "answer", ring_s: float = 0.05, inbound_rate: int = 16000):
        self.account_id = account_id
        self.outcome = outcome
        self.ring_s = ring_s
        self.inbound_rate = inbound_rate
        self.on_audio = None
        self.on_hangup = None
        self.started = False
        self.placed_user = None
        self.answered = None
        self.sent: list[bytes] = []
        self.messages: list[tuple[int, str]] = []
        self.hung_up = False
        self.closed = False
        self.inbound_frames = 0
        self.inbound_devices: dict = {}
        self.start_error: Exception | None = None

    async def start(self):
        if self.start_error:
            raise self.start_error
        self.started = True

    async def place_call(self, user_id, ring_timeout_s):
        self.placed_user = user_id
        await asyncio.sleep(self.ring_s)
        if self.outcome == "no_answer":
            raise CallNoAnswer("the owner did not answer")
        if self.outcome == "rejected":
            raise CallRejected("declined")
        if self.outcome == "error":
            raise CallError("signalling failed")

    async def answer_call(self, incoming, timeout_s):
        self.answered = incoming
        await asyncio.sleep(self.ring_s)
        if self.outcome == "no_answer":
            raise CallNoAnswer("the caller hung up before the call could be answered")
        if self.outcome == "error":
            raise CallError("could not accept")

    async def send_audio(self, pcm):
        self.sent.append(pcm)

    async def hangup(self):
        self.hung_up = True

    async def send_message(self, user_id, text):
        self.messages.append((user_id, text))

    async def close(self):
        self.closed = True

    def feed(self, pcm: bytes):
        self.inbound_frames += 1
        if self.on_audio:
            self.on_audio(pcm)

    def owner_hangup(self):
        if self.on_hangup:
            self.on_hangup()

    async def owner_says(self, ms: int = 400, tail_ms: int = 450):
        for _ in range(ms // 20):
            self.feed(tone(20))
            await asyncio.sleep(0.02)
        for _ in range(tail_ms // 20):
            self.feed(quiet(20))
            await asyncio.sleep(0.02)


class FakeHermes:
    def __init__(self, answer: str = "You have two meetings tomorrow.", delay: float = 0.05, error: str | None = None):
        self.answer = answer
        self.delay = delay
        self.error = error
        self.calls: list[tuple] = []
        self.instructions: list[str] = []
        self.hidden: list[str] = []
        self.hide_error: Exception | None = None
        self.cancelled = 0

    async def run(self, text, instructions, session_id, timeout_s):
        self.calls.append((text, session_id))
        self.instructions.append(instructions)
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if self.error:
            raise HermesError(self.error)
        return self.answer


    async def hide_session(self, session_id):
        if self.hide_error:
            raise self.hide_error
        self.hidden.append(session_id)


class FakeWriter:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.records: list[tuple[str, str]] = []

    async def record(self, session_id, text):
        self.records.append((session_id, text))
        return self.ok


class FakeSummarizer:
    def __init__(self, text: str = "They tested the call and discussed the voice pace.", error: Exception | None = None):
        self.text = text
        self.error = error
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, reason, transcript, owner="the owner"):
        self.calls.append((reason, transcript))
        if self.error:
            raise self.error
        return self.text


class FakeFlag:
    def __init__(self, value: bool = True):
        self.value = value
        self.history: list[bool] = []

    def get(self) -> bool:
        return self.value

    def set(self, value: bool) -> None:
        self.value = value
        self.history.append(value)


@pytest.fixture
async def gemini():
    server = await FakeGemini().start()
    yield server
    await server.stop()


@pytest.fixture
def cfg(tmp_path) -> Config:
    home = tmp_path / "aria"
    (home / "telegram_userbot").mkdir(parents=True)
    return Config(
        owner_id=OWNER,
        expected_account_id=SPARE,
        owner_name="Sam",
        assistant_name="Aria",
        hermes_profile="aria",
        answer_incoming=True,
        incoming_settle_s=0.05,
        incoming_cooldown_s=0.5,
        profile_home=home,
        data_dir=tmp_path / "data",
        ring_timeout_s=2,
        max_call_s=30,
        silence_hangup_s=5,
        pause_ms=100,
        hangup_grace_s=0.3,
        hermes_timeout_s=2,
        summary_timeout_s=2,
        lock_wait_s=1.0,
        out_frame_ms=10,
    )


@pytest.fixture
def flag() -> FakeFlag:
    return FakeFlag(True)


@pytest.fixture
def handoff(cfg, flag) -> Handoff:
    return Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=cfg.lock_wait_s, poll_s=0.05)


@pytest.fixture
def rig(cfg, handoff, gemini):
    class Rig:
        pass

    r = Rig()
    r.cfg, r.handoff, r.gemini = cfg, handoff, gemini
    r.transport = FakeTransport()
    r.hermes = FakeHermes()
    r.managers = []

    def make(transport=None, hermes=None, live_url=None, summarizer=None, writer=None):
        r.transport = transport or r.transport
        r.hermes = hermes or r.hermes
        url = live_url or gemini.url
        manager = CallManager(
            cfg, handoff, lambda: r.transport, lambda setup: LiveSession(url, "test-key", setup, connect_timeout=2, max_reconnects=2), r.hermes, tick_s=0.05,
            summarizer=summarizer, writer=writer,
        )
        r.managers.append(manager)
        return manager

    r.make = make
    return r
