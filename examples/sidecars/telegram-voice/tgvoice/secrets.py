"""Read-only access to the few named secrets the sidecar needs. Values are never logged or written."""
from __future__ import annotations

import os
import stat
from pathlib import Path

ATLAS_ENV_NAMES = frozenset(
    {"GOOGLE_API_KEY", "GEMINI_API_KEY", "TELEGRAM_USERBOT_API_ID", "TELEGRAM_USERBOT_API_HASH"}
)


class SecretError(Exception):
    """Raised with the entry NAME only, never a value."""


def parse_env_file(path: Path, names) -> dict[str, str]:
    wanted = set(names)
    if path.is_symlink() or not path.is_file():
        raise SecretError(f"env file missing or not a regular file: {path.name}")
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise SecretError(f"env file {path.name} must be mode 600")
    found: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or key not in wanted:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:
            found[key] = value
    return found


def gemini_key(profile_env: Path, environ=None) -> str:
    environ = os.environ if environ is None else environ
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        if environ.get(name):
            return environ[name]
    found = parse_env_file(profile_env, ("GOOGLE_API_KEY", "GEMINI_API_KEY"))
    for name in ("GOOGLE_API_KEY", "GEMINI_API_KEY"):
        if found.get(name):
            return found[name]
    raise SecretError("no Gemini key: set GOOGLE_API_KEY or GEMINI_API_KEY in the Hermes profile .env")


def team_key(path: Path, name: str) -> str:
    found = parse_env_file(path, (name,))
    if not found.get(name):
        raise SecretError(f"{name} not found in team api keys file")
    return found[name]


def telegram_api(profile_env: Path) -> tuple[int, str]:
    found = parse_env_file(profile_env, ("TELEGRAM_USERBOT_API_ID", "TELEGRAM_USERBOT_API_HASH"))
    try:
        return int(found["TELEGRAM_USERBOT_API_ID"]), found["TELEGRAM_USERBOT_API_HASH"]
    except (KeyError, ValueError) as exc:
        raise SecretError("TELEGRAM_USERBOT_API_ID / TELEGRAM_USERBOT_API_HASH missing or invalid") from exc
