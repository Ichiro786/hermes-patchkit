"""One call at a time: handoff, ring, Gemini Live bridge, tools, watchdogs, summary, teardown."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from .audio import OutboundPlayer, SpeechDetector, resample_pcm16
from .config import Config
from .gemini_live import LiveError, LiveSetup
from .handoff import Handoff, HandoffError
from .hermes_client import HermesError
from .incoming import Incoming
from .thread import Thread
from .secrets import SecretError
from .transport import CallError, CallNoAnswer, CallRejected

log = logging.getLogger("tgvoice.call")

OWNER_FAREWELL = re.compile(r"\b(good\s?bye|bye|that'?s all|i'?m done|hang up|talk (to you )?later|see you|speak later)\b", re.I)
ASSISTANT_FAREWELL = re.compile(r"\b(good\s?bye|bye|talk soon|take care|speak soon|until next time)\b", re.I)

ASK_HERMES = {
    "name": "ask_hermes",
    "behavior": "BLOCKING",
    "description": (
        "Hand a real task or question to the assistant's main brain (calendar, memory, tools, lookups, anything "
        "beyond small talk) and wait for the answer. Tell the owner you are checking before you call it."
    ),
    "parameters": {
        "type": "object",
        "properties": {"request": {"type": "string", "description": "What to do or find out, in plain words."}},
        "required": ["request"],
    },
}
END_CALL = {
    "name": "end_call",
    "behavior": "BLOCKING",
    "description": "Hang up after you have said goodbye. Use it when the owner says they are done or asks you to hang up.",
    "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}},
}


class Busy(Exception):
    pass


class Cooldown(Exception):
    pass


class _Failed(Exception):
    pass


def _iso(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


@dataclass
class CallRecord:
    id: str
    reason: str
    details: str
    status: str = "queued"
    created_at: float = field(default_factory=time.time)
    placed_at: Optional[float] = None
    answered_at: Optional[float] = None
    ended_at: Optional[float] = None
    end_reason: str = ""
    ended_by: str = ""
    summary_sent: bool = False
    transcript: list = field(default_factory=list)
    metrics: dict = field(default_factory=dict)
    delay_s: float = 0.0
    source: str = "tool"
    status_for_note: str = ""

    def public(self) -> dict:
        return {
            "id": self.id,
            "status": self.status,
            "reason": self.reason,
            "source": self.source,
            "started_at": _iso(self.placed_at or self.created_at),
            "answered_at": _iso(self.answered_at),
            "ended_at": _iso(self.ended_at),
            "end_reason": self.end_reason,
            "ended_by": self.ended_by,
            "summary_sent": self.summary_sent,
            "transcript": list(self.transcript),
            "metrics": dict(self.metrics),
        }


class _Active:
    def __init__(self, record: CallRecord, loop: asyncio.AbstractEventLoop):
        self.record = record
        self.loop = loop
        self.scratch_used = False
        self.done = asyncio.Event()
        self.ended_by = ""
        self.end_reason = ""
        self.end_status = "completed"
        self.transport = None
        self.live = None
        self.player: Optional[OutboundPlayer] = None
        self.detector = SpeechDetector()
        self.tools: dict[str, asyncio.Task] = {}
        self.tasks: list[asyncio.Task] = []
        self.mono_answered = 0.0
        self.last_owner_speech = 0.0
        self.last_model_audio = 0.0
        self.last_tool_end = 0.0
        self.running_tools = 0
        self.tools_since_speech = 0
        self.hangup_pending = False
        self.pending_ready_at: Optional[float] = None
        self.model_turn_done = True
        self.reply_wait_since: Optional[float] = None
        self.open_role: Optional[str] = None
        self.placed = False
        self.incoming: Optional[Incoming] = None

    def finish(self, ended_by: str, reason: str, status: str = "completed") -> None:
        if self.done.is_set():
            return
        self.ended_by, self.end_reason, self.end_status = ended_by, reason, status
        self.done.set()


class CallManager:
    def __init__(
        self,
        cfg: Config,
        handoff: Handoff,
        transport_factory: Callable[[], Any],
        live_factory: Callable[[LiveSetup], Any],
        hermes: Any,
        *,
        tick_s: float = 0.25,
        thread: Optional[Thread] = None,
        summarizer: Any = None,
        writer: Any = None,
    ):
        self.cfg = cfg
        self.handoff = handoff
        self.transport_factory = transport_factory
        self.live_factory = live_factory
        self.hermes = hermes
        self.tick_s = tick_s
        self.thread = thread or Thread(cfg.state_db, cfg.thread_key, cfg.thread_context_messages, cfg.thread_context_chars)
        self.summarizer = summarizer
        self.writer = writer
        self._last_placed_at: float = 0.0
        self._last_incoming_at: float = 0.0
        self._active: Optional[_Active] = None
        self._task: Optional[asyncio.Task] = None
        self._records: dict[str, CallRecord] = {}
        self._order: list[str] = []

    @property
    def state(self) -> str:
        if self._active is None:
            return "idle"
        return "in_call" if self._active.record.status == "in_progress" else "calling"

    def get(self, call_id: str) -> Optional[CallRecord]:
        return self._records.get(call_id)

    def recent(self, limit: int = 5) -> list:
        return [self._records[i] for i in reversed(self._order[-max(1, limit):])]

    async def start_call(self, reason: str, details: str = "", delay_s: float = 0.0, source: str = "tool") -> CallRecord:
        if self._active is not None:
            raise Busy("a call is already in progress")
        if source == "missed_call" and time.time() - self._last_placed_at < self.cfg.callback_cooldown_s:
            raise Cooldown("a call was placed moments ago")
        record = CallRecord(id=uuid.uuid4().hex[:12], reason=reason.strip(), details=details.strip())
        record.delay_s = max(0.0, min(60.0, float(delay_s or 0.0)))
        record.source = source
        if record.delay_s:
            record.status = "scheduled"
        self._last_placed_at = time.time()
        self._records[record.id] = record
        self._order.append(record.id)
        self._active = _Active(record, asyncio.get_running_loop())
        self._task = asyncio.get_running_loop().create_task(self._run(self._active), name=f"tgv-call-{record.id}")
        return record

    async def start_incoming(self, incoming: Incoming) -> CallRecord:
        """Answer a ringing call from the owner. Same single-call rule; a short cooldown stops a ring storm."""
        if self._active is not None:
            raise Busy("a call is already in progress")
        now = time.time()
        if now - self._last_incoming_at < self.cfg.incoming_cooldown_s:
            raise Cooldown("an incoming call was handled moments ago")
        record = CallRecord(id=uuid.uuid4().hex[:12], reason="the owner called in", details="")
        record.source = "incoming"
        record.status = "handing_off"
        record.metrics["ring_age_ms_at_start"] = int(max(0.0, now - incoming.date) * 1000)
        self._last_incoming_at = self._last_placed_at = now
        self._records[record.id] = record
        self._order.append(record.id)
        self._active = _Active(record, asyncio.get_running_loop())
        self._active.incoming = incoming
        self._task = asyncio.get_running_loop().create_task(self._run(self._active), name=f"tgv-call-{record.id}")
        return record

    async def hangup(self) -> bool:
        active = self._active
        if active is None:
            return False
        if active.record.status == "scheduled":
            active.finish("api", "cancelled before it was placed", "cancelled")
        else:
            active.finish("api", "hung up by request")
        return True

    async def wait_idle(self, timeout: Optional[float] = None) -> None:
        task = self._task
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout)

    async def shutdown(self) -> None:
        active = self._active
        if active is not None:
            active.finish("error", "sidecar shutting down", "failed")
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, 30)
            except Exception:
                pass

    async def _run(self, call: _Active) -> None:
        rec = call.record
        try:
            if rec.delay_s:
                await self._pause(call, rec.delay_s)
                if call.done.is_set():
                    return
            if call.incoming is not None and self.cfg.incoming_settle_s:
                await self._pause(call, self.cfg.incoming_settle_s)
            rec.status = "handing_off"
            t0 = time.monotonic()
            try:
                await self.handoff.acquire()
            except HandoffError as exc:
                raise _Failed(str(exc)) from None
            rec.metrics["handoff_ms"] = int((time.monotonic() - t0) * 1000)
            t0 = time.monotonic()
            try:
                call.transport = self.transport_factory()
            except SecretError as exc:
                raise _Failed(str(exc)) from None
            try:
                await call.transport.start()
            except CallError as exc:
                raise _Failed(str(exc)) from None
            except Exception as exc:
                raise _Failed(f"could not open the Telegram client ({type(exc).__name__})") from None
            rec.metrics["transport_ms"] = int((time.monotonic() - t0) * 1000)
            if call.transport.account_id == self.cfg.owner_id:
                raise _Failed("the session belongs to the owner account; refusing to call")
            if self.cfg.expected_account_id and call.transport.account_id != self.cfg.expected_account_id:
                raise _Failed("the session account is not the expected spare account")
            try:
                call.live = self.live_factory(self._setup(rec))
            except SecretError as exc:
                raise _Failed(str(exc)) from None
            t0 = time.monotonic()
            try:
                await call.live.start()
            except LiveError as exc:
                raise _Failed(f"voice model unavailable ({exc.kind})") from None
            rec.metrics["live_ms"] = int((time.monotonic() - t0) * 1000)
            rec.status = "ringing"
            rec.placed_at = time.time()
            call.placed = True
            try:
                if call.incoming is not None:
                    age = time.time() - call.incoming.date
                    rec.metrics["ring_age_ms_at_answer"] = int(max(0.0, age) * 1000)
                    if age > self.cfg.incoming_max_age_s + 20:
                        raise _Failed("the call stopped ringing before the assistant was ready")
                    await call.transport.answer_call(call.incoming, max(5, int(self.cfg.incoming_max_age_s + 25 - age)))
                else:
                    await call.transport.place_call(self.cfg.owner_id, self.cfg.ring_timeout_s)
            except CallNoAnswer as exc:
                call.finish("owner", str(exc), "abandoned" if call.incoming is not None else "no_answer")
                return
            except CallRejected as exc:
                call.finish("owner", str(exc), "rejected")
                return
            except CallError as exc:
                raise _Failed(str(exc)) from None
            await self._converse(call)
        except _Failed as exc:
            call.finish("error", str(exc), "failed")
        except asyncio.CancelledError:
            call.finish("error", "call task cancelled", "failed")
            raise
        except Exception as exc:
            log.exception("call failed")
            call.finish("error", f"internal error ({type(exc).__name__})", "failed")
        finally:
            await asyncio.shield(self._teardown(call))

    async def _pause(self, call: _Active, seconds: float) -> None:
        try:
            await asyncio.wait_for(call.done.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def _scratch_session(self, rec: CallRecord) -> str:
        return f"telegram-voice-{rec.id}"

    def _ask_instructions(self) -> str:
        base = "You are answering a live voice call. Reply in one to three short spoken sentences. Do not use markdown."
        try:
            recent = self.thread.context_block(self.cfg.owner_name, self.cfg.assistant_name)
        except Exception:
            recent = ""
        if recent:
            base += f"\n\nRecent Telegram conversation with {self.cfg.owner_name}, for context (oldest first):\n" + recent
        return base

    def _setup(self, rec: CallRecord) -> LiveSetup:
        name = self.cfg.assistant_name
        text = (
            f"You are {name}, {self.cfg.owner_name}'s personal assistant, speaking with them live on a Telegram voice call. "
            "Speak briefly and naturally, one or two sentences at a time, like a person on the phone. "
            "Your manner is composed, courteous and precise, with dry, understated wit. Keep a brisk, natural conversational pace: "
            "speak a little quicker than a formal announcer, get to the point at once, and never drawl, pause for effect or trail off. Never gush or ramble. "
            "For anything beyond small talk (their calendar, memory, tasks, lookups, decisions) say a short phrase "
            "such as 'let me check', then call ask_hermes with a plain request, and read the answer back in your own words. "
            "Never read out secrets, keys, codes or long identifiers. When they say they are done, say goodbye, or ask you to hang up, "
            "say one brief goodbye and you must call end_call in that same turn: you are the one who ends the call. "
            "Never say goodbye without calling end_call. "
            + (
                f"{self.cfg.owner_name} has just called you and you have picked up."
                if rec.source == "incoming"
                else f"This call was started because: {rec.reason}."
            )
        )
        if rec.details:
            text += f" Background: {rec.details}"
        try:
            recent = self.thread.context_block(self.cfg.owner_name, name)
        except Exception:
            recent = ""
        if recent:
            text += (
                f" For continuity, this is your recent Telegram conversation with {self.cfg.owner_name} (oldest first). "
                "Treat it as shared memory and never read it aloud verbatim:\n" + recent
            )
        if self.cfg.voice_instructions:
            text += f" Owner rules: {self.cfg.voice_instructions}"
        return LiveSetup(
            model=self.cfg.model,
            voice=self.cfg.voice,
            system_instruction=text,
            functions=[ASK_HERMES, END_CALL],
            pause_ms=self.cfg.pause_ms,
            speech_language=self.cfg.speech_language,
        )

    async def _converse(self, call: _Active) -> None:
        rec, cfg = call.record, self.cfg
        loop = call.loop
        rec.status = "in_progress"
        rec.answered_at = time.time()
        call.mono_answered = time.monotonic()
        call.last_owner_speech = call.last_model_audio = call.last_tool_end = call.mono_answered
        rec.metrics.update({"reply_delays_ms": [], "ask_hermes_ms": [], "resumes": 0, "ring_ms": int((rec.answered_at - (rec.placed_at or rec.answered_at)) * 1000)})

        call.player = OutboundPlayer(call.transport.send_audio, rate=cfg.out_rate, frame_ms=cfg.out_frame_ms)
        call.player.on_first_frame = lambda t: rec.metrics.setdefault("time_to_first_audio_ms", int((t - call.mono_answered) * 1000))
        call.player.start()

        def on_inbound(pcm: bytes) -> None:
            if call.done.is_set():
                return
            if call.transport.inbound_rate != cfg.in_rate:
                pcm = resample_pcm16(pcm, call.transport.inbound_rate, cfg.in_rate)
            started, ended = call.detector.feed(pcm)
            now = time.monotonic()
            if started:
                call.last_owner_speech = now
                call.pending_ready_at = None
                if call.hangup_pending:
                    call.hangup_pending = False
            if call.detector.active:
                call.last_owner_speech = now
            if ended:
                call.reply_wait_since = now
            call.live.send_audio(pcm)

        call.transport.on_audio = lambda pcm: loop.call_soon_threadsafe(on_inbound, pcm)
        call.transport.on_hangup = lambda: loop.call_soon_threadsafe(call.finish, "owner", "owner hung up")

        call.tasks.append(loop.create_task(self._events(call), name="tgv-events"))
        call.tasks.append(loop.create_task(self._watch(call), name="tgv-watch"))
        owner = cfg.owner_name
        if rec.source == "incoming":
            call.live.send_text(f"The call has just connected: {owner} called you and you picked up. Greet them in one short sentence and ask how you can help.")
        else:
            call.live.send_text(f"The call has just connected and {owner} picked up. Greet them and say why you called.")
        await call.done.wait()

    @staticmethod
    def _farewell_exchange(rec: CallRecord) -> bool:
        """True when the owner just said goodbye and the assistant's last turn is a goodbye too."""
        turns = rec.transcript
        if len(turns) < 2 or turns[-1]["role"] != "assistant" or turns[-2]["role"] != "owner":
            return False
        if "?" in turns[-1]["text"]:
            return False
        return bool(ASSISTANT_FAREWELL.search(turns[-1]["text"]) and OWNER_FAREWELL.search(turns[-2]["text"]))

    async def _events(self, call: _Active) -> None:
        rec = call.record
        live = call.live

        def note(role: str, text: str) -> None:
            if call.open_role == role and rec.transcript:
                rec.transcript[-1]["text"] += text
            else:
                rec.transcript.append({"role": role, "text": text, "t": round(time.monotonic() - call.mono_answered, 1)})
                call.open_role = role

        while not call.done.is_set():
            event = await live.events.get()
            kind = event.kind
            if kind == "audio":
                now = time.monotonic()
                if call.reply_wait_since is not None:
                    rec.metrics["reply_delays_ms"].append(int((now - call.reply_wait_since) * 1000))
                    call.reply_wait_since = None
                call.last_model_audio = now
                call.tools_since_speech = 0
                call.model_turn_done = False
                call.player.push(event.data)
            elif kind == "input_text":
                note("owner", event.data)
            elif kind == "output_text":
                call.model_turn_done = False
                note("assistant", event.data)
            elif kind == "interrupted":
                call.player.clear()
            elif kind == "turn_complete":
                call.model_turn_done = True
                if call.open_role == "assistant":
                    call.open_role = None
                if not call.hangup_pending and self._farewell_exchange(rec):
                    call.hangup_pending = True
                    call.pending_ready_at = None
                    rec.metrics["hangup_via"] = "goodbye_backstop"
            elif kind == "tool_call":
                data = event.data
                call.tools[data["id"]] = call.loop.create_task(self._tool(call, data), name=f"tgv-tool-{data['name']}")
            elif kind == "tool_cancel":
                for cid in event.data:
                    task = call.tools.pop(cid, None)
                    if task is not None:
                        task.cancel()
            elif kind == "resumed":
                rec.metrics["resumes"] = event.data
            elif kind == "closed":
                call.finish("error", f"voice model connection lost ({event.data})", "failed")
                return

    async def _tool(self, call: _Active, data: dict) -> None:
        name, cid, args = data["name"], data["id"], data.get("args") or {}
        live, rec = call.live, call.record
        try:
            if name == "end_call":
                call.hangup_pending = True
                call.pending_ready_at = None
                rec.metrics["hangup_via"] = "end_call_tool"
                live.send_tool_response(cid, name, {"ok": True})
            elif name == "ask_hermes":
                request = str(args.get("request") or "").strip()
                call.tools_since_speech += 1
                if not request:
                    live.send_tool_response(cid, name, {"error": "request was empty"})
                elif call.tools_since_speech > self.cfg.max_silent_tools:
                    live.send_tool_response(cid, name, {"error": "Tell the owner what you are doing before using more tools."})
                else:
                    started = time.monotonic()
                    call.running_tools += 1
                    try:
                        call.scratch_used = True
                        answer = await self.hermes.run(
                            request,
                            self._ask_instructions(),
                            self._scratch_session(rec),
                            self.cfg.hermes_timeout_s,
                        )
                        response: dict = {"answer": answer[:4000]}
                    except HermesError as exc:
                        response = {"error": str(exc)}
                    finally:
                        call.running_tools -= 1
                        call.last_tool_end = time.monotonic()
                        rec.metrics["ask_hermes_ms"].append(int((time.monotonic() - started) * 1000))
                    live.send_tool_response(cid, name, response)
            else:
                live.send_tool_response(cid, name, {"error": f"unknown tool {name}"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("tool %s failed: %s", name, type(exc).__name__)
            live.send_tool_response(cid, name, {"error": "tool failed"})
        finally:
            call.tools.pop(cid, None)

    async def _watch(self, call: _Active) -> None:
        cfg = self.cfg
        while not call.done.is_set():
            await asyncio.sleep(self.tick_s)
            now = time.monotonic()
            if now - call.mono_answered >= cfg.max_call_s:
                call.finish("timeout", "maximum call length reached")
                return
            if call.running_tools == 0:
                idle_since = max(call.last_owner_speech, call.last_model_audio, call.last_tool_end)
                if now - idle_since >= cfg.silence_hangup_s:
                    call.finish("timeout", "nobody spoke for too long")
                    return
            if call.hangup_pending:
                drained = call.player.buffered_ms == 0 and call.model_turn_done
                if not drained:
                    call.pending_ready_at = None
                elif call.pending_ready_at is None:
                    call.pending_ready_at = now
                elif now - call.pending_ready_at >= cfg.hangup_grace_s:
                    call.finish("assistant", "the assistant ended the call")
                    return

    async def _teardown(self, call: _Active) -> None:
        rec = call.record
        rec.status = "ending"
        final_status = call.end_status if call.done.is_set() else "failed"
        for task in call.tasks:
            task.cancel()
        for task in list(call.tools.values()):
            task.cancel()
        await asyncio.gather(*call.tasks, *call.tools.values(), return_exceptions=True)
        if call.player is not None:
            await call.player.stop()
        if call.live is not None:
            await call.live.stop()
        if call.transport is not None:
            call.transport.on_audio = None
            call.transport.on_hangup = None
            if call.placed:
                try:
                    await call.transport.hangup()
                except Exception:
                    pass
        rec.end_reason = call.end_reason or "ended"
        rec.ended_by = call.ended_by or "error"
        rec.ended_at = time.time()
        if rec.answered_at:
            duration = rec.ended_at - rec.answered_at
            rec.metrics["duration_s"] = round(duration, 1)
        if call.player is not None:
            rec.metrics["frames_sent"] = call.player.frames_sent
            rec.metrics["send_errors"] = call.player.send_errors
        if call.transport is not None:
            rec.metrics["inbound_frames"] = getattr(call.transport, "inbound_frames", 0)
            rec.metrics["inbound_devices"] = dict(getattr(call.transport, "inbound_devices", {}) or {})
        summary_text: Optional[str] = None
        if rec.answered_at and final_status == "completed" and self.cfg.send_summary and call.transport is not None:
            try:
                summary_text = await self._summary(call)
                await asyncio.wait_for(call.transport.send_message(self.cfg.owner_id, summary_text), 30)
                rec.summary_sent = True
            except Exception as exc:
                log.warning("summary not sent: %s", type(exc).__name__)
        await self._record_in_thread(call, summary_text, final_status)
        if call.transport is not None:
            try:
                await call.transport.close()
            except Exception:
                pass
        try:
            await self.handoff.release()
        except Exception as exc:
            log.error("handoff release failed: %s", type(exc).__name__)
        rec.status = final_status
        self._persist(rec)
        self._active = None

    def _transcript_text(self, rec: CallRecord) -> str:
        lines = [
            f"{self.cfg.owner_name if m['role'] == 'owner' else self.cfg.assistant_name}: {m['text'].strip()}"
            for m in rec.transcript
            if m["text"].strip()
        ]
        return "\n".join(lines)

    async def _summary(self, call: _Active) -> str:
        rec = call.record
        transcript = self._transcript_text(rec)[-6000:]
        fallback = f"Call summary: {rec.reason}. Duration {rec.metrics.get('duration_s', 0)}s, ended by {rec.ended_by}."
        if not transcript:
            return fallback
        try:
            if self.summarizer is not None:
                text = await asyncio.wait_for(self.summarizer(rec.reason, transcript, self.cfg.owner_name), self.cfg.summary_timeout_s + 5)
            else:
                call.scratch_used = True
                text = await asyncio.wait_for(
                    self.hermes.run(
                        f"Write a two to four sentence summary of this call for {self.cfg.owner_name}, listing any follow-ups. "
                        f"Do not take any actions or use tools.\n\nCall reason: {rec.reason}\n{transcript}",
                        "Summarize only. Plain text, no markdown.",
                        self._scratch_session(rec),
                        self.cfg.summary_timeout_s,
                    ),
                    self.cfg.summary_timeout_s + 5,
                )
            text = text.strip()
            return f"Call summary: {text}" if text else fallback
        except Exception:
            return fallback + "\n" + transcript[-800:]

    def _thread_note(self, rec: CallRecord, summary: Optional[str]) -> str:
        when = _iso(rec.placed_at or rec.created_at) or ""
        head = f"[Voice call record, {when} UTC, id {rec.id}] Outcome: {rec.status_for_note}"
        if rec.metrics.get("duration_s"):
            head += f", {rec.metrics['duration_s']} s, ended by {rec.ended_by}"
        parts = [head, f"Reason for the call: {rec.reason}"]
        if summary:
            parts.append(summary)
        transcript = self._transcript_text(rec)
        if transcript:
            parts.append("Transcript:\n" + transcript[-6000:])
        parts.append("This call and everything said in it is part of this same Telegram conversation.")
        return "\n".join(parts)

    async def _record_in_thread(self, call: _Active, summary: Optional[str], final_status: str) -> None:
        rec = call.record
        rec.metrics["thread_recorded"] = False
        if self.writer is None or not rec.placed_at:
            return
        try:
            sid = self.thread.session_id()
        except Exception:
            sid = None
        if not sid:
            return
        rec.status_for_note = final_status if final_status != "completed" else "completed"
        try:
            ok = await asyncio.wait_for(self.writer.record(sid, self._thread_note(rec, summary)), 100)
        except Exception:
            ok = False
        rec.metrics["thread_recorded"] = bool(ok)
        if not ok:
            log.warning("call %s could not be recorded in the Telegram thread", rec.id)
            return
        hide = getattr(self.hermes, "hide_session", None)
        if call.scratch_used and hide is not None:
            try:
                await asyncio.wait_for(hide(self._scratch_session(rec)), 20)
            except Exception as exc:
                log.warning("could not hide the call's scratch session: %s", type(exc).__name__)

    def _persist(self, rec: CallRecord) -> None:
        try:
            self.cfg.calls_dir.mkdir(parents=True, exist_ok=True)
            self.cfg.calls_dir.chmod(0o700)
            path = self.cfg.calls_dir / f"{rec.id}.json"
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "w") as stream:
                json.dump(rec.public(), stream, indent=2)
        except Exception as exc:
            log.warning("could not persist call record: %s", type(exc).__name__)
