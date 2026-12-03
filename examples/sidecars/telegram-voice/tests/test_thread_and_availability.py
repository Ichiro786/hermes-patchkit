from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest
from aiohttp.test_utils import TestClient, TestServer

from conftest import FakeFlag, FakeHermes, FakeSummarizer, FakeWriter, until
from tgvoice.call_manager import Busy, Cooldown
from tgvoice.handoff import Handoff
from tgvoice.server import build_app
from tgvoice.thread import Thread

KEY = "agent:aria:telegram_userbot:dm:1000000001"


def make_db(path, sessions, messages):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, source TEXT, session_key TEXT, started_at REAL, archived INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, active INTEGER DEFAULT 1)")
    for s in sessions:
        conn.execute("INSERT INTO sessions (id, source, session_key, started_at, archived) VALUES (?,?,?,?,?)", s)
    for sid, role, content in messages:
        conn.execute("INSERT INTO messages (session_id, role, content) VALUES (?,?,?)", (sid, role, content))
    conn.commit()
    conn.close()


@pytest.fixture
def thread_db(cfg):
    path = cfg.state_db
    make_db(
        path,
        [
            ("old", "telegram_userbot", KEY, 100.0, 1),
            ("thread-1", "telegram_userbot", KEY, 200.0, 0),
            ("other", "api_server", "agent:aria:api_server:dm:x", 300.0, 0),
        ],
        [
            ("thread-1", "user", "Hey"),
            ("thread-1", "assistant", "Hey Sam. What do you need?"),
            ("thread-1", "session_meta", ""),
            ("thread-1", "tool", "ignored tool output"),
            ("thread-1", "user", json.dumps([{"type": "text", "text": "the pace needs fixing"}])),
            ("other", "user", "not this thread"),
        ],
    )
    return path


def test_thread_finds_the_latest_live_telegram_session(cfg, thread_db):
    assert Thread(thread_db, KEY).session_id() == "thread-1"


def test_thread_ignores_other_sources_and_archived_rows(cfg, tmp_path):
    path = tmp_path / "s.db"
    make_db(path, [("a", "telegram_userbot", KEY, 1.0, 1), ("b", "api_server", KEY, 2.0, 0)], [])
    assert Thread(path, KEY).session_id() is None


def test_recent_returns_only_conversation_turns_in_order(cfg, thread_db):
    recent = Thread(thread_db, KEY).recent()
    assert recent == [("user", "Hey"), ("assistant", "Hey Sam. What do you need?"), ("user", "the pace needs fixing")]


def test_recent_is_capped_to_the_newest_messages(cfg, thread_db):
    assert Thread(thread_db, KEY, max_messages=2).recent()[-1] == ("user", "the pace needs fixing")
    assert len(Thread(thread_db, KEY, max_messages=2).recent()) == 2


def test_missing_database_is_harmless(tmp_path):
    thread = Thread(tmp_path / "none.db", KEY)
    assert thread.session_id() is None and thread.recent() == [] and thread.context_block() == ""


def test_context_block_names_both_sides_and_is_bounded(cfg, thread_db):
    block = Thread(thread_db, KEY, max_chars=60).context_block("Sam", "Aria")
    assert len(block) <= 60
    full = Thread(thread_db, KEY).context_block("Sam", "Aria")
    assert "Sam: Hey" in full and "Aria: Hey Sam" in full


async def answered(rig, manager, **kw):
    record = await manager.start_call("check in", **kw)
    assert await until(lambda: record.status == "in_progress", 5), record.status
    assert await until(lambda: rig.gemini.ws is not None and rig.gemini.texts(), 5)
    return record


async def test_voice_agent_gets_the_thread_as_context_and_a_brisk_pace(rig, thread_db):
    manager = rig.make()
    record = await answered(rig, manager)
    prompt = rig.gemini.setups[0]["setup"]["systemInstruction"]["parts"][0]["text"]
    assert "the pace needs fixing" in prompt and "Aria: Hey Sam" in prompt
    assert "unhurried" not in prompt and "brisk" in prompt
    rig.transport.owner_hangup()
    await manager.wait_idle(10)
    assert record.status == "completed"


async def converse(rig, manager, record, ask=False):
    await rig.gemini.heard("the pace needs fixing")
    await rig.gemini.say(100, text="Noted, Sam.")
    if ask:
        await rig.gemini.call_tool("c1", "ask_hermes", {"request": "calendar tomorrow"})
        assert await until(lambda: rig.hermes.calls, 5)
    await asyncio.sleep(0.25)
    rig.transport.owner_hangup()
    await manager.wait_idle(10)


async def test_lookups_during_the_call_get_the_thread_as_context_but_use_a_scratch_session(rig, thread_db):
    manager = rig.make(writer=FakeWriter(), summarizer=FakeSummarizer())
    record = await answered(rig, manager)
    await converse(rig, manager, record, ask=True)
    assert {sid for _, sid in rig.hermes.calls} == {f"telegram-voice-{record.id}"}
    assert "the pace needs fixing" in rig.hermes.instructions[0] and "Aria: Hey Sam" in rig.hermes.instructions[0]


async def test_the_summary_comes_from_the_text_model_and_the_hermes_agent_is_not_used_for_it(rig, thread_db):
    summarizer = FakeSummarizer("Pace feedback was given.")
    manager = rig.make(writer=FakeWriter(), summarizer=summarizer)
    record = await answered(rig, manager)
    await converse(rig, manager, record)
    assert len(summarizer.calls) == 1 and "the pace needs fixing" in summarizer.calls[0][1]
    assert rig.hermes.calls == []
    assert rig.transport.messages == [(1000000001, "Call summary: Pace feedback was given.")]
    assert record.summary_sent


async def test_the_call_record_lands_in_the_telegram_thread_with_summary_and_transcript(rig, thread_db):
    writer = FakeWriter()
    manager = rig.make(writer=writer, summarizer=FakeSummarizer("Pace feedback was given."))
    record = await answered(rig, manager)
    await converse(rig, manager, record)
    assert len(writer.records) == 1
    sid, note = writer.records[0]
    assert sid == "thread-1"
    for expected in (record.id, "completed", "check in", "Pace feedback was given.", "Sam: the pace needs fixing", "Aria: Noted, Sam."):
        assert expected in note, expected
    assert record.metrics["thread_recorded"] is True
    assert record.status == "completed"


async def test_scratch_sessions_are_hidden_only_after_a_successful_record(rig, thread_db):
    manager = rig.make(writer=FakeWriter(), summarizer=FakeSummarizer())
    record = await answered(rig, manager)
    await converse(rig, manager, record, ask=True)
    assert rig.hermes.hidden == [f"telegram-voice-{record.id}"]

    rig2_writer = FakeWriter(ok=False)
    rig.hermes.hidden.clear()
    rig.hermes.calls.clear()
    manager2 = rig.make(writer=rig2_writer, summarizer=FakeSummarizer())
    await asyncio.sleep(0.4)
    record2 = await answered(rig, manager2)
    await converse(rig, manager2, record2, ask=True)
    assert rig.hermes.hidden == [] and record2.metrics["thread_recorded"] is False
    assert record2.status == "completed" and record2.summary_sent


async def test_a_failure_to_hide_the_scratch_session_does_not_fail_the_call(rig, thread_db):
    rig.hermes.hide_error = RuntimeError("nope")
    manager = rig.make(writer=FakeWriter(), summarizer=FakeSummarizer())
    record = await answered(rig, manager)
    await converse(rig, manager, record, ask=True)
    assert record.status == "completed" and record.metrics["thread_recorded"] is True


async def test_if_the_text_model_fails_the_fallback_summary_is_still_sent_and_recorded(rig, thread_db):
    writer = FakeWriter()
    manager = rig.make(writer=writer, summarizer=FakeSummarizer(error=RuntimeError("HTTP 429")))
    record = await answered(rig, manager)
    await converse(rig, manager, record)
    assert record.summary_sent and rig.transport.messages[0][1].startswith("Call summary: check in")
    assert len(writer.records) == 1


async def test_without_a_telegram_thread_nothing_is_recorded(rig):
    writer = FakeWriter()
    manager = rig.make(writer=writer, summarizer=FakeSummarizer())
    record = await answered(rig, manager)
    await converse(rig, manager, record)
    assert writer.records == [] and record.metrics["thread_recorded"] is False
    assert record.summary_sent


async def test_an_unanswered_call_is_noted_in_the_thread_too(rig, thread_db):
    from conftest import FakeTransport

    writer = FakeWriter()
    rig.transport = FakeTransport(outcome="no_answer")
    manager = rig.make(writer=writer, summarizer=FakeSummarizer())
    record = await manager.start_call("urgent invoice")
    await manager.wait_idle(10)
    assert record.status == "no_answer" and len(writer.records) == 1
    assert "no_answer" in writer.records[0][1] and "urgent invoice" in writer.records[0][1]
    assert rig.transport.messages == []


async def test_a_call_cancelled_before_it_was_placed_leaves_no_note(rig, thread_db):
    writer = FakeWriter()
    manager = rig.make(writer=writer)
    await manager.start_call("later", delay_s=5)
    await asyncio.sleep(0.1)
    await manager.hangup()
    await manager.wait_idle(5)
    assert writer.records == []


async def test_a_delayed_call_waits_before_touching_the_messaging_session(rig):
    manager = rig.make()
    record = await manager.start_call("later", delay_s=0.6)
    assert record.status == "scheduled"
    await asyncio.sleep(0.3)
    assert record.status == "scheduled" and not rig.handoff.held and rig.handoff.flag.history == []
    assert rig.transport.started is False
    assert await until(lambda: record.status in ("handing_off", "ringing", "in_progress"), 3)
    rig.transport.owner_hangup()
    await asyncio.sleep(0.2)
    await manager.hangup()
    await manager.wait_idle(10)


async def test_hangup_during_the_delay_cancels_without_touching_telegram(rig):
    manager = rig.make()
    record = await manager.start_call("later", delay_s=5)
    await asyncio.sleep(0.1)
    assert await manager.hangup() is True
    await manager.wait_idle(5)
    assert record.status == "cancelled"
    assert rig.handoff.flag.history == [] and rig.transport.started is False and not rig.handoff.held


async def test_a_missed_call_callback_is_rate_limited(rig):
    manager = rig.make()
    first = await manager.start_call("hi", source="missed_call")
    await manager.hangup()
    await manager.wait_idle(10)
    with pytest.raises(Cooldown):
        await manager.start_call("again", source="missed_call")
    again = await manager.start_call("explicit", source="tool")
    await manager.hangup()
    await manager.wait_idle(10)
    assert first.source == "missed_call" and again.source == "tool"


async def test_telegram_is_switched_back_on_even_if_it_was_off_before_the_call(cfg):
    flag = FakeFlag(False)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1.0, poll_s=0.05, keep_on=True)
    await handoff.acquire()
    assert flag.value is False and handoff.held
    await handoff.release()
    assert flag.value is True


async def test_without_keep_on_the_previous_state_is_restored(cfg):
    flag = FakeFlag(False)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1.0, poll_s=0.05)
    await handoff.acquire()
    await handoff.release()
    assert flag.value is False


async def test_ensure_on_repairs_a_flag_left_off_but_never_during_a_call(cfg):
    flag = FakeFlag(False)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1.0, poll_s=0.05, keep_on=True)
    assert await handoff.ensure_on() is True and flag.value is True
    assert await handoff.ensure_on() is False
    await handoff.acquire()
    assert flag.value is False
    assert await handoff.ensure_on() is False and flag.value is False
    await handoff.release()
    assert flag.value is True
    assert await Handoff(cfg.lock_path, cfg.handoff_state, FakeFlag(False), wait_s=1.0, keep_on=False).ensure_on() is False


async def test_crash_recovery_leaves_telegram_on(cfg):
    flag = FakeFlag(False)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1.0, poll_s=0.05, keep_on=True)
    await handoff.acquire()
    fresh_flag = FakeFlag(False)
    restarted = Handoff(cfg.lock_path, cfg.handoff_state, fresh_flag, wait_s=1.0, poll_s=0.05, keep_on=True)
    assert await restarted.recover() is True and fresh_flag.value is True
    await handoff.release()


async def api(rig):
    manager = rig.make()
    client = TestClient(TestServer(build_app(rig.cfg, manager, "tok")))
    await client.start_server()
    return manager, client


H = {"Authorization": "Bearer tok"}


async def test_api_accepts_delay_and_source_and_returns_scheduled(rig):
    manager, client = await api(rig)
    try:
        resp = await client.post("/calls", json={"reason": "later", "delay_s": 4, "source": "tool"}, headers=H)
        assert resp.status == 202 and (await resp.json())["status"] == "scheduled"
        await manager.hangup()
        await manager.wait_idle(5)
    finally:
        await client.close()


@pytest.mark.parametrize("body", [
    {"reason": "x", "delay_s": -1},
    {"reason": "x", "delay_s": 61},
    {"reason": "x", "delay_s": "5"},
    {"reason": "x", "delay_s": True},
    {"reason": "x", "source": "hacker"},
    {"reason": "x", "user_id": 5},
])
async def test_api_rejects_bad_delay_source_and_extra_fields(rig, body):
    manager, client = await api(rig)
    try:
        resp = await client.post("/calls", json=body, headers=H)
        assert resp.status == 400
        assert manager.state == "idle"
    finally:
        await client.close()


async def test_api_cooldown_is_a_429(rig):
    manager, client = await api(rig)
    try:
        first = await client.post("/calls", json={"reason": "a", "source": "missed_call", "delay_s": 30, "caller_id": 1000000001}, headers=H)
        assert first.status == 202
        await manager.hangup()
        await manager.wait_idle(5)
        second = await client.post("/calls", json={"reason": "b", "source": "missed_call", "caller_id": 1000000001}, headers=H)
        assert second.status == 429
    finally:
        await client.close()


@pytest.mark.parametrize("caller", [None, 1000000002, 42, "1000000001", True])
async def test_a_missed_call_callback_only_for_the_owner(rig, caller):
    manager, client = await api(rig)
    try:
        body = {"reason": "cb", "source": "missed_call", "delay_s": 30}
        if caller is not None:
            body["caller_id"] = caller
        resp = await client.post("/calls", json=body, headers=H)
        assert resp.status == 403
        assert manager.state == "idle"
    finally:
        await client.close()


async def test_a_missed_call_from_the_owner_is_accepted(rig):
    manager, client = await api(rig)
    try:
        resp = await client.post("/calls", json={"reason": "cb", "source": "missed_call", "delay_s": 30, "caller_id": 1000000001}, headers=H)
        assert resp.status == 202
        await manager.hangup()
        await manager.wait_idle(5)
    finally:
        await client.close()


async def test_caller_id_is_rejected_on_ordinary_calls(rig):
    manager, client = await api(rig)
    try:
        resp = await client.post("/calls", json={"reason": "x", "caller_id": 1000000001}, headers=H)
        assert resp.status == 400 and manager.state == "idle"
    finally:
        await client.close()


class CountingFlag(FakeFlag):
    def __init__(self, value):
        super().__init__(value)
        self.reads = 0

    def get(self):
        self.reads += 1
        return super().get()


async def test_with_keep_on_the_flag_is_never_read_so_a_handoff_costs_one_cli_call_less(cfg):
    flag = CountingFlag(True)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1.0, poll_s=0.05, keep_on=True)
    await handoff.acquire()
    assert flag.reads == 0 and flag.history == [False]
    await handoff.release()
    assert flag.history == [False, True] and flag.value is True


async def test_without_keep_on_the_flag_is_still_read_and_restored_exactly(cfg):
    for before in (True, False):
        flag = CountingFlag(before)
        handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1.0, poll_s=0.05)
        await handoff.acquire()
        assert flag.reads == 1
        await handoff.release()
        assert flag.value is before
