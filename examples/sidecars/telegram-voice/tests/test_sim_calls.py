from __future__ import annotations

import asyncio
import json

import pytest

from conftest import OWNER, SPARE, FakeHermes, FakeTransport, quiet, tone, until
from tgvoice.call_manager import Busy


async def finished(manager, timeout=15):
    await manager.wait_idle(timeout)


async def answered(rig, manager, reason="check in"):
    record = await manager.start_call(reason)
    assert await until(lambda: record.status == "in_progress", 5), record.status
    assert await until(lambda: rig.gemini.ws is not None and rig.gemini.texts(), 5)
    return record


async def test_answers_greets_replies_and_summarises(rig):
    manager = rig.make()
    record = await answered(rig, manager, "your 3pm moved")
    assert "your 3pm moved" in json.dumps(rig.gemini.setups[0])
    assert rig.transport.placed_user == OWNER
    assert rig.handoff.held
    assert rig.gemini.texts()[0].startswith("The call has just connected")

    await rig.gemini.say(300, text="Hi Sam, your three pm moved.")
    assert await until(lambda: len(rig.transport.sent) >= 20, 3)
    assert "time_to_first_audio_ms" in record.metrics

    await rig.transport.owner_says(400)
    assert await until(lambda: rig.gemini.audio_chunks() >= 10, 3)
    await rig.gemini.heard("Okay thanks")
    await rig.gemini.say(200, text="You're welcome.")
    assert await until(lambda: record.metrics["reply_delays_ms"], 3)

    rig.transport.owner_hangup()
    await finished(manager)
    assert record.status == "completed"
    assert record.ended_by == "owner"
    assert rig.transport.hung_up and rig.transport.closed
    assert rig.transport.messages and rig.transport.messages[0][0] == OWNER
    assert rig.transport.messages[0][1].startswith("Call summary")
    assert record.summary_sent
    assert [m["role"] for m in record.transcript] == ["assistant", "owner", "assistant"]
    assert not rig.handoff.held
    assert rig.handoff.flag.value is True
    assert rig.handoff.flag.history == [False, True]
    assert (rig.cfg.calls_dir / f"{record.id}.json").stat().st_mode & 0o777 == 0o600


async def test_ask_hermes_round_trip(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await rig.gemini.call_tool("c1", "ask_hermes", {"request": "what is on my calendar tomorrow"})
    assert await until(lambda: rig.gemini.tool_responses(), 3)
    response = rig.gemini.tool_responses()[0]
    assert response["id"] == "c1" and response["name"] == "ask_hermes"
    assert "two meetings" in response["response"]["answer"]
    assert rig.hermes.calls[0][0] == "what is on my calendar tomorrow"
    assert rig.hermes.calls[0][1] == f"telegram-voice-{record.id}"
    assert record.metrics["ask_hermes_ms"]
    await manager.hangup()
    await finished(manager)


async def test_hermes_error_is_reported_to_the_model(rig):
    manager = rig.make(hermes=FakeHermes(error="Hermes did not finish within 2s"))
    await answered(rig, manager)
    await rig.gemini.call_tool("c1", "ask_hermes", {"request": "slow thing"})
    assert await until(lambda: rig.gemini.tool_responses(), 3)
    assert "did not finish" in rig.gemini.tool_responses()[0]["response"]["error"]
    await manager.hangup()
    await finished(manager)


async def test_cancelled_tool_stops_the_hermes_run(rig):
    manager = rig.make(hermes=FakeHermes(delay=5))
    await answered(rig, manager)
    await rig.gemini.call_tool("c9", "ask_hermes", {"request": "long job"})
    assert await until(lambda: rig.hermes.calls, 2)
    await rig.gemini.cancel_tool("c9")
    assert await until(lambda: rig.hermes.cancelled == 1, 2)
    await manager.hangup()
    await finished(manager)


async def test_slow_hermes_work_is_not_taken_for_silence(rig):
    rig.cfg.silence_hangup_s = 0.6
    rig.cfg.hermes_timeout_s = 5
    manager = rig.make(hermes=FakeHermes(delay=1.4))
    record = await answered(rig, manager)
    await rig.gemini.call_tool("c1", "ask_hermes", {"request": "think"})
    assert await until(lambda: rig.gemini.tool_responses(), 4)
    assert record.status == "in_progress"
    await finished(manager, 10)
    assert record.ended_by == "timeout"


async def test_tools_in_a_row_must_be_announced(rig):
    rig.cfg.max_silent_tools = 2
    manager = rig.make()
    await answered(rig, manager)
    for i in range(4):
        await rig.gemini.call_tool(f"t{i}", "ask_hermes", {"request": f"q{i}"})
        await asyncio.sleep(0.1)
    assert await until(lambda: len(rig.gemini.tool_responses()) == 4, 3)
    errors = [r["response"].get("error", "") for r in rig.gemini.tool_responses()]
    assert any("Tell the owner" in e for e in errors)
    await manager.hangup()
    await finished(manager)


async def test_resumes_after_the_socket_drops(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await rig.gemini.say(100)
    await asyncio.sleep(0.2)
    await rig.gemini.drop()
    assert await until(lambda: rig.gemini.connections == 2, 4)
    assert rig.gemini.setups[1]["setup"]["sessionResumption"] == {"handle": "h1"}
    assert await until(lambda: record.metrics.get("resumes") == 1, 3)
    await rig.gemini.say(100)
    assert record.status == "in_progress"
    await manager.hangup()
    await finished(manager)


async def test_go_away_reconnects_with_the_resume_handle(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await asyncio.sleep(0.2)
    await rig.gemini.send({"goAway": {"timeLeft": "2s"}})
    await rig.gemini.send({"serverContent": {"turnComplete": True}})
    assert await until(lambda: rig.gemini.connections == 2, 4)
    assert await until(lambda: record.metrics.get("resumes") == 1, 3)
    assert record.status == "in_progress"
    await manager.hangup()
    await finished(manager)


async def test_unsent_tool_result_is_resent_after_a_resume(rig):
    manager = rig.make(hermes=FakeHermes(delay=0.6))
    await answered(rig, manager)
    await rig.gemini.call_tool("c1", "ask_hermes", {"request": "slow"})
    assert await until(lambda: rig.hermes.calls, 2)
    await rig.gemini.drop()
    assert await until(lambda: rig.gemini.connections == 2, 4)
    assert await until(lambda: rig.gemini.tool_responses(), 4)
    assert rig.gemini.tool_responses()[0]["id"] == "c1"
    await manager.hangup()
    await finished(manager)


async def test_call_ends_when_the_voice_model_drops_without_a_resume_handle(rig):
    rig.gemini.resumable = False
    manager = rig.make()
    record = await answered(rig, manager)
    await rig.gemini.drop()
    await finished(manager)
    assert record.status == "failed"
    assert record.ended_by == "error"
    assert "voice model connection lost" in record.end_reason
    assert rig.transport.hung_up and not rig.handoff.held


async def test_voice_model_unreachable_fails_before_ringing(rig):
    rig.gemini.reject_status = 429
    manager = rig.make()
    record = await manager.start_call("hello")
    await finished(manager)
    assert record.status == "failed"
    assert "http_429" in record.end_reason
    assert rig.transport.placed_user is None
    assert rig.handoff.flag.value is True and not rig.handoff.held
    assert "test-key" not in json.dumps(record.public())


async def test_assistant_hangs_up_after_the_goodbye_has_played(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await rig.gemini.say(300, text="Goodbye!", complete=False)
    await rig.gemini.call_tool("e1", "end_call", {"reason": "owner done"})
    await rig.gemini.send({"serverContent": {"turnComplete": True}})
    assert await until(lambda: rig.gemini.tool_responses(), 2)
    await finished(manager, 8)
    assert record.status == "completed"
    assert record.ended_by == "assistant"
    assert rig.transport.hung_up


async def test_owner_speech_after_the_goodbye_keeps_the_call_up(rig):
    rig.cfg.hangup_grace_s = 1.0
    manager = rig.make()
    record = await answered(rig, manager)
    await rig.gemini.say(200, text="Bye then")
    await rig.gemini.call_tool("e1", "end_call", {})
    await asyncio.sleep(0.5)
    for _ in range(10):
        rig.transport.feed(tone(20))
        await asyncio.sleep(0.02)
    await asyncio.sleep(1.6)
    assert record.status == "in_progress"
    await manager.hangup()
    await finished(manager)
    assert record.ended_by == "api"


async def test_silence_ends_an_abandoned_call(rig):
    rig.cfg.silence_hangup_s = 0.7
    manager = rig.make()
    record = await answered(rig, manager)
    for _ in range(60):
        rig.transport.feed(quiet(20))
        await asyncio.sleep(0.02)
    await finished(manager, 6)
    assert record.ended_by == "timeout" and "nobody spoke" in record.end_reason


async def test_maximum_length_ends_the_call(rig):
    rig.cfg.max_call_s = 1
    manager = rig.make()
    record = await answered(rig, manager)
    await finished(manager, 6)
    assert record.ended_by == "timeout" and "maximum" in record.end_reason


@pytest.mark.parametrize("outcome,status", [("no_answer", "no_answer"), ("rejected", "rejected"), ("error", "failed")])
async def test_unanswered_outcomes(rig, outcome, status):
    manager = rig.make(transport=FakeTransport(outcome=outcome))
    record = await manager.start_call("ping")
    await finished(manager)
    assert record.status == status
    assert not rig.transport.messages
    assert rig.handoff.flag.value is True and not rig.handoff.held


async def test_refuses_when_the_session_is_the_owner_account(rig):
    manager = rig.make(transport=FakeTransport(account_id=OWNER))
    record = await manager.start_call("ping")
    await finished(manager)
    assert record.status == "failed" and "owner account" in record.end_reason
    assert rig.transport.placed_user is None and rig.gemini.connections == 0


async def test_refuses_when_the_session_is_not_the_spare(rig):
    manager = rig.make(transport=FakeTransport(account_id=111))
    record = await manager.start_call("ping")
    await finished(manager)
    assert record.status == "failed" and "spare" in record.end_reason
    assert rig.transport.placed_user is None


async def test_only_one_call_at_a_time(rig):
    manager = rig.make()
    await answered(rig, manager)
    with pytest.raises(Busy):
        await manager.start_call("second")
    await manager.hangup()
    await finished(manager)
    record = await manager.start_call("third after the first ended")
    assert record.status in ("queued", "handing_off", "ringing", "in_progress")
    await manager.hangup()
    await finished(manager)


async def test_inbound_audio_at_another_rate_is_resampled_to_16k(rig):
    manager = rig.make(transport=FakeTransport(inbound_rate=48000))
    await answered(rig, manager)
    import base64
    rig.transport.feed(tone(20, rate=48000))
    assert await until(lambda: rig.gemini.audio_chunks() >= 1, 2)
    first = next(m for m in rig.gemini.received if "audio" in m.get("realtimeInput", {}))
    assert len(base64.b64decode(first["realtimeInput"]["audio"]["data"])) == 16000 * 2 * 20 // 1000
    assert first["realtimeInput"]["audio"]["mimeType"] == "audio/pcm;rate=16000"
    await manager.hangup()
    await finished(manager)


async def test_interruption_clears_queued_model_audio(rig):
    manager = rig.make()
    await answered(rig, manager)
    await rig.gemini.say(2000, complete=False)
    await asyncio.sleep(0.2)
    await rig.gemini.send({"serverContent": {"interrupted": True}})
    await asyncio.sleep(0.3)
    sent = len(rig.transport.sent)
    await asyncio.sleep(0.4)
    assert len(rig.transport.sent) - sent <= 2
    await manager.hangup()
    await finished(manager)
