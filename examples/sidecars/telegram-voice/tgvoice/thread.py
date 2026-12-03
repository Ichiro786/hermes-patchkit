"""The one Telegram thread: find the assistant's Telegram session and read its recent conversation (read-only)."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

_SKIP_ROLES = ("session_meta", "tool", "system")


class Thread:
    def __init__(self, db_path: Path, session_key: str, max_messages: int = 8, max_chars: int = 2500):
        self.db_path = Path(db_path)
        self.session_key = session_key
        self.max_messages = max_messages
        self.max_chars = max_chars

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        return conn

    def session_id(self) -> Optional[str]:
        try:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT id FROM sessions WHERE session_key = ? AND source = 'telegram_userbot' "
                    "AND COALESCE(archived, 0) = 0 ORDER BY started_at DESC LIMIT 1",
                    (self.session_key,),
                ).fetchone()
        except sqlite3.Error:
            return None
        return str(row["id"]) if row else None

    @staticmethod
    def _text(content) -> str:
        if isinstance(content, str):
            stripped = content.strip()
            if stripped[:1] in "[{":
                try:
                    content = json.loads(stripped)
                except ValueError:
                    return stripped
            else:
                return stripped
        if isinstance(content, list):
            parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in (None, "text")]
            return " ".join(x.strip() for x in parts if x and x.strip())
        return ""

    def recent(self) -> list[tuple[str, str]]:
        sid = self.session_id()
        if not sid:
            return []
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT role, content FROM messages WHERE session_id = ? AND COALESCE(active, 1) = 1 "
                    "AND role IN ('user', 'assistant') ORDER BY id DESC LIMIT ?",
                    (sid, self.max_messages * 3),
                ).fetchall()
        except sqlite3.Error:
            return []
        out: list[tuple[str, str]] = []
        for row in reversed(rows):
            text = self._text(row["content"])
            if text:
                out.append((row["role"], text))
        return out[-self.max_messages:]

    def context_block(self, owner_name: str = "Owner", assistant_name: str = "Assistant") -> str:
        lines = []
        for role, text in self.recent():
            who = owner_name if role == "user" else assistant_name
            lines.append(f"{who}: {' '.join(text.split())[:600]}")
        block = "\n".join(lines)
        return block[-self.max_chars:] if block else ""


BRIDGE = Path(__file__).resolve().parent.parent / "bridge" / "mirror_bridge.py"


def find_hermes_python(hermes_home: Path, agent_root: Path) -> Optional[Path]:
    """Hermes's own interpreter: TGV_HERMES_PYTHON, else the newest install venv that can import the persistence API."""
    override = os.environ.get("TGV_HERMES_PYTHON")
    candidates = [Path(override)] if override else sorted(
        (hermes_home / "installs").glob("*/environments/*/venv/bin/python"), key=lambda p: p.stat().st_mtime, reverse=True
    )
    probe = f"import sys; sys.path.insert(0, {str(agent_root)!r}); import persistence_assembly"
    for python in candidates:
        try:
            done = subprocess.run([str(python), "-B", "-c", probe], capture_output=True, timeout=60, env=_clean_env(hermes_home))
        except (OSError, subprocess.SubprocessError):
            continue
        if done.returncode == 0:
            return python
    return None


def _clean_env(hermes_home: Path) -> dict:
    drop = ("PYTHONPATH", "VIRTUAL_ENV", "PYTHONHOME", "HERMES_RUNTIME_DIR", "HERMES_PYTHON")
    env = {k: v for k, v in os.environ.items() if k not in drop}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


class ThreadWriter:
    """Adds a note to the Telegram thread. The session has one owner, so this goes through Hermes's own
    persistence API (as cron and send_message deliveries do), never through the API server."""

    def __init__(self, profile_home: Path, agent_root: Path, hermes_home: Optional[Path] = None, runner: Optional[Callable] = None):
        self.profile_home = Path(profile_home)
        self.agent_root = Path(agent_root)
        self.hermes_home = Path(hermes_home) if hermes_home else self.profile_home.parent.parent
        self._runner = runner or self._run
        self._python: Optional[Path] = None

    def _run(self, session_id: str, text: str) -> bool:
        if self._python is None:
            self._python = find_hermes_python(self.hermes_home, self.agent_root)
        if self._python is None:
            return False
        env = _clean_env(self.hermes_home)
        env["HERMES_HOME"] = str(self.profile_home)
        env["HERMES_AGENT_ROOT"] = str(self.agent_root)
        done = subprocess.run(
            [str(self._python), "-B", str(BRIDGE)],
            input=json.dumps({"session_id": session_id, "text": text}),
            capture_output=True, text=True, timeout=90, env=env,
        )
        return done.returncode == 0 and done.stdout.strip().endswith("ok")

    async def record(self, session_id: str, text: str) -> bool:
        try:
            return bool(await asyncio.to_thread(self._runner, session_id, text))
        except Exception:
            return False
