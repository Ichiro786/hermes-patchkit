"""Entry point: `python -m tgvoice serve | probe`."""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys

from aiohttp import web

from .call_manager import CallManager
from .config import Config
from .gemini_live import LiveSession, probe
from .handoff import Handoff, HermesCliFlag
from .hermes_client import HermesClient
from .secrets import SecretError, gemini_key, team_key, telegram_api
from .server import build_app, ensure_token
from .summarize import GeminiSummarizer
from .thread import ThreadWriter
from .transport import PyTgCallsTransport


def make_manager(cfg: Config) -> CallManager:
    flag = HermesCliFlag(cfg.hermes_cli, cfg.hermes_profile, cfg.platform_flag)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=cfg.lock_wait_s, keep_on=cfg.keep_telegram_on)

    def transport():
        api_id, api_hash = telegram_api(cfg.profile_env)
        return PyTgCallsTransport(cfg.session_path, api_id, api_hash, in_rate=cfg.in_rate, out_rate=cfg.out_rate)

    def live(setup):
        return LiveSession(cfg.gemini_url, gemini_key(cfg.profile_env), setup)

    class LazyHermes:
        async def run(self, text, instructions, session_id, timeout_s):
            client = HermesClient(cfg.hermes_base, team_key(cfg.team_keys_file, cfg.team_key_name))
            try:
                return await client.run(text, instructions, session_id, timeout_s)
            finally:
                await client.close()

        async def hide_session(self, session_id):
            client = HermesClient(cfg.hermes_base, team_key(cfg.team_keys_file, cfg.team_key_name))
            try:
                await client.hide_session(session_id)
            finally:
                await client.close()

    summarizer = GeminiSummarizer(cfg.gemini_rest, cfg.summary_model, lambda: gemini_key(cfg.profile_env))
    writer = ThreadWriter(cfg.profile_home, cfg.agent_root)
    return CallManager(cfg, handoff, transport, live, LazyHermes(), summarizer=summarizer, writer=writer)


async def serve(cfg: Config) -> None:
    problems = cfg.problems()
    if problems:
        raise SystemExit("tgvoice cannot start: " + "; ".join(problems))
    token = ensure_token(cfg.token_path)
    manager = make_manager(cfg)
    restored = await manager.handoff.recover()
    if restored is not None:
        logging.warning("recovered an interrupted handoff; messaging flag restored to %s", restored)
    if await manager.handoff.ensure_on():
        logging.warning("the Telegram messaging flag was off; switched it back on (keep_telegram_on)")
    app = build_app(cfg, manager, token)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, cfg.listen_host, cfg.listen_port)
    await site.start()
    logging.info("tgvoice sidecar listening on %s:%s", cfg.listen_host, cfg.listen_port)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    await manager.shutdown()
    await runner.cleanup()


async def run_probe(cfg: Config) -> int:
    try:
        key = gemini_key(cfg.profile_env)
    except SecretError as exc:
        print(f"PROBE BLOCKED: {exc}")
        return 3
    result = await probe(cfg.gemini_url, key, cfg.model, cfg.voice)
    print(f"model={cfg.model} ok={result['ok']} got_audio={result['got_audio']} error={result['error']} text={result['text']!r}")
    return 0 if result["ok"] else 1


async def run_probe_tools(cfg: Config) -> int:
    from .call_manager import ASK_HERMES, END_CALL
    from .gemini_live import LiveError, LiveSetup

    try:
        key = gemini_key(cfg.profile_env)
    except SecretError as exc:
        print(f"PROBE BLOCKED: {exc}")
        return 3
    setup = LiveSetup(
        model=cfg.model, voice=cfg.voice, pause_ms=cfg.pause_ms, functions=[ASK_HERMES, END_CALL],
        system_instruction="You are a phone assistant. For any question about the owner's calendar you must call ask_hermes, then say the answer aloud in one short sentence.",
    )
    session = LiveSession(cfg.gemini_url, key, setup, connect_timeout=15)
    seen = {"tool_call": None, "audio_after_tool": False, "text": "", "error": None}
    try:
        await session.start()
        session.send_text("What is on my calendar tomorrow?")
        loop = asyncio.get_running_loop()
        end = loop.time() + 45
        while loop.time() < end:
            event = await asyncio.wait_for(session.events.get(), max(0.1, end - loop.time()))
            if event.kind == "tool_call" and seen["tool_call"] is None:
                seen["tool_call"] = event.data["name"]
                session.send_tool_response(event.data["id"], event.data["name"], {"answer": "Tomorrow you have a dentist appointment at four in the afternoon."})
            elif event.kind == "audio" and seen["tool_call"]:
                seen["audio_after_tool"] = True
            elif event.kind == "output_text" and seen["tool_call"]:
                seen["text"] += event.data
            elif event.kind == "turn_complete" and seen["audio_after_tool"]:
                break
            elif event.kind == "closed":
                seen["error"] = event.data
                break
    except LiveError as exc:
        seen["error"] = exc.kind
    except asyncio.TimeoutError:
        seen["error"] = "timeout"
    finally:
        await session.stop()
    said_it = "dentist" in seen["text"].lower() or "four" in seen["text"].lower() or "4" in seen["text"]
    ok = seen["tool_call"] == "ask_hermes" and seen["audio_after_tool"] and seen["error"] is None
    print(f"model={cfg.model} voice={cfg.voice} tool_called={seen['tool_call']} audio_after_tool={seen['audio_after_tool']} answer_spoken={said_it} error={seen['error']} text={seen['text']!r}")
    return 0 if ok else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tgvoice")
    parser.add_argument("command", choices=["serve", "probe", "probe-tools"])
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config.from_env()
    if args.command == "probe":
        return asyncio.run(run_probe(cfg))
    if args.command == "probe-tools":
        return asyncio.run(run_probe_tools(cfg))
    asyncio.run(serve(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
