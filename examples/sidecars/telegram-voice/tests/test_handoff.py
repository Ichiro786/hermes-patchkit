from __future__ import annotations

import asyncio
import fcntl
import json
import os

import pytest

from conftest import FakeFlag
from tgvoice.handoff import Handoff, HandoffError


def hold_lock(path):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    stream = os.fdopen(fd, "a+")
    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return stream


async def test_disables_then_restores_the_flag_and_holds_the_same_lock(cfg, handoff, flag):
    await handoff.acquire()
    assert handoff.held and flag.value is False
    other = os.fdopen(os.open(cfg.lock_path, os.O_RDWR | os.O_APPEND), "a+")
    with pytest.raises(OSError):
        fcntl.flock(other.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    other.close()
    assert json.loads(cfg.handoff_state.read_text()) == {"restore_enabled_to": True}
    await handoff.release()
    assert flag.value is True and flag.history == [False, True]
    assert not cfg.handoff_state.exists() and not handoff.held


async def test_flag_that_was_off_stays_off(cfg):
    flag = FakeFlag(False)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1, poll_s=0.05)
    await handoff.acquire()
    await handoff.release()
    assert flag.value is False and flag.history == []


async def test_waits_for_the_adapter_to_release_the_lock(cfg, flag):
    adapter = hold_lock(cfg.lock_path)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=2, poll_s=0.05)
    asyncio.get_running_loop().call_later(0.4, adapter.close)
    await handoff.acquire()
    assert handoff.held
    await handoff.release()


async def test_gives_up_and_restores_when_the_lock_never_frees(cfg, flag):
    adapter = hold_lock(cfg.lock_path)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=0.4, poll_s=0.05)
    with pytest.raises(HandoffError, match="did not release"):
        await handoff.acquire()
    adapter.close()
    assert flag.value is True and not handoff.held and not cfg.handoff_state.exists()


async def test_refuses_a_symlinked_lock(cfg, flag, tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("")
    cfg.lock_path.symlink_to(target)
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=0.3, poll_s=0.05)
    with pytest.raises(HandoffError, match="symlink"):
        await handoff.acquire()
    assert flag.value is True


async def test_recover_restores_the_flag_after_a_crash(cfg):
    flag = FakeFlag(False)
    cfg.handoff_state.parent.mkdir(parents=True, exist_ok=True)
    cfg.handoff_state.write_text(json.dumps({"restore_enabled_to": True}))
    handoff = Handoff(cfg.lock_path, cfg.handoff_state, flag, wait_s=1)
    assert await handoff.recover() is True
    assert flag.value is True and not cfg.handoff_state.exists()
    assert await handoff.recover() is None


async def test_cannot_acquire_twice(cfg, handoff):
    await handoff.acquire()
    with pytest.raises(HandoffError):
        await handoff.acquire()
    await handoff.release()
