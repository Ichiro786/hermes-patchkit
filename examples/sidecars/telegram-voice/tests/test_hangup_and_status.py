from __future__ import annotations

import asyncio

from conftest import FakeHermes, until
from tgvoice.call_manager import CallManager


class SlowSummaryHermes(FakeHermes):
    async def run(self, text, instructions, session_id, timeout_s):
        if text.startswith("Write a two to four sentence summary"):
            await asyncio.sleep(0.8)
        return await super().run(text, instructions, session_id, timeout_s)


async def answered(rig, manager, reason="check in"):
    record = await manager.start_call(reason)
    assert await until(lambda: record.status == "in_progress", 5), record.status
    assert await until(lambda: rig.gemini.ws is not None and rig.gemini.texts(), 5)
    return record


async def say_goodbye_pair(rig, owner_text, assistant_text):
    await rig.gemini.heard(owner_text)
    await rig.gemini.say(300, text=assistant_text)


async def test_status_is_not_final_until_cleanup_has_finished(rig):
    manager = rig.make(hermes=SlowSummaryHermes())
    record = await answered(rig, manager)
    await rig.gemini.heard("hello there")
    await rig.gemini.say(200, text="Hello Sam.")
    await asyncio.sleep(0.2)
    rig.transport.owner_hangup()
    assert await until(lambda: record.status == "ending", 3), record.status
    for _ in range(10):
        assert record.status == "ending"
        assert rig.handoff.held
        await asyncio.sleep(0.05)
    await manager.wait_idle(10)
    assert record.status == "completed"
    assert record.summary_sent
    assert not rig.handoff.held
    assert (rig.cfg.calls_dir / f"{record.id}.json").exists()
    assert rig.handoff.flag.value is True


async def test_failed_call_also_settles_only_at_the_end(rig):
    rig.gemini.reject_status = 429
    manager = rig.make()
    record = await manager.start_call("hello")
    await manager.wait_idle(10)
    assert record.status == "failed" and not rig.handoff.held


async def test_goodbye_exchange_without_end_call_hangs_up_via_the_backstop(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await rig.gemini.say(200, text="Hello Sam.")
    await say_goodbye_pair(rig, "Okay, goodbye.", "Goodbye, Sam. Talk soon.")
    await manager.wait_idle(10)
    assert record.status == "completed"
    assert record.ended_by == "assistant"
    assert record.metrics["hangup_via"] == "goodbye_backstop"
    assert rig.transport.hung_up


async def test_assistant_goodbye_alone_does_not_hang_up(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await say_goodbye_pair(rig, "Tell me about my day.", "That is all for now, goodbye.")
    await asyncio.sleep(1.0)
    assert record.status == "in_progress"
    await manager.hangup()
    await manager.wait_idle(10)


async def test_owner_farewell_alone_does_not_hang_up(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await say_goodbye_pair(rig, "Okay, goodbye.", "Before you go, shall I add that to your list?")
    await asyncio.sleep(1.0)
    assert record.status == "in_progress"
    await manager.hangup()
    await manager.wait_idle(10)


async def test_backstop_will_not_hang_up_on_the_assistants_own_question(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await say_goodbye_pair(rig, "Okay, bye.", "Goodbye then, though would you like me to set that reminder first?")
    await asyncio.sleep(1.0)
    assert record.status == "in_progress"
    await manager.hangup()
    await manager.wait_idle(10)


async def test_backstop_is_cancelled_when_the_owner_keeps_talking(rig):
    rig.cfg.hangup_grace_s = 1.0
    manager = rig.make()
    record = await answered(rig, manager)
    await say_goodbye_pair(rig, "Okay, goodbye.", "Goodbye, Sam.")
    await asyncio.sleep(0.3)
    await rig.transport.owner_says(300, tail_ms=100)
    await asyncio.sleep(1.5)
    assert record.status == "in_progress"
    await manager.hangup()
    await manager.wait_idle(10)


async def test_end_call_tool_path_is_labelled(rig):
    manager = rig.make()
    record = await answered(rig, manager)
    await rig.gemini.say(300, text="Goodbye!", complete=False)
    await rig.gemini.call_tool("e1", "end_call", {})
    await rig.gemini.send({"serverContent": {"turnComplete": True}})
    await manager.wait_idle(10)
    assert record.ended_by == "assistant" and record.metrics["hangup_via"] == "end_call_tool"


async def test_instruction_makes_end_call_mandatory_with_the_goodbye(rig):
    manager = rig.make()
    await answered(rig, manager)
    text = rig.gemini.setups[0]["setup"]["systemInstruction"]["parts"][0]["text"]
    assert "must call end_call" in text
    assert "Never say goodbye without calling end_call" in text
    await manager.hangup()
    await manager.wait_idle(10)
