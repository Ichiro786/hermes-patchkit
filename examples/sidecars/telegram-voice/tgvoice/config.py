"""Sidecar configuration. Secrets are never stored here; see secrets.py.

Everything that identifies a person, an account or a machine comes from the environment (TGV_*), never from code.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

GEMINI_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)
HOME = Path.home()
TRUE = {"1", "true", "yes", "on"}


@dataclass
class Config:
    owner_id: int = 0
    expected_account_id: int = 0
    owner_name: str = "the owner"
    assistant_name: str = "Assistant"
    hermes_profile: str = "default"
    profile_home: Path = None  # type: ignore[assignment]  (resolved in __post_init__)
    data_dir: Path = HOME / ".local/state/tgvoice"
    team_keys_file: Path = HOME / ".hermes/team-api-keys.env"
    team_key_name: str = ""
    listen_host: str = "127.0.0.1"
    listen_port: int = 8798
    hermes_cli: Path = HOME / ".local/bin/hermes"
    platform_flag: str = "platforms.telegram_userbot.enabled"
    hermes_base: str = ""
    gemini_url: str = GEMINI_URL
    model: str = "gemini-4-live"
    voice: str = "en-gb-assistant-2"
    speech_language: str = ""
    voice_instructions: str = ""
    ring_timeout_s: int = 45
    max_call_s: int = 900
    silence_hangup_s: int = 180
    pause_ms: int = 450
    hangup_grace_s: float = 3.0
    hermes_timeout_s: int = 180
    max_silent_tools: int = 5
    lock_wait_s: float = 20.0
    in_rate: int = 16000
    out_rate: int = 24000
    out_frame_ms: int = 10
    summary_timeout_s: int = 60
    send_summary: bool = True
    record_calls: bool = False
    keep_telegram_on: bool = True
    summary_model: str = "gemini-3.8-flash"
    gemini_rest: str = "https://generativelanguage.googleapis.com/v1beta"
    agent_root: Path = HOME / ".hermes/hermes-agent"
    thread_context_messages: int = 8
    thread_context_chars: int = 2500
    tool_call_delay_s: float = 8.0
    callback_delay_s: float = 3.0
    callback_cooldown_s: float = 120.0
    answer_incoming: bool = False
    incoming_max_age_s: float = 50.0
    incoming_settle_s: float = 1.0
    incoming_cooldown_s: float = 15.0
    extra: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        profile = self.hermes_profile or "default"
        if not self.profile_home:
            self.profile_home = HOME / ".hermes" if profile == "default" else HOME / ".hermes" / "profiles" / profile
        self.profile_home = Path(self.profile_home)
        if not self.team_key_name:
            self.team_key_name = f"TEAM_API_KEY_{profile.upper().replace('-', '_')}"
        if not self.hermes_base:
            self.hermes_base = "http://127.0.0.1:8642" + ("" if profile == "default" else f"/p/{profile}")

    @property
    def state_db(self) -> Path:
        return self.profile_home / "state.db"

    @property
    def thread_key(self) -> str:
        return f"agent:{self.hermes_profile}:telegram_userbot:dm:{self.owner_id}"

    @property
    def work_dir(self) -> Path:
        return self.profile_home / "telegram_userbot"

    @property
    def session_path(self) -> Path:
        return self.work_dir / "main.session"

    @property
    def lock_path(self) -> Path:
        return self.work_dir / "main.session.lock"

    @property
    def profile_env(self) -> Path:
        return self.profile_home / ".env"

    @property
    def token_path(self) -> Path:
        return self.data_dir / "sidecar.token"

    @property
    def calls_dir(self) -> Path:
        return self.data_dir / "calls"

    @property
    def handoff_state(self) -> Path:
        return self.data_dir / "handoff.json"

    def problems(self) -> list[str]:
        found = []
        if not self.owner_id:
            found.append("TGV_OWNER_ID is not set (the Telegram user id of the only person this sidecar may call)")
        if self.expected_account_id and self.expected_account_id == self.owner_id:
            found.append("TGV_EXPECTED_ACCOUNT_ID must be the assistant account, not the owner")
        return found

    @classmethod
    def from_env(cls, environ=None) -> "Config":
        env = os.environ if environ is None else environ
        kw: dict = {}

        def text(name: str, key: str) -> None:
            if env.get(name):
                kw[key] = env[name]

        def number(name: str, key: str, kind=int) -> None:
            if env.get(name):
                kw[key] = kind(env[name])

        def path(name: str, key: str) -> None:
            if env.get(name):
                kw[key] = Path(env[name]).expanduser()

        number("TGV_OWNER_ID", "owner_id")
        number("TGV_EXPECTED_ACCOUNT_ID", "expected_account_id")
        text("TGV_OWNER_NAME", "owner_name")
        text("TGV_ASSISTANT_NAME", "assistant_name")
        text("TGV_PROFILE", "hermes_profile")
        path("TGV_PROFILE_HOME", "profile_home")
        path("TGV_DATA_DIR", "data_dir")
        path("TGV_TEAM_KEYS_FILE", "team_keys_file")
        text("TGV_TEAM_KEY_NAME", "team_key_name")
        path("TGV_HERMES_CLI", "hermes_cli")
        path("TGV_AGENT_ROOT", "agent_root")
        text("TGV_HERMES_BASE", "hermes_base")
        number("TGV_PORT", "listen_port")
        text("TGV_MODEL", "model")
        text("TGV_VOICE", "voice")
        text("TGV_SUMMARY_MODEL", "summary_model")
        text("TGV_VOICE_INSTRUCTIONS", "voice_instructions")
        number("TGV_PAUSE_MS", "pause_ms")
        if env.get("TGV_ANSWER_INCOMING"):
            kw["answer_incoming"] = env["TGV_ANSWER_INCOMING"].strip().lower() in TRUE
        return cls(**kw)
