from __future__ import annotations

import asyncio
import base64
import time
from datetime import datetime, timezone

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telethon.events import Raw
from telethon.tl import types as tl

from conftest import FakeTransport, OWNER, SPARE, until
from tgvoice import transport as transport_module
from tgvoice.call_manager import Busy, Cooldown
from tgvoice.incoming import IncomingError, decode_update, encode_update, validate
from tgvoice.server import build_app
from tgvoice.transport import CallError, CallNoAnswer, PyTgCallsTransport

H = {"Authorization": "Bearer tok"}


def ring(*, admin=OWNER, participant=SPARE, age=1.0, video=False, kind="requested"):
    date = datetime.fromtimestamp(time.time() - age, timezone.utc)
    protocol = tl.PhoneCallProtocol(min_layer=65, max_layer=92, library_versions=["11.0.0"], udp_p2p=True, udp_reflector=True)
    if kind == "requested":
        call = tl.PhoneCallRequested(
            id=777, access_hash=99, date=date, admin_id=admin, participant_id=participant,
            g_a_hash=b"\x01" * 32, protocol=protocol, video=video or None,
        )
    else:
        call = tl.PhoneCallDiscarded(id=777)
    return tl.UpdatePhoneCall(phone_call=call)


def check(update, **kw):
    args = dict(owner_id=OWNER, account_id=SPARE, max_age_s=50.0, now=time.time())
    args.update(kw)
    return validate(encode_update(update), **args)


def test_a_real_ring_from_the_owner_validates_and_round_trips():
    incoming = check(ring())
    assert incoming.caller_id == OWNER and incoming.call_id == 777
    assert isinstance(incoming.update, tl.UpdatePhoneCall) and incoming.update.phone_call.g_a_hash == b"\x01" * 32
    assert decode_update(encode_update(ring())).phone_call.access_hash == 99


@pytest.mark.parametrize("update,status,fragment", [
    (ring(admin=42), 403, "only a call from the owner"),
    (ring(participant=42), 403, "not addressed"),
    (ring(video=True), 400, "video"),
    (ring(age=120), 410, "stopped ringing"),
    (ring(age=-60), 400, "future"),
    (ring(kind="discarded"), 400, "not a ringing call"),
])
def test_validation_refuses_everything_that_is_not_a_fresh_voice_ring_from_the_owner(update, status, fragment):
    with pytest.raises(IncomingError) as err:
        check(update)
    assert err.value.status == status and fragment in str(err.value)


@pytest.mark.parametrize("junk", [None, 5, "", "!!!notbase64", base64.b64encode(b"junk").decode(), "A" * 20000,
                                  base64.b64encode(bytes(tl.UpdateNewMessage(message=tl.Message(id=1, peer_id=tl.PeerUser(1), date=datetime.now(timezone.utc), message="x"), pts=1, pts_count=1))).decode()])
def test_garbage_is_rejected_as_a_bad_request(junk):
    with pytest.raises(IncomingError) as err:
        validate(junk, owner_id=OWNER, account_id=SPARE, max_age_s=50, now=time.time())
    assert err.value.status == 400


def test_without_an_expected_account_any_addressee_is_accepted_but_the_owner_still_must_match():
    assert check(ring(participant=42), account_id=0).caller_id == OWNER
    with pytest.raises(IncomingError):
        check(ring(admin=42), account_id=0)


async def api(rig, **cfg):
    for k, v in cfg.items():
        setattr(rig.cfg, k, v)
    manager = rig.make()
    client = TestClient(TestServer(build_app(rig.cfg, manager, "tok")))
    await client.start_server()
    return manager, client


async def post(client, update=None, **extra):
    body = {"update": encode_update(update if update is not None else ring())}
    body.update(extra)
    return await client.post("/incoming", json=body, headers=H)


async def test_endpoint_is_disabled_by_default_configuration(rig):
    manager, client = await api(rig, answer_incoming=False)
    try:
        resp = await post(client)
        assert resp.status == 403 and manager.state == "idle" and rig.handoff.flag.history == []
    finally:
        await client.close()


async def test_endpoint_needs_the_token(rig):
    manager, client = await api(rig)
    try:
        resp = await client.post("/incoming", json={"update": encode_update(ring())})
        assert resp.status == 401 and manager.state == "idle"
    finally:
        await client.close()


@pytest.mark.parametrize("body", [{}, {"update": "x", "caller_id": 5}, {"update": 5}, [], "str"])
async def test_endpoint_rejects_malformed_bodies(rig, body):
    manager, client = await api(rig)
    try:
        resp = await client.post("/incoming", json=body, headers=H)
        assert resp.status == 400 and manager.state == "idle"
    finally:
        await client.close()


@pytest.mark.parametrize("update,status", [(ring(admin=42), 403), (ring(age=300), 410), (ring(video=True), 400)])
async def test_endpoint_maps_validation_failures_without_touching_telegram(rig, update, status):
    manager, client = await api(rig)
    try:
        resp = await post(client, update)
        assert resp.status == status and manager.state == "idle"
        assert rig.handoff.flag.history == [] and rig.transport.started is False
    finally:
        await client.close()


async def test_a_valid_ring_with_any_extra_field_is_refused(rig):
    manager, client = await api(rig)
    try:
        for extra in ({"caller_id": OWNER}, {"user_id": 5}, {"source": "missed_call"}):
            resp = await post(client, **extra)
            assert resp.status == 400, extra
        assert manager.state == "idle" and rig.handoff.flag.history == []
    finally:
        await client.close()


async def test_endpoint_accepts_a_good_ring_and_runs_the_whole_call(rig):
    manager, client = await api(rig)
    try:
        resp = await post(client)
        assert resp.status == 202
        record = manager.get((await resp.json())["id"])
        assert record.source == "incoming"
        assert await until(lambda: record.status == "in_progress", 5), record.status
        assert rig.transport.answered.caller_id == OWNER and rig.transport.placed_user is None
        assert await until(lambda: rig.gemini.ws is not None and rig.gemini.texts(), 5)
        prompt = rig.gemini.setups[0]["setup"]["systemInstruction"]["parts"][0]["text"]
        assert "Sam has just called you and you have picked up" in prompt and "This call was started because" not in prompt
        assert "called you and you picked up" in rig.gemini.texts()[0] and "ask how you can help" in rig.gemini.texts()[0]
        await rig.gemini.heard("hello")
        await rig.gemini.say(100, text="Hello Sam.")
        await asyncio.sleep(0.25)
        rig.transport.owner_hangup()
        await manager.wait_idle(10)
        assert record.status == "completed" and record.summary_sent and rig.handoff.flag.value is True
        for key in ("handoff_ms", "transport_ms", "live_ms", "ring_age_ms_at_start", "ring_age_ms_at_answer"):
            assert key in record.metrics, key
    finally:
        await client.close()


async def test_a_second_ring_during_a_call_is_busy_and_a_quick_repeat_is_rate_limited(rig):
    manager, client = await api(rig)
    try:
        first = await post(client)
        assert first.status == 202
        record = manager.get((await first.json())["id"])
        assert await until(lambda: record.status == "in_progress", 5)
        assert (await post(client)).status == 409
        await manager.hangup()
        await manager.wait_idle(10)
        assert (await post(client)).status == 429
        await asyncio.sleep(0.6)
        again = await post(client)
        assert again.status == 202
        await manager.hangup()
        await manager.wait_idle(10)
    finally:
        await client.close()


async def test_a_caller_who_hangs_up_first_is_abandoned_with_no_summary_and_no_callback(rig):
    rig.transport = FakeTransport(outcome="no_answer")
    manager = rig.make()
    record = await manager.start_incoming(check(ring()))
    await manager.wait_idle(10)
    assert record.status == "abandoned" and record.ended_by == "owner"
    assert rig.transport.messages == [] and not record.summary_sent
    assert rig.handoff.flag.value is True and not rig.handoff.held
    with pytest.raises(Cooldown):
        await manager.start_call("call back", source="missed_call")


async def test_an_accept_error_fails_cleanly_and_restores_telegram(rig):
    rig.transport = FakeTransport(outcome="error")
    manager = rig.make()
    record = await manager.start_incoming(check(ring()))
    await manager.wait_idle(10)
    assert record.status == "failed" and rig.handoff.flag.value is True and not rig.handoff.held


async def test_a_ring_that_went_stale_while_the_sidecar_got_ready_is_not_answered(rig):
    from tgvoice.incoming import Incoming

    manager = rig.make()
    stale = Incoming(caller_id=OWNER, call_id=1, date=time.time() - 100, update=ring())
    record = await manager.start_incoming(stale)
    await manager.wait_idle(10)
    assert record.status == "failed" and "stopped ringing" in record.end_reason
    assert rig.transport.answered is None and rig.handoff.flag.value is True and not rig.handoff.held


async def test_start_incoming_refuses_when_busy(rig):
    manager = rig.make()
    record = await manager.start_call("outgoing first")
    assert await until(lambda: record.status in ("ringing", "in_progress"), 5)
    with pytest.raises(Busy):
        await manager.start_incoming(check(ring()))
    await manager.hangup()
    await manager.wait_idle(10)


async def test_the_missed_call_callback_is_suppressed_right_after_an_incoming_call(rig):
    manager = rig.make()
    record = await manager.start_incoming(check(ring()))
    assert await until(lambda: record.status == "in_progress", 5)
    await manager.hangup()
    await manager.wait_idle(10)
    with pytest.raises(Cooldown):
        await manager.start_call("cb", source="missed_call")


class FakeClient:
    def __init__(self, handlers):
        self._handlers = handlers

    def list_event_handlers(self):
        return self._handlers


class FakeCalls:
    def __init__(self, play_error=None):
        self.play_error, self.played, self.recorded = play_error, [], []

    async def play(self, user_id, stream, config):
        self.played.append((user_id, config.timeout))
        if self.play_error:
            raise self.play_error

    async def record(self, user_id, stream):
        self.recorded.append(user_id)


def transport_with(handlers, calls):
    t = PyTgCallsTransport.__new__(PyTgCallsTransport)
    t._client, t._calls = FakeClient(handlers), calls
    t.out_rate, t.in_rate = 24000, 16000
    t._peer = t._incoming_peer = t._incoming_seen = None
    return t


async def test_transport_feeds_the_ring_to_the_raw_handlers_then_accepts_with_play():
    calls, seen = FakeCalls(), []
    holder = {}

    async def handler(update):
        seen.append(update)
        holder["t"]._incoming_seen.set()

    t = transport_with([(handler, Raw())], calls)
    holder["t"] = t
    incoming = check(ring())
    await t.answer_call(incoming, 30)
    assert seen == [incoming.update] and calls.played == [(OWNER, 30)] and calls.recorded == [OWNER] and t._peer == OWNER


async def test_transport_ignores_non_raw_handlers_and_fails_if_nothing_would_see_the_ring():
    async def other(update):
        raise AssertionError("must not be called")

    t = transport_with([(other, object())], FakeCalls())
    with pytest.raises(CallError, match="did not register"):
        await t.answer_call(check(ring()), 30)


async def test_transport_fails_if_py_tgcalls_never_reports_an_incoming_call(monkeypatch):
    monkeypatch.setattr(transport_module, "INCOMING_RECOGNISE_S", 0.1)

    async def silent(update):
        return None

    t = transport_with([(silent, Raw())], FakeCalls())
    with pytest.raises(CallError, match="not recognised"):
        await t.answer_call(check(ring()), 30)


@pytest.mark.parametrize("name", ["TimedOutAnswer", "CallDeclined", "CallBusy", "CallDiscarded"])
async def test_transport_turns_a_dropped_ring_into_no_answer(name):
    import pytgcalls.exceptions as ex

    error = getattr(ex, name)
    try:
        err = error()
    except TypeError:
        err = error(OWNER)
    holder = {}

    async def handler(update):
        holder["t"]._incoming_seen.set()

    t = transport_with([(handler, Raw())], FakeCalls(play_error=err))
    holder["t"] = t
    with pytest.raises(CallNoAnswer):
        await t.answer_call(check(ring()), 30)
