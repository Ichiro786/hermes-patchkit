from __future__ import annotations

import pytest
from aiohttp.test_utils import TestClient, TestServer

from conftest import OWNER, until
from tgvoice.server import build_app, ensure_token

TOKEN = "test-token-123"


@pytest.fixture
async def api(rig):
    manager = rig.make()
    server = TestServer(build_app(rig.cfg, manager, TOKEN))
    client = TestClient(server)
    await client.start_server()
    client.manager = manager
    client.rig = rig
    yield client
    await manager.shutdown()
    await client.close()


def auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


async def test_requires_the_token(api):
    assert (await api.get("/health")).status == 401
    assert (await api.get("/health", headers=auth("wrong"))).status == 401
    assert (await api.post("/calls", json={"reason": "x"})).status == 401
    resp = await api.get("/health", headers=auth())
    assert resp.status == 200 and (await resp.json())["state"] == "idle"


@pytest.mark.parametrize("extra", ["destination", "user_id", "chat_id", "number", "phone", "peer", "username", "to"])
async def test_no_field_can_choose_who_is_called(api, extra):
    resp = await api.post("/calls", headers=auth(), json={"reason": "hello", extra: "1000000002"})
    assert resp.status == 400
    assert api.rig.transport.placed_user is None
    assert api.manager.state == "idle"


async def test_reason_is_required_and_bounded(api):
    for body in ({}, {"reason": ""}, {"reason": "   "}, {"reason": 5}, {"reason": "x" * 501}, {"reason": "ok", "details": 3}, []):
        assert (await api.post("/calls", headers=auth(), json=body)).status == 400
    bad = await api.post("/calls", headers=auth(), data="not json")
    assert bad.status == 400


async def test_places_a_call_to_the_owner_only_and_reports_it(api):
    resp = await api.post("/calls", headers=auth(), json={"reason": "urgent reminder", "details": "bring the passport"})
    assert resp.status == 202
    call_id = (await resp.json())["id"]
    assert await until(lambda: api.manager.get(call_id).status == "in_progress", 5)
    assert api.rig.transport.placed_user == OWNER
    got = await (await api.get(f"/calls/{call_id}", headers=auth())).json()
    assert got["status"] == "in_progress" and got["reason"] == "urgent reminder"
    assert "bring the passport" not in str(got)
    busy = await api.post("/calls", headers=auth(), json={"reason": "second"})
    assert busy.status == 409
    assert (await api.get("/health", headers=auth())).status == 200
    assert (await api.get("/calls/nope", headers=auth())).status == 404
    listing = await (await api.get("/calls?limit=3", headers=auth())).json()
    assert [c["id"] for c in listing["calls"]] == [call_id]
    hung = await api.post("/calls/active/hangup", headers=auth())
    assert (await hung.json())["hung_up"] is True
    await api.manager.wait_idle(10)
    assert api.manager.get(call_id).ended_by == "api"


def test_token_file_is_created_once_with_mode_600(tmp_path):
    path = tmp_path / "data" / "sidecar.token"
    first = ensure_token(path)
    assert len(first) >= 32
    assert ensure_token(path) == first
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
