from __future__ import annotations

import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest
from aiohttp import web

from tgvoice.summarize import GeminiSummarizer
from tgvoice.thread import ThreadWriter, find_hermes_python

REAL_STATE_DB = Path(os.environ["TGV_TEST_STATE_DB"]) if os.environ.get("TGV_TEST_STATE_DB") else None
AGENT_ROOT = Path.home() / ".hermes/hermes-agent"
HERMES_HOME = Path.home() / ".hermes"


async def test_writer_reports_success_failure_and_crashes():
    ok = ThreadWriter(Path("/x/p"), Path("/x/a"), runner=lambda sid, text: True)
    no = ThreadWriter(Path("/x/p"), Path("/x/a"), runner=lambda sid, text: False)

    def boom(sid, text):
        raise OSError("gone")

    bad = ThreadWriter(Path("/x/p"), Path("/x/a"), runner=boom)
    assert await ok.record("s", "t") is True
    assert await no.record("s", "t") is False
    assert await bad.record("s", "t") is False


def fake_python(tmp_path: Path, log: Path, answer: str = "ok", probe_exit: int = 0) -> Path:
    script = tmp_path / "fakepy"
    script.write_text(
        "#!/bin/sh\n"
        'if [ "$2" = "-c" ]; then exit %d; fi\n'
        'cat > "%s.stdin"\n'
        'printf "%%s\\n%%s\\n%%s\\n" "$HERMES_HOME" "$HERMES_AGENT_ROOT" "${PYTHONPATH:-unset}" > "%s.env"\n'
        'echo %s\n' % (probe_exit, log, log, answer)
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script


async def test_writer_runs_the_bridge_in_hermes_python_with_the_profile_env(tmp_path, monkeypatch):
    log = tmp_path / "run"
    monkeypatch.setenv("TGV_HERMES_PYTHON", str(fake_python(tmp_path, log)))
    monkeypatch.setenv("PYTHONPATH", "/should/not/leak")
    writer = ThreadWriter(tmp_path / "profile", tmp_path / "agent", hermes_home=tmp_path)
    assert await writer.record("sess-1", "hello thread") is True
    assert json.loads(Path(f"{log}.stdin").read_text()) == {"session_id": "sess-1", "text": "hello thread"}
    home, root, pythonpath = Path(f"{log}.env").read_text().split("\n")[:3]
    assert home == str(tmp_path / "profile") and root == str(tmp_path / "agent") and pythonpath == "unset"


async def test_writer_treats_a_bridge_error_as_failure(tmp_path, monkeypatch):
    monkeypatch.setenv("TGV_HERMES_PYTHON", str(fake_python(tmp_path, tmp_path / "run", answer="error:ImportError")))
    assert await ThreadWriter(tmp_path / "p", tmp_path / "a", hermes_home=tmp_path).record("s", "t") is False


async def test_writer_without_a_usable_hermes_python_fails_quietly(tmp_path, monkeypatch):
    monkeypatch.setenv("TGV_HERMES_PYTHON", str(fake_python(tmp_path, tmp_path / "run", probe_exit=1)))
    assert await ThreadWriter(tmp_path / "p", tmp_path / "a", hermes_home=tmp_path).record("s", "t") is False
    monkeypatch.delenv("TGV_HERMES_PYTHON")
    assert find_hermes_python(tmp_path, tmp_path) is None


@pytest.mark.skipif(REAL_STATE_DB is None or not REAL_STATE_DB.exists() or find_hermes_python(HERMES_HOME, AGENT_ROOT) is None,
                    reason="set TGV_TEST_STATE_DB to a profile state.db to run against a real Hermes install")
async def test_the_real_bridge_appends_one_assistant_message_to_a_scratch_copy(tmp_path):
    home = tmp_path / "profile"
    home.mkdir()
    src = sqlite3.connect(f"file:{REAL_STATE_DB}?mode=ro", uri=True)
    dst = sqlite3.connect(home / "state.db")
    src.backup(dst)
    dst.close()
    src.close()
    conn = sqlite3.connect(home / "state.db")
    sid = conn.execute("SELECT id FROM sessions WHERE source = 'telegram_userbot' ORDER BY started_at DESC LIMIT 1").fetchone()[0]
    before = conn.execute("SELECT count(*) FROM messages WHERE session_id = ?", (sid,)).fetchone()[0]
    conn.close()
    writer = ThreadWriter(home, AGENT_ROOT, hermes_home=HERMES_HOME)
    assert await writer.record(sid, "[Voice call record] scratch bridge check") is True
    conn = sqlite3.connect(home / "state.db")
    rows = conn.execute("SELECT role, content, active FROM messages WHERE session_id = ? ORDER BY id", (sid,)).fetchall()
    conn.close()
    assert len(rows) == before + 1 and rows[-1] == ("assistant", "[Voice call record] scratch bridge check", 1)


async def gemini_server(handler):
    app = web.Application()
    app.router.add_post("/v1beta/models/{model}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}/v1beta"


async def test_summarizer_sends_the_key_in_the_header_only_and_parses_the_text():
    seen = {}

    async def handler(request):
        seen["path"], seen["query"], seen["key"] = request.match_info["model"], request.query_string, request.headers.get("x-goog-api-key")
        seen["body"] = await request.json()
        return web.json_response({"candidates": [{"content": {"parts": [{"text": " They tested the call. "}, {"text": "Pace noted."}]}}]})

    runner, base = await gemini_server(handler)
    try:
        out = await GeminiSummarizer(base, "gemini-3.8-flash", lambda: "SECRET-KEY")("a test call", "Sam: hi\nAria: hello")
    finally:
        await runner.cleanup()
    assert out == "They tested the call. Pace noted."
    assert seen["path"] == "gemini-3.8-flash:generateContent" and seen["key"] == "SECRET-KEY"
    assert "SECRET-KEY" not in seen["query"] and "key" not in seen["query"]
    prompt = seen["body"]["contents"][0]["parts"][0]["text"]
    assert "a test call" in prompt and "Sam: hi" in prompt


@pytest.mark.parametrize("status,payload", [(429, {"error": "quota"}), (500, {}), (200, {"candidates": []}), (200, {"candidates": [{"content": {"parts": [{"text": "  "}]}}]})])
async def test_summarizer_failures_raise_without_leaking_the_key(status, payload):
    async def handler(request):
        return web.json_response(payload, status=status)

    runner, base = await gemini_server(handler)
    try:
        with pytest.raises(RuntimeError) as err:
            await GeminiSummarizer(base, "m", lambda: "SECRET-KEY")("r", "t")
    finally:
        await runner.cleanup()
    assert "SECRET-KEY" not in str(err.value)
