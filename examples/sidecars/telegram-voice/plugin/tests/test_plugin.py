from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
from conftest import TOKEN, FakeCtx

FORBIDDEN = ("destination", "number", "phone", "user", "chat", "peer", "recipient", "target", "to", "contact", "username")


def _registered(plugin):
    ctx = FakeCtx()
    plugin.register(ctx)
    return ctx


def _call(ctx, name, args, **kwargs):
    return json.loads(ctx.tools[name]["handler"](args, **kwargs))


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_register_registers_exactly_two_tools(plugin):
    ctx = _registered(plugin)
    assert set(ctx.tools) == {"telegram_call_owner", "telegram_call_status"}
    assert {t["toolset"] for t in ctx.tools.values()} == {"telegram_voice"}
    assert ctx.other == []
    for tool in ctx.tools.values():
        assert callable(tool["check_fn"]) and callable(tool["handler"])
        assert tool["schema"]["name"] in ctx.tools


def test_schema_has_no_destination_like_property(plugin):
    schema = plugin.tools.CALL_OWNER["parameters"]
    assert set(schema["properties"]) == {"reason", "details"}
    assert schema["required"] == ["reason"]
    assert schema.get("additionalProperties") is False
    for name in list(schema["properties"]) + list(plugin.tools.CALL_STATUS["parameters"]["properties"]):
        assert not any(word == name or word in name.split("_") for word in FORBIDDEN), name


def test_description_states_owner_only_and_text_unavailable(plugin):
    text = plugin.tools.CALL_OWNER["description"].lower()
    assert "only to the owner" in text
    assert "telegram text is unavailable" in text


def test_manifest(plugin):
    text = (Path(plugin.__file__).parent / "plugin.yaml").read_text()
    assert "kind: standalone" in text
    assert "- telegram_call_owner" in text and "- telegram_call_status" in text
    for banned in ("provides_hooks", "pre_gateway_dispatch", "cli", "dashboard", "requires_env", "optional_env"):
        assert banned not in text


def test_check_fn_follows_token_file(plugin, tmp_path):
    ctx = _registered(plugin)
    check = ctx.tools["telegram_call_owner"]["check_fn"]
    assert check() is False
    assert ctx.tools["telegram_call_status"]["check_fn"]() is False
    (tmp_path / "sidecar.token").write_text(TOKEN)
    assert check() is True
    assert ctx.tools["telegram_call_status"]["check_fn"]() is True


def test_call_is_scheduled_with_exactly_reason_details_delay_and_source(plugin, make_sidecar):
    sidecar = make_sidecar(["scheduled"])
    ctx = _registered(plugin)
    out = _call(ctx, "telegram_call_owner", {"reason": "  Rent is due ", "details": " $1200 "})
    assert out["status"] == "scheduled" and out["call_id"] == "c1"
    assert "eight seconds" in out["note"] and "telegram_call_status" in out["note"]
    method, path, body = sidecar.requests[0]
    assert (method, path) == ("POST", "/calls")
    assert body == {"reason": "Rent is due", "details": "$1200", "delay_s": plugin.tools.CALL_DELAY_SECONDS, "source": "tool"}


def test_the_tool_returns_at_once_and_never_polls(plugin, make_sidecar):
    sidecar = make_sidecar(["scheduled", "ringing", "in_progress"])
    _call(_registered(plugin), "telegram_call_owner", {"reason": "x"})
    assert [r[0] for r in sidecar.requests] == ["POST"]


def test_missing_details_sent_as_empty_string(plugin, make_sidecar):
    sidecar = make_sidecar(["scheduled"])
    _call(_registered(plugin), "telegram_call_owner", {"reason": "x"})
    assert sidecar.requests[0][2]["details"] == "" and sidecar.requests[0][2]["reason"] == "x"


def test_extra_args_never_forwarded(plugin, make_sidecar):
    sidecar = make_sidecar(["scheduled"])
    ctx = _registered(plugin)
    out = _call(
        ctx,
        "telegram_call_owner",
        {"reason": "r", "details": "d", "destination": "+155****0100", "user_id": 42, "chat_id": 7, "number": "1", "delay_s": 0, "source": "missed_call"},
        user_id=99,
        task_id="t",
    )
    assert out["status"] == "scheduled"
    posts = [r for r in sidecar.requests if r[0] == "POST"]
    assert len(posts) == 1
    assert set(posts[0][2]) == {"reason", "details", "delay_s", "source"}
    assert posts[0][2]["delay_s"] == plugin.tools.CALL_DELAY_SECONDS and posts[0][2]["source"] == "tool"
    assert "15550100" not in json.dumps(sidecar.requests)


def test_reason_required(plugin, make_sidecar):
    sidecar = make_sidecar()
    ctx = _registered(plugin)
    for args in ({}, {"reason": ""}, {"reason": "   "}, {"details": "d"}, {"reason": None}, {"reason": 5}):
        out = _call(ctx, "telegram_call_owner", args)
        assert out == {"error": "reason is required"}
    assert sidecar.requests == []


def test_sidecar_down_returns_clean_error(plugin, tmp_path, monkeypatch):
    (tmp_path / "sidecar.token").write_text(TOKEN)
    monkeypatch.setenv("TGV_LISTEN", f"127.0.0.1:{_free_port()}")
    ctx = _registered(plugin)
    out = _call(ctx, "telegram_call_owner", {"reason": "x"})
    assert "not reachable" in out["error"] and out["hint"]
    assert TOKEN not in json.dumps(out)
    status = _call(ctx, "telegram_call_status", {})
    assert "not reachable" in status["error"]


def test_missing_token_returns_error_json(plugin):
    ctx = _registered(plugin)
    out = _call(ctx, "telegram_call_owner", {"reason": "x"})
    assert "token" in out["error"] and out["hint"]


def test_busy_409_surfaces_as_error(plugin, make_sidecar):
    make_sidecar(post_code=409)
    out = _call(_registered(plugin), "telegram_call_owner", {"reason": "x"})
    assert "409" in out["error"] and "already active" in out["error"]
    assert out["hint"]
    assert "status" not in out


def test_token_sent_as_bearer_and_never_returned(plugin, make_sidecar):
    sidecar = make_sidecar(["in_progress"])
    ctx = _registered(plugin)
    blobs = [
        ctx.tools["telegram_call_owner"]["handler"]({"reason": "x"}),
        ctx.tools["telegram_call_status"]["handler"]({}),
        ctx.tools["telegram_call_status"]["handler"]({"call_id": "c1"}),
    ]
    assert set(sidecar.auth_headers) == {f"Bearer {TOKEN}"}
    for blob in blobs:
        assert TOKEN not in blob


def test_wrong_token_error_does_not_leak_token(plugin, make_sidecar, tmp_path):
    make_sidecar(token="other-token")
    out = _call(_registered(plugin), "telegram_call_owner", {"reason": "x"})
    assert "401" in out["error"]
    assert TOKEN not in json.dumps(out)


def test_token_not_in_exception_text(plugin, make_sidecar, tmp_path):
    make_sidecar(token="other-token")
    client = plugin.sidecar_client.Client.from_env()
    with pytest.raises(plugin.sidecar_client.SidecarError) as err:
        client.health()
    assert TOKEN not in str(err.value) and TOKEN not in repr(client)
    down = plugin.sidecar_client.Client(f"127.0.0.1:{_free_port()}", TOKEN)
    with pytest.raises(plugin.sidecar_client.SidecarError) as err:
        down.health()
    assert TOKEN not in str(err.value)


def test_non_loopback_address_refused(plugin, tmp_path, monkeypatch):
    (tmp_path / "sidecar.token").write_text(TOKEN)
    monkeypatch.setenv("TGV_LISTEN", "203.0.113.5:8798")
    out = _call(_registered(plugin), "telegram_call_owner", {"reason": "x"})
    assert "loopback" in out["error"]


def test_status_one_and_list(plugin, make_sidecar):
    sidecar = make_sidecar(["completed"])
    ctx = _registered(plugin)
    one = _call(ctx, "telegram_call_status", {"call_id": "c1", "chat_id": 5})
    assert one["call"]["id"] == "c1"
    many = _call(ctx, "telegram_call_status", {})
    assert many["calls"][0]["id"] == "c1"
    assert ("GET", "/calls?limit=5", None) in sidecar.requests
    assert not any("chat" in r[1] for r in sidecar.requests)


def test_client_health_and_defaults(plugin, make_sidecar, monkeypatch):
    sidecar = make_sidecar()
    client = plugin.sidecar_client.Client.from_env()
    assert client.health()["owner_configured"] is True
    monkeypatch.delenv("TGV_LISTEN")
    monkeypatch.delenv("TGV_DATA_DIR")
    assert plugin.sidecar_client.listen_address() == "127.0.0.1:8798"
    assert plugin.sidecar_client.data_dir() == Path.home() / ".local/state/tgvoice"
    assert sidecar.requests[0][1] == "/health"
