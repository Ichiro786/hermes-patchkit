"""Hands the Telegram userbot session from the gateway adapter to the call sidecar and back.

The adapter holds an exclusive non-blocking flock on main.session.lock while connected. The sidecar takes the
very same lock, so the two can never use the session (one auth key) at the same time.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import subprocess
from pathlib import Path
from typing import Optional, Protocol


class HandoffError(Exception):
    pass


class FlagController(Protocol):
    def get(self) -> bool: ...
    def set(self, value: bool) -> None: ...


class HermesCliFlag:
    """Reads and writes platforms.telegram_userbot.enabled through the Hermes CLI; the gateway hot-applies it."""

    def __init__(self, cli: Path, profile: str, key: str):
        self.cli, self.profile, self.key = cli, profile, key

    def _run(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if k not in ("HERMES_HOME", "HERMES_RUNTIME_DIR", "HERMES_PYTHON", "VIRTUAL_ENV", "PYTHONPATH")}
        proc = subprocess.run(
            [str(self.cli), "--profile", self.profile, "config", *args],
            capture_output=True, text=True, timeout=60, env=env, check=False,
        )
        if proc.returncode != 0:
            raise HandoffError(f"hermes config {args[0]} failed (exit {proc.returncode})")
        return proc.stdout

    def get(self) -> bool:
        out = self._run("get", self.key).strip().splitlines()
        return bool(out) and out[-1].strip().lower() == "true"

    def set(self, value: bool) -> None:
        self._run("set", self.key, "true" if value else "false")


class Handoff:
    def __init__(self, lock_path: Path, state_path: Path, flag: FlagController, wait_s: float = 20.0, poll_s: float = 0.25, keep_on: bool = False):
        self.lock_path = lock_path
        self.state_path = state_path
        self.flag = flag
        self.wait_s = wait_s
        self.poll_s = poll_s
        self.keep_on = keep_on
        self._lock_file = None
        self._restore_to: Optional[bool] = None

    @property
    def held(self) -> bool:
        return self._lock_file is not None

    def _write_state(self, restore_to: bool) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump({"restore_enabled_to": restore_to}, stream)
        os.replace(tmp, self.state_path)

    def _try_lock(self) -> bool:
        if self.lock_path.is_symlink():
            raise HandoffError("session lock path is a symlink")
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.lock_path, flags, 0o600)
        stream = os.fdopen(fd, "a+")
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            return False
        self._lock_file = stream
        return True

    async def acquire(self) -> None:
        if self.held:
            raise HandoffError("session already held by this sidecar")
        if not self.lock_path.parent.is_dir():
            raise HandoffError("session directory missing")
        if self.keep_on:
            # The flag is always put back to on, so what it was before does not matter: skip reading it.
            # Each flag call is a Hermes CLI start (about 4 s), which is most of the time before a call rings.
            previous, restore = True, True
        else:
            previous = await asyncio.to_thread(self.flag.get)
            restore = previous
        self._restore_to = restore
        self._write_state(restore)
        try:
            if previous:
                await asyncio.to_thread(self.flag.set, False)
            deadline = asyncio.get_running_loop().time() + self.wait_s
            while not self._try_lock():
                if asyncio.get_running_loop().time() >= deadline:
                    raise HandoffError("the messaging session did not release within the wait window")
                await asyncio.sleep(self.poll_s)
        except BaseException:
            await self.release()
            raise

    async def release(self) -> None:
        stream, self._lock_file = self._lock_file, None
        if stream is not None:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
            finally:
                stream.close()
        restore, self._restore_to = self._restore_to, None
        if restore is None:
            return
        try:
            if restore:
                await asyncio.to_thread(self.flag.set, True)
        finally:
            self._clear_state()

    def _clear_state(self) -> None:
        try:
            self.state_path.unlink()
        except FileNotFoundError:
            pass

    async def ensure_on(self) -> bool:
        """Standing rule: Telegram stays on. True when the flag had to be switched back on."""
        if not self.keep_on or self.held:
            return False
        if await asyncio.to_thread(self.flag.get):
            return False
        await asyncio.to_thread(self.flag.set, True)
        return True

    async def recover(self) -> Optional[bool]:
        """After a sidecar crash: if the marker says Telegram was on, put it back. Returns the restored value."""
        if not self.state_path.is_file():
            return None
        try:
            restore = bool(json.loads(self.state_path.read_text()).get("restore_enabled_to"))
        except (ValueError, OSError):
            self._clear_state()
            return None
        if restore:
            await asyncio.to_thread(self.flag.set, True)
        self._clear_state()
        return restore
