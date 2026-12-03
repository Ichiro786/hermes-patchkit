from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer

from conftest import OWNER, until
from tgvoice.server import build_app, ensure_token

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "plugin"))
from telegram_voice import tools  # noqa: E402
from telegram_voice.sidecar_client import Client  # noqa: E402


@pytest.fixture
async def live_api(rig, monkeypatch, tmp_path):
    manager = rig.make()
    token = ensure_token(tmp_path / "plugdata" / "sidecar.token")
    server = TestServer(build_app(rig.cfg, manager, token), host="127.0.0.1")
    await server.start_server()
    monkeypatch.setenv("TGV_DATA_DIR", str(tmp_path / "plugdata"))
    monkeypatch.setenv("TGV_LISTEN", f"127.0.0.1:{server.port}")
    monkeypatch.setattr(tools, "CALL_DELAY_SECONDS", 0.3)
    call_owner, call_status = tools.make_handlers(None)
    yield rig, manager, call_owner, call_status, token
    await manager.shutdown()
    await server.close()


async def test_plugin_places_an_owner_call_through_the_real_sidecar(live_api):
    rig, manager, call_owner, call_status, token = live_api
    raw = await asyncio.to_thread(
        call_owner, {"reason": "urgent: invoice due", "details": "pay by 5pm", "destination": "999", "user_id": 5, "chat_id": 7}
    )
    out = json.loads(raw)
    assert out["status"] == "scheduled" and out["call_id"]
    record = manager.get(out["call_id"])
    assert record.source == "tool" and record.delay_s == 0.3
    assert await until(lambda: record.status == "in_progress", 5)
    assert rig.transport.placed_user == OWNER
    assert record.reason == "urgent: invoice due" and record.details == "pay by 5pm"
    assert token not in raw

    status = json.loads(await asyncio.to_thread(call_status, {"call_id": out["call_id"]}))
    assert status["call"]["status"] == "in_progress"
    listing = json.loads(await asyncio.to_thread(call_status, {}))
    assert [c["id"] for c in listing["calls"]] == [out["call_id"]]

    busy = json.loads(await asyncio.to_thread(call_owner, {"reason": "second"}))
    assert "already in progress" in busy["error"] and "Do not retry" in busy["hint"]

    await manager.hangup()
    await manager.wait_idle(10)
    done = json.loads(await asyncio.to_thread(call_status, {"call_id": out["call_id"]}))
    assert done["call"]["status"] == "completed" and done["call"]["ended_by"] == "api"


async def test_plugin_reports_unanswered_calls_with_the_fallback_hint(live_api):
    from conftest import FakeTransport

    rig, manager, call_owner, call_status, _ = live_api
    rig.transport = FakeTransport(outcome="no_answer")
    out = json.loads(await asyncio.to_thread(call_owner, {"reason": "ping"}))
    assert out["status"] == "scheduled" and "another channel" in out["note"]
    await manager.wait_idle(10)
    status = json.loads(await asyncio.to_thread(call_status, {"call_id": out["call_id"]}))
    assert status["call"]["status"] == "no_answer"


async def test_plugin_client_matches_the_real_sidecar_contract(live_api):
    rig, manager, *_ = live_api
    client = await asyncio.to_thread(Client.from_env)
    health = await asyncio.to_thread(client.health)
    assert health["ok"] is True and health["state"] == "idle"
    created = await asyncio.to_thread(client.start_call, "contract check", "")
    assert set(created) == {"id", "status"}
    assert await until(lambda: manager.get(created["id"]).status == "in_progress", 5)
    record = await asyncio.to_thread(client.get_call, created["id"])
    assert {"id", "status", "reason", "started_at", "answered_at", "ended_at", "end_reason", "ended_by", "transcript", "metrics"} <= set(record)
    await manager.hangup()
    await manager.wait_idle(10)
