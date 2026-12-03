"""Call transport: the seam between the call manager and Telegram. FakeTransport lives in the tests."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Awaitable, Callable, Optional, Protocol

log = logging.getLogger("tgvoice.transport")

INCOMING_RECOGNISE_S = 5.0


class CallError(Exception):
    pass


class CallRejected(CallError):
    pass


class CallNoAnswer(CallError):
    pass


class CallTransport(Protocol):
    account_id: int
    inbound_rate: int
    on_audio: Optional[Callable[[bytes], None]]
    on_hangup: Optional[Callable[[], None]]

    async def start(self) -> None: ...
    async def place_call(self, user_id: int, ring_timeout_s: int) -> None: ...
    async def answer_call(self, incoming, timeout_s: int) -> None: ...
    async def send_audio(self, pcm: bytes) -> None: ...
    async def hangup(self) -> None: ...
    async def send_message(self, user_id: int, text: str) -> None: ...
    async def close(self) -> None: ...


class PyTgCallsTransport:
    """Telethon file session (the existing main.session) + py-tgcalls 3.x for a 1:1 call. Never signs in."""

    def __init__(self, session_path: Path, api_id: int, api_hash: str, *, in_rate: int = 16000, out_rate: int = 24000):
        self._session_path = session_path
        self._api_id = api_id
        self._api_hash = api_hash
        self.in_rate = in_rate
        self.out_rate = out_rate
        self.inbound_rate = in_rate
        self.account_id = 0
        self.on_audio: Optional[Callable[[bytes], None]] = None
        self.on_hangup: Optional[Callable[[], None]] = None
        self._client = None
        self._calls = None
        self._peer: Optional[int] = None
        self._incoming_seen: Optional[asyncio.Event] = None
        self._incoming_peer: Optional[int] = None
        self._device = None
        self.inbound_frames = 0
        self.inbound_devices: dict[str, int] = {}

    async def start(self) -> None:
        from telethon import TelegramClient
        from pytgcalls import PyTgCalls
        from pytgcalls import filters as fl
        from pytgcalls.types import ChatUpdate, Device, Direction

        if self._session_path.is_symlink() or not self._session_path.is_file():
            raise CallError("the Telegram session file is missing")
        self._client = TelegramClient(str(self._session_path), self._api_id, self._api_hash)
        await self._client.connect()
        if not await self._client.is_user_authorized():
            raise CallError("the Telegram session is not authorized; this sidecar never signs in")
        me = await self._client.get_me()
        self.account_id = int(getattr(me, "id", 0) or 0)
        self._calls = PyTgCalls(self._client)
        self._device = Device.MICROPHONE

        @self._calls.on_update(fl.stream_frame(directions=Direction.INCOMING, devices=Device.MICROPHONE | Device.SPEAKER))
        async def _frames(_, update):
            for frame in update.frames:
                self.inbound_frames += 1
                name = getattr(update.device, "name", str(update.device))
                self.inbound_devices[name] = self.inbound_devices.get(name, 0) + 1
                if self.on_audio is not None:
                    self.on_audio(bytes(frame.frame))

        @self._calls.on_update(fl.chat_update(ChatUpdate.Status.INCOMING_CALL))
        async def _incoming(_, update):
            if self._incoming_seen is not None and update.chat_id == self._incoming_peer:
                self._incoming_seen.set()

        @self._calls.on_update(fl.chat_update(ChatUpdate.Status.LEFT_CALL))
        async def _left(_, update):
            if self._peer is not None and update.chat_id == self._peer and self.on_hangup is not None:
                self.on_hangup()

        await self._calls.start()

    async def place_call(self, user_id: int, ring_timeout_s: int) -> None:
        from pytgcalls.exceptions import CallBusy, CallDeclined, CallDiscarded, TimedOutAnswer
        from pytgcalls.types import CallConfig, ExternalMedia, MediaStream, RecordStream
        from pytgcalls.types.raw import AudioParameters

        assert self._calls is not None
        self._peer = user_id
        stream = MediaStream(ExternalMedia.AUDIO, AudioParameters(bitrate=self.out_rate, channels=1))
        try:
            await self._calls.play(user_id, stream, CallConfig(timeout=ring_timeout_s))
        except TimedOutAnswer:
            raise CallNoAnswer("the owner did not answer") from None
        except (CallDeclined, CallBusy, CallDiscarded):
            raise CallRejected("the call was declined or the owner is busy") from None
        await self._calls.record(user_id, RecordStream(audio=True, audio_parameters=AudioParameters(bitrate=self.in_rate, channels=1)))

    async def answer_call(self, incoming, timeout_s: int) -> None:
        """Answer the ringing call. This client connected after the call began, so the adapter's copy of the
        ring is fed to py-tgcalls' own update handler; its play() then accepts the call and runs the key exchange."""
        from pytgcalls.exceptions import CallBusy, CallDeclined, CallDiscarded, TimedOutAnswer
        from pytgcalls.types import CallConfig, ExternalMedia, MediaStream, RecordStream
        from pytgcalls.types.raw import AudioParameters
        from telethon.events import Raw

        assert self._calls is not None and self._client is not None
        user_id = incoming.caller_id
        self._peer = user_id
        self._incoming_peer = user_id
        self._incoming_seen = asyncio.Event()
        fed = 0
        for callback, event in self._client.list_event_handlers():
            if isinstance(event, Raw):
                await callback(incoming.update)
                fed += 1
        if not fed:
            raise CallError("py-tgcalls did not register an update handler")
        try:
            await asyncio.wait_for(self._incoming_seen.wait(), INCOMING_RECOGNISE_S)
        except asyncio.TimeoutError:
            raise CallError("the ring was not recognised as an incoming call") from None
        stream = MediaStream(ExternalMedia.AUDIO, AudioParameters(bitrate=self.out_rate, channels=1))
        try:
            await self._calls.play(user_id, stream, CallConfig(timeout=timeout_s))
        except (TimedOutAnswer, CallDeclined, CallBusy, CallDiscarded):
            raise CallNoAnswer("the caller hung up before the call could be answered") from None
        await self._calls.record(user_id, RecordStream(audio=True, audio_parameters=AudioParameters(bitrate=self.in_rate, channels=1)))

    async def send_audio(self, pcm: bytes) -> None:
        if self._calls is None or self._peer is None:
            return
        await self._calls.send_frame(self._peer, self._device, pcm)

    async def hangup(self) -> None:
        if self._calls is None or self._peer is None:
            return
        peer, self._peer = self._peer, None
        try:
            await self._calls.leave_call(peer)
        except Exception as exc:
            log.warning("leave_call: %s", type(exc).__name__)

    async def send_message(self, user_id: int, text: str) -> None:
        if self._client is None:
            raise CallError("not connected")
        await self._client.send_message(user_id, text)

    async def close(self) -> None:
        peer, self._peer = self._peer, None
        if self._calls is not None and peer is not None:
            try:
                await self._calls.leave_call(peer)
            except Exception:
                pass
        self._calls = None
        client, self._client = self._client, None
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect() or asyncio.sleep(0), 10)
            except Exception:
                pass
