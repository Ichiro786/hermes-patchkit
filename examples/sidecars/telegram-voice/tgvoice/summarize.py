"""Call summary from a plain Gemini text model: no Hermes agent turn, so no extra thread and no extra push."""
from __future__ import annotations

from typing import Callable, Optional

import aiohttp

PROMPT = (
    "Write a two to four sentence summary of this voice call for {owner}, listing any follow-ups or decisions. "
    "Plain text, no markdown, no preamble.\n\nCall reason: {reason}\n\nTranscript:\n{transcript}"
)


class GeminiSummarizer:
    def __init__(self, base: str, model: str, key_fn: Callable[[], str], timeout_s: float = 30.0):
        self.base = base.rstrip("/")
        self.model = model
        self.key_fn = key_fn
        self.timeout_s = timeout_s

    async def __call__(self, reason: str, transcript: str, owner: str = "the owner") -> str:
        url = f"{self.base}/models/{self.model}:generateContent"
        body = {
            "contents": [{"role": "user", "parts": [{"text": PROMPT.format(owner=owner, reason=reason, transcript=transcript)}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 400},
        }
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout_s)) as http:
            async with http.post(url, json=body, headers={"x-goog-api-key": self.key_fn()}) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"summary model returned HTTP {resp.status}")
                data = await resp.json()
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts")) or []
        text = " ".join(str(p.get("text", "")).strip() for p in parts if isinstance(p, dict)).strip()
        if not text:
            raise RuntimeError("summary model returned no text")
        return text
