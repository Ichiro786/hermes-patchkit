"""Gemini Live (BidiGenerateContent websocket) client: setup, audio, tools, resumption."""
from __future__ import annotations

import asyncio
import base64
import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

import aiohttp


class LiveError(Exception):
    """Carries a classification, never the key or the raw server payload."""

    def __init__(self, kind: str, detail: str = ""):
        super().__init__(f"{kind}: {detail}" if detail else kind)
        self.kind = kind


@dataclass
class LiveEvent:
    kind: str
    data: Any = None


@dataclass
class Parsed:
    events: list = field(default_factory=list)
    resume_handle: Optional[str] = None
    go_away_s: Optional[float] = None
    turn_complete: bool = False
    setup_complete: bool = False


@dataclass
class LiveSetup:
    model: str
    voice: str
    system_instruction: str
    functions: list = field(default_factory=list)
    pause_ms: int = 600
    speech_language: str = ""
    overrides: dict = field(default_factory=dict)

    def message(self, handle: Optional[str] = None) -> dict:
        setup: dict = {
            "model": f"models/{self.model}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self.voice}}},
            },
            "systemInstruction": {"parts": [{"text": self.system_instruction}]},
            "inputAudioTranscription": {},
            "outputAudioTranscription": {},
            "realtimeInputConfig": {
                "automaticActivityDetection": {"silenceDurationMs": self.pause_ms},
                "activityHandling": "START_OF_ACTIVITY_INTERRUPTS",
            },
            "contextWindowCompression": {"slidingWindow": {}},
            "sessionResumption": {"handle": handle} if handle else {},
        }
        if self.speech_language:
            setup["generationConfig"]["speechConfig"]["languageCode"] = self.speech_language
        if self.functions:
            setup["tools"] = [{"functionDeclarations": self.functions}]
        if self.overrides:
            _merge(setup, self.overrides)
        return {"setup": setup}


def _merge(base: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge(base[key], value)
        else:
            base[key] = value


def _seconds(value: Any) -> float:
    match = re.fullmatch(r"\s*([0-9.]+)s\s*", str(value or ""))
    return float(match.group(1)) if match else 0.0


def parse_server_message(msg: dict) -> Parsed:
    out = Parsed()
    if "setupComplete" in msg:
        out.setup_complete = True
    content = msg.get("serverContent")
    if isinstance(content, dict):
        if content.get("interrupted") is True:
            out.events.append(LiveEvent("interrupted"))
        for part in (content.get("modelTurn") or {}).get("parts") or []:
            data = (part.get("inlineData") or {}).get("data")
            if data:
                out.events.append(LiveEvent("audio", base64.b64decode(data)))
        text = (content.get("inputTranscription") or {}).get("text")
        if text:
            out.events.append(LiveEvent("input_text", text))
        text = (content.get("outputTranscription") or {}).get("text")
        if text:
            out.events.append(LiveEvent("output_text", text))
        if content.get("turnComplete") is True:
            out.turn_complete = True
            out.events.append(LiveEvent("turn_complete"))
    for call in (msg.get("toolCall") or {}).get("functionCalls") or []:
        out.events.append(
            LiveEvent("tool_call", {"id": call.get("id", ""), "name": call.get("name", ""), "args": call.get("args") or {}})
        )
    ids = (msg.get("toolCallCancellation") or {}).get("ids")
    if ids:
        out.events.append(LiveEvent("tool_cancel", list(ids)))
    update = msg.get("sessionResumptionUpdate") or {}
    if update.get("resumable") is True and update.get("newHandle"):
        out.resume_handle = update["newHandle"]
    if "goAway" in msg:
        out.go_away_s = _seconds((msg["goAway"] or {}).get("timeLeft"))
    return out


class LiveSession:
    def __init__(
        self,
        url: str,
        api_key: str,
        setup: LiveSetup,
        *,
        connect_timeout: float = 15.0,
        max_reconnects: int = 3,
        http: Optional[aiohttp.ClientSession] = None,
    ):
        self._url = url
        self._key = api_key
        self.setup = setup
        self._timeout = connect_timeout
        self._max_reconnects = max_reconnects
        self._http = http
        self._own_http = http is None
        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._outbox: asyncio.Queue = asyncio.Queue()
        self._backlog: deque = deque()
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self.events: asyncio.Queue = asyncio.Queue()
        self.resume_handle: Optional[str] = None
        self.resumes = 0
        self.closed_reason: Optional[str] = None

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._ws.closed

    async def start(self) -> None:
        if self._http is None:
            self._http = aiohttp.ClientSession()
        self._ws = await self._open(None)
        self._task = asyncio.get_running_loop().create_task(self._run(), name="tgv-live")

    async def stop(self) -> None:
        self._stopping = True
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        ws, self._ws = self._ws, None
        if ws is not None and not ws.closed:
            await ws.close()
        if self._own_http and self._http is not None:
            await self._http.close()
            self._http = None

    async def _open(self, handle: Optional[str]) -> aiohttp.ClientWebSocketResponse:
        assert self._http is not None
        try:
            ws = await self._http.ws_connect(
                self._url,
                headers={"x-goog-api-key": self._key},
                timeout=aiohttp.ClientWSTimeout(ws_close=self._timeout, ws_receive=None)
                if hasattr(aiohttp, "ClientWSTimeout")
                else self._timeout,
                max_msg_size=0,
                heartbeat=20,
            )
        except aiohttp.WSServerHandshakeError as exc:
            raise LiveError(f"http_{exc.status}") from None
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise LiveError("connect_failed", type(exc).__name__) from None
        try:
            await ws.send_str(json.dumps(self.setup.message(handle)))
            deadline = asyncio.get_running_loop().time() + self._timeout
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise LiveError("setup_timeout")
                frame = await asyncio.wait_for(ws.receive(), remaining)
                if frame.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                    try:
                        data = json.loads(frame.data)
                    except ValueError:
                        continue
                    if parse_server_message(data).setup_complete:
                        return ws
                elif frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                    raise LiveError(f"closed_during_setup_{ws.close_code}")
                elif frame.type == aiohttp.WSMsgType.ERROR:
                    raise LiveError("socket_error")
        except asyncio.TimeoutError:
            await ws.close()
            raise LiveError("setup_timeout") from None
        except LiveError:
            await ws.close()
            raise

    def send_audio(self, pcm16_16k: bytes) -> None:
        if not self.connected or not pcm16_16k:
            return
        msg = {"realtimeInput": {"audio": {"data": base64.b64encode(pcm16_16k).decode(), "mimeType": "audio/pcm;rate=16000"}}}
        self._outbox.put_nowait(("audio", json.dumps(msg)))

    def _control(self, msg: dict) -> None:
        self._outbox.put_nowait(("control", json.dumps(msg)))

    def send_text(self, text: str) -> None:
        self._control({"realtimeInput": {"text": text}})

    def send_tool_response(self, call_id: str, name: str, response: dict) -> None:
        self._control({"toolResponse": {"functionResponses": [{"id": call_id, "name": name, "response": response}]}})

    async def _pump(self, ws: aiohttp.ClientWebSocketResponse) -> str:
        loop = asyncio.get_running_loop()
        while self._backlog:
            text = self._backlog.popleft()
            try:
                await ws.send_str(text)
            except Exception:
                self._backlog.appendleft(text)
                return "send_failed"
        leave_at: Optional[float] = None
        reader = loop.create_task(ws.receive())
        getter = loop.create_task(self._outbox.get())
        try:
            while True:
                timeout = None if leave_at is None else max(0.0, leave_at - loop.time())
                done, _ = await asyncio.wait({reader, getter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    return "go_away"
                if getter in done:
                    kind, text = getter.result()
                    try:
                        await ws.send_str(text)
                    except Exception:
                        if kind == "control":
                            self._backlog.append(text)
                        return "send_failed"
                    getter = loop.create_task(self._outbox.get())
                if reader in done:
                    frame = reader.result()
                    if frame.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        try:
                            parsed = parse_server_message(json.loads(frame.data))
                        except ValueError:
                            parsed = Parsed()
                        if parsed.resume_handle:
                            self.resume_handle = parsed.resume_handle
                        for event in parsed.events:
                            self.events.put_nowait(event)
                        if parsed.go_away_s is not None:
                            leave_at = loop.time() + max(0.0, parsed.go_away_s - 1.0)
                        if leave_at is not None and parsed.turn_complete:
                            return "go_away"
                    elif frame.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                        return f"closed_{ws.close_code}"
                    elif frame.type == aiohttp.WSMsgType.ERROR:
                        return "socket_error"
                    reader = loop.create_task(ws.receive())
        finally:
            for task in (reader, getter):
                if not task.done():
                    task.cancel()

    async def _run(self) -> None:
        reconnects = 0
        while not self._stopping:
            ws = self._ws
            assert ws is not None
            reason = await self._pump(ws)
            if self._stopping:
                return
            if not ws.closed:
                await ws.close()
            if not self.resume_handle:
                self._finish(f"dropped_without_resume_handle ({reason})")
                return
            while True:
                if reconnects >= self._max_reconnects:
                    self._finish(f"resume_failed ({reason})")
                    return
                reconnects += 1
                try:
                    self._ws = await self._open(self.resume_handle)
                    break
                except LiveError:
                    await asyncio.sleep(min(2.0, 0.3 * reconnects))
            self.resumes += 1
            self.events.put_nowait(LiveEvent("resumed", self.resumes))

    def _finish(self, reason: str) -> None:
        self.closed_reason = reason
        self.events.put_nowait(LiveEvent("closed", reason))


async def probe(url: str, api_key: str, model: str, voice: str, timeout: float = 30.0) -> dict:
    """Open a Live session, send one text turn, report only the outcome class."""
    setup = LiveSetup(model=model, voice=voice, system_instruction="Reply exactly as the user asks.", pause_ms=600)
    session = LiveSession(url, api_key, setup, connect_timeout=15.0)
    result = {"ok": False, "got_audio": False, "text": "", "error": None}
    try:
        await session.start()
        session.send_text("Reply with exactly: LIVE-OK")
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                result["error"] = "timeout"
                break
            event = await asyncio.wait_for(session.events.get(), remaining)
            if event.kind == "audio":
                result["got_audio"] = True
            elif event.kind == "output_text":
                result["text"] += event.data
            elif event.kind == "turn_complete":
                break
            elif event.kind == "closed":
                result["error"] = event.data
                break
        result["ok"] = result["error"] is None and ("LIVE-OK" in result["text"].upper().replace(" ", "") or result["got_audio"])
    except LiveError as exc:
        result["error"] = exc.kind
    except asyncio.TimeoutError:
        result["error"] = "timeout"
    finally:
        await session.stop()
    return result
