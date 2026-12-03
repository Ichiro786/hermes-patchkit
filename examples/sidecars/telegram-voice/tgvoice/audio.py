"""PCM16 helpers: level detection, resampling fallback, paced playback into the call."""
from __future__ import annotations

import asyncio
import time
from typing import Awaitable, Callable, Optional

import numpy as np


def pcm_rms(pcm: bytes) -> float:
    if len(pcm) < 2:
        return 0.0
    samples = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype="<i2").astype(np.float64)
    return float(np.sqrt(np.mean(samples * samples))) if samples.size else 0.0


def resample_pcm16(pcm: bytes, src: int, dst: int) -> bytes:
    if src == dst or not pcm:
        return pcm
    samples = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype="<i2").astype(np.float64)
    if samples.size == 0:
        return b""
    if dst < src:
        width = max(3, int(round(src / dst)) * 2 + 1)
        kernel = np.hanning(width)
        kernel /= kernel.sum()
        samples = np.convolve(samples, kernel, mode="same")
    count = int(round(samples.size * dst / src))
    positions = np.linspace(0, samples.size - 1, num=count)
    out = np.interp(positions, np.arange(samples.size), samples)
    return np.clip(np.rint(out), -32768, 32767).astype("<i2").tobytes()


class SpeechDetector:
    """Energy based owner-speech detector with an adaptive noise floor."""

    def __init__(self, floor: float = 250.0, ratio: float = 3.0, hangover_ms: int = 300, clock=time.monotonic):
        self.floor = floor
        self.noise = floor / ratio
        self.ratio = ratio
        self.hangover = hangover_ms / 1000.0
        self.clock = clock
        self.active = False
        self.last_speech_at: Optional[float] = None
        self.speech_ended_at: Optional[float] = None
        self.speech_started_at: Optional[float] = None

    def feed(self, pcm: bytes) -> tuple[bool, bool]:
        """Returns (started, ended) transitions for this frame."""
        now = self.clock()
        level = pcm_rms(pcm)
        threshold = max(self.floor, self.noise * self.ratio)
        loud = level >= threshold
        if not loud:
            self.noise = 0.95 * self.noise + 0.05 * level
        started = ended = False
        if loud:
            self.last_speech_at = now
            if not self.active:
                self.active = True
                self.speech_started_at = now
                started = True
        elif self.active and self.last_speech_at is not None and now - self.last_speech_at >= self.hangover:
            self.active = False
            self.speech_ended_at = self.last_speech_at
            ended = True
        return started, ended


class OutboundPlayer:
    """Plays model audio into the call in real time and tells you when it has drained."""

    def __init__(
        self,
        send: Callable[[bytes], Awaitable[None]],
        rate: int = 24000,
        frame_ms: int = 10,
        clock=time.monotonic,
        sleep=asyncio.sleep,
    ):
        self.send = send
        self.rate = rate
        self.frame_bytes = rate * 2 * frame_ms // 1000
        self.frame_s = frame_ms / 1000.0
        self.clock = clock
        self.sleep = sleep
        self._buf = bytearray()
        self._wake = asyncio.Event()
        self._drained = asyncio.Event()
        self._drained.set()
        self._task: Optional[asyncio.Task] = None
        self._next = 0.0
        self.first_frame_at: Optional[float] = None
        self.last_frame_at: Optional[float] = None
        self.frames_sent = 0
        self.send_errors = 0
        self.on_first_frame: Optional[Callable[[float], None]] = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run(), name="tgv-outbound")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    @property
    def buffered_ms(self) -> float:
        return len(self._buf) / 2 / self.rate * 1000.0

    def push(self, pcm: bytes) -> None:
        if not pcm:
            return
        self._buf.extend(pcm)
        self._drained.clear()
        self._wake.set()

    def clear(self) -> None:
        self._buf.clear()
        self._drained.set()

    async def wait_drained(self, timeout: Optional[float] = None) -> bool:
        try:
            await asyncio.wait_for(self._drained.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while self._buf:
                frame = bytes(self._buf[: self.frame_bytes])
                del self._buf[: self.frame_bytes]
                if len(frame) < self.frame_bytes:
                    frame += b"\x00" * (self.frame_bytes - len(frame))
                now = self.clock()
                if self._next < now - 0.1:
                    self._next = now
                delay = self._next - now
                if delay > 0:
                    await self.sleep(delay)
                try:
                    await self.send(frame)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self.send_errors += 1
                self._next += self.frame_s
                self.frames_sent += 1
                self.last_frame_at = self.clock()
                if self.first_frame_at is None:
                    self.first_frame_at = self.last_frame_at
                    if self.on_first_frame:
                        self.on_first_frame(self.first_frame_at)
            if not self._buf:
                self._drained.set()
