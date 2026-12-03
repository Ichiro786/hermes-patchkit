"""Hermes API server client for the ask_hermes tool: start a run, poll it, stop it if abandoned."""
from __future__ import annotations

import asyncio
import time
from typing import Optional

import aiohttp

TERMINAL = {"completed", "failed", "cancelled", "interrupted"}


class HermesError(Exception):
    pass


class HermesClient:
    def __init__(self, base: str, key: str, *, poll_s: float = 1.0, http: Optional[aiohttp.ClientSession] = None):
        self.base = base.rstrip("/")
        self._key = key
        self.poll_s = poll_s
        self._http = http
        self._own = http is None

    async def _session(self) -> aiohttp.ClientSession:
        if self._http is None:
            self._http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        return self._http

    async def close(self) -> None:
        if self._own and self._http is not None:
            await self._http.close()
            self._http = None

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._key}"}

    async def hide_session(self, session_id: str) -> None:
        http = await self._session()
        async with http.patch(f"{self.base}/api/sessions/{session_id}", headers=self._headers(), json={"hidden": True}) as resp:
            if resp.status >= 400:
                raise HermesError(f"could not hide the session (HTTP {resp.status})")

    async def stop(self, run_id: str) -> None:
        try:
            http = await self._session()
            async with http.post(f"{self.base}/v1/runs/{run_id}/stop", headers=self._headers()):
                pass
        except Exception:
            pass

    async def run(self, text: str, instructions: str, session_id: str, timeout_s: float) -> str:
        http = await self._session()
        try:
            async with http.post(
                f"{self.base}/v1/runs",
                headers=self._headers(),
                json={"input": text, "instructions": instructions, "session_id": session_id},
            ) as resp:
                if resp.status >= 400:
                    raise HermesError(f"Hermes rejected the run (HTTP {resp.status})")
                run_id = (await resp.json()).get("run_id")
        except aiohttp.ClientError as exc:
            raise HermesError(f"Hermes API server unreachable ({type(exc).__name__})") from None
        if not run_id:
            raise HermesError("Hermes returned no run id")
        armed = True
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                await asyncio.sleep(self.poll_s)
                try:
                    async with http.get(f"{self.base}/v1/runs/{run_id}", headers=self._headers()) as resp:
                        run = await resp.json() if resp.status < 400 else {}
                except aiohttp.ClientError:
                    run = {}
                status = run.get("status", "unknown")
                if status in TERMINAL:
                    armed = False
                    if status != "completed":
                        raise HermesError(f"Hermes run {status}")
                    return str(run.get("output") or "")
                if time.monotonic() >= deadline:
                    raise HermesError(f"Hermes did not finish within {int(timeout_s)}s")
        finally:
            if armed:
                await asyncio.shield(self.stop(run_id))
