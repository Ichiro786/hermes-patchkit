from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("set_gemini_key", Path(__file__).resolve().parent.parent / "bin" / "set_gemini_key.py")
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)

KEY = "AI" + "zaSy" + "FakeFakeFakeFakeFakeFakeFake12345"


def make_env(tmp_path, text="OTHER=keep\nTELEGRAM_USERBOT_API_ID=1\n", mode=0o600):
    env = tmp_path / ".env"
    env.write_text(text)
    env.chmod(mode)
    return env


def test_appends_the_key_once_with_mode_600_and_prints_nothing_secret(tmp_path, capsys):
    env = make_env(tmp_path)
    assert helper.main(["--env-file", str(env)], reader=lambda _: KEY) == 0
    assert env.read_text() == f"OTHER=keep\nTELEGRAM_USERBOT_API_ID=1\nGEMINI_API_KEY={KEY}\n"
    assert env.stat().st_mode & 0o777 == 0o600
    shown = capsys.readouterr()
    assert KEY not in shown.out + shown.err
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".env.")]


AQ_KEY = "AQ." + "Ab9_-" * 10


@pytest.mark.parametrize("value", [AQ_KEY, KEY])
def test_accepts_both_the_current_aq_and_the_old_aiza_formats(tmp_path, value):
    env = make_env(tmp_path)
    assert helper.main(["--env-file", str(env)], reader=lambda _: value) == 0
    assert env.read_text().endswith(f"GEMINI_API_KEY={value}\n")


@pytest.mark.parametrize("value", ["AQ.", "AQ.short", "AQ " + "x" * 50, "AQ=" + "x" * 50, "BQ." + "x" * 50, "AQ." + "x" * 300, "AQ.\u00e9" + "x" * 50])
def test_rejects_malformed_aq_style_values(tmp_path, value):
    env = make_env(tmp_path)
    before = env.read_text()
    assert helper.main(["--env-file", str(env)], reader=lambda _: value) == 1
    assert env.read_text() == before


@pytest.mark.parametrize("existing", ["GEMINI_API_KEY=old\n", "GOOGLE_API_KEY=old\n", "export GEMINI_API_KEY=old\n"])
def test_never_overwrites_an_existing_key(tmp_path, existing):
    env = make_env(tmp_path, existing)
    assert helper.main(["--env-file", str(env)], reader=lambda _: KEY) == 2
    assert env.read_text() == existing


def test_rejects_malformed_input_loose_mode_and_symlink(tmp_path, capsys):
    env = make_env(tmp_path)
    assert helper.main(["--env-file", str(env)], reader=lambda _: "short") == 1
    assert helper.main(["--env-file", str(env)], reader=lambda _: "has space " * 5) == 1
    assert "GEMINI" not in env.read_text()
    env.chmod(0o644)
    assert helper.main(["--env-file", str(env)], reader=lambda _: KEY) == 2
    env.chmod(0o600)
    link = tmp_path / "link.env"
    link.symlink_to(env)
    assert helper.main(["--env-file", str(link)], reader=lambda _: KEY) == 2
    assert helper.main(["--env-file", str(tmp_path / "missing")], reader=lambda _: KEY) == 2
