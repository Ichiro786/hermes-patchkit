#!/usr/bin/env python3
"""Add the Gemini API key to a Hermes profile .env (TGV_PROFILE, default: the default profile). Run it yourself in a terminal; input is hidden and never printed."""
from __future__ import annotations

import argparse
import getpass
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

NAME = "GEMINI_API_KEY"
CONFLICTS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


def default_env() -> Path:
    home = os.environ.get("TGV_PROFILE_HOME")
    if home:
        return Path(home).expanduser() / ".env"
    profile = os.environ.get("TGV_PROFILE", "default")
    base = Path.home() / ".hermes"
    return (base if profile == "default" else base / "profiles" / profile) / ".env"


DEFAULT_ENV = default_env()


KEY_FORMATS = (
    re.compile(r"AIza[A-Za-z0-9_\-]{30,200}"),
    re.compile(r"AQ\.[A-Za-z0-9_\-]{30,200}"),
)


def valid_key(value: str) -> bool:
    return any(pattern.fullmatch(value) for pattern in KEY_FORMATS)


def main(argv=None, reader=getpass.getpass) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV)
    args = parser.parse_args(argv)
    env = args.env_file
    if env.is_symlink() or not env.is_file():
        print("The profile .env is missing or is a symlink; stopping.", file=sys.stderr)
        return 2
    if stat.S_IMODE(env.stat().st_mode) != 0o600:
        print("The profile .env must be mode 600; stopping.", file=sys.stderr)
        return 2
    text = env.read_text()
    for key in CONFLICTS:
        if re.search(rf"^\s*(?:export\s+)?{key}=", text, re.M):
            print(f"{key} already exists in the profile .env; stopping so nothing is overwritten.", file=sys.stderr)
            return 2
    value = reader("Gemini API key (hidden): ").strip()
    if not valid_key(value):
        print("That is not a Gemini API key format (AQ. followed by key characters, or the older AIza format). Nothing saved.", file=sys.stderr)
        return 1
    if text and not text.endswith("\n"):
        text += "\n"
    fd, tmp = tempfile.mkstemp(dir=env.parent, prefix=".env.")
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(text + f"{NAME}={value}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, env)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    print(f"Saved {NAME} to the profile .env (mode 600). The value was not printed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
