# Telegram voice calls for a Hermes assistant

A loopback sidecar that lets a Hermes assistant **place and answer 1:1 Telegram voice calls with its owner**, over the
same userbot account the `telegram_userbot` platform plugin (patch 079) already uses. The voice is
[Gemini Live](https://ai.google.dev/gemini-api/docs/live); anything beyond small talk is handed back to the assistant's
normal Hermes agent (`ask_hermes`), and every call is written into the assistant's single Telegram conversation so it
remembers it afterwards.

Target: Hermes `v0.23.5`, the userbot from `patches/v0.23.5/079-...`, optionally `085-...` (missed-call callback and
answering a ringing call). Linux, Python 3.12 for the sidecar.

## What it does

| Capability | How |
|---|---|
| Assistant calls the owner | Hermes tool `telegram_call_owner(reason, details)`. Returns at once; the call starts about 8 s later so the reply that triggered it is delivered first. |
| Owner called and nobody picked up | Patch 085 sees the missed-call service message and the sidecar rings the owner back (once per 2 minutes). |
| Owner calls and the assistant answers | Opt-in (`TGV_ANSWER_INCOMING=1`). Patch 085 forwards the ringing call; the sidecar takes over the session and answers. See [Answering a ringing call](#answering-a-ringing-call). |
| Memory of the call | A note with the summary and the transcript is appended to the assistant's Telegram session through Hermes's persistence API. No second thread is created. |
| Call summary | Written by a plain Gemini text model and sent to the owner on Telegram. No extra agent turn. |

## Design

**One Telegram session, one process at a time.** The userbot adapter holds an exclusive lock on
`telegram_userbot/main.session.lock` while it is connected. Two processes on one auth key risk `AUTH_KEY_DUPLICATED` and a
dead session, so the sidecar never overlaps with the adapter. For each call it:

1. sets `platforms.telegram_userbot.enabled` to `false` (`hermes config set`); the running gateway applies it live and the
   adapter disconnects and releases the lock. With `keep_telegram_on` the previous value is not even read (it is always
   restored to `true`), which saves one Hermes CLI start of about 4 s; without it the previous value is remembered and restored;
2. takes the same lock, opens the existing file session (no second session, no string session, no copy), runs
   py-tgcalls 3.x, and bridges the audio to Gemini Live;
3. sends the summary, closes, releases the lock, and sets the flag back. With `keep_telegram_on` (the default) the flag is
   always restored to `true`, and a crash marker (`handoff.json`) lets a restarted sidecar repair it.

Cost: Telegram text is not received while a call runs; Telegram queues it and the adapter gets it when it reconnects.

**Owner only.** The only callee and the only caller that is ever answered is `TGV_OWNER_ID`. No tool takes a destination.
The sidecar listens on `127.0.0.1` with a random bearer token (`sidecar.token`, mode 600) and rejects unknown request keys.

**The one thread.** The Hermes API server refuses to run a turn inside a session owned by another transport
(`permission_denied`, by design). So the sidecar reads the thread from `state.db` read-only and writes the call record
with `bridge/mirror_bridge.py`, run in Hermes's own Python, through `persistence_assembly.open_persistence(...).messages.append`,
the same path Hermes uses to mirror cron and `send_message` deliveries. Lookups during a call (`ask_hermes`) use a hidden
scratch session that is hidden again afterwards; they never create a visible thread.

## Install

```bash
cd examples/sidecars/telegram-voice
python3.12 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt

# 1. Gemini key, typed at a hidden prompt, written to the profile .env (mode 600). Accepts AIza... and AQ.... keys.
TGV_PROFILE=<profile> .venv/bin/python bin/set_gemini_key.py

# 2. Configuration (no secrets): TGV_OWNER_ID is required.
bash deploy/install-service.sh        # creates ~/.config/tgvoice/tgvoice.env, fill it in, then run it again

# 3. The Hermes plugin (profile-local), then enable it
cp -r plugin/telegram_voice ~/.hermes/profiles/<profile>/plugins/telegram-voice
hermes --profile <profile> plugins enable telegram-voice
```

The plugin tools appear in new sessions. The sidecar's data directory defaults to `~/.local/state/tgvoice`; the plugin
reads the same default, so no extra wiring is needed.

Check it: `.venv/bin/python -m tgvoice probe` makes one real Gemini Live round trip (needs the key).

### Configuration (`TGV_*`)

| Variable | Default | Meaning |
|---|---|---|
| `TGV_OWNER_ID` | required | Telegram id of the only person called or answered |
| `TGV_EXPECTED_ACCOUNT_ID` | unset | Refuse to run unless the session belongs to this (assistant) account |
| `TGV_OWNER_NAME`, `TGV_ASSISTANT_NAME` | `the owner`, `Assistant` | Used in the persona and the thread notes |
| `TGV_PROFILE` / `TGV_PROFILE_HOME` | `default` | Which Hermes profile owns the userbot |
| `TGV_TEAM_KEYS_FILE`, `TGV_TEAM_KEY_NAME` | `~/.hermes/team-api-keys.env`, `TEAM_API_KEY_<PROFILE>` | API-server key for `ask_hermes` |
| `TGV_MODEL`, `TGV_VOICE`, `TGV_PAUSE_MS` | `gemini-4-live`, `en-gb-assistant-2`, `450` | Voice. `TGV_PAUSE_MS` is the silence before the assistant answers. |
| `TGV_ANSWER_INCOMING` | off | Answer a ringing call from the owner |
| `TGV_DATA_DIR`, `TGV_PORT` | `~/.local/state/tgvoice`, `8798` | |

## HTTP API (loopback, bearer token)

- `GET /health`
- `POST /calls {reason, details, delay_s?, source?}` places a call; `source: "missed_call"` also needs `caller_id` equal to the owner and is rate limited (429)
- `POST /incoming {update}` answers a ringing call (see below); `403` when disabled or the caller is not the owner, `409` busy, `410` stopped ringing, `429` too soon
- `GET /calls`, `GET /calls/{id}` return the record (status: `scheduled`, `handing_off`, `ringing`, `in_progress`, `ending`, then `completed`, `no_answer`, `rejected`, `abandoned`, `cancelled` or `failed`)
- `POST /calls/active/hangup`

A call's final status is only set after the summary, the thread note and the session release, so `completed` means the
cleanup really finished (`ending` is shown until then).

## Answering a ringing call

The adapter is the only process that sees a ring in time, because it holds the session. Patch 085 therefore:

1. checks the caller is on the allowlist (an explicit id, never `*`), the call is addressed to the assistant account and is not a video call;
2. posts the raw `UpdatePhoneCall` to `/incoming`, where the sidecar **re-validates it from the update itself** (caller, addressee, voice only, not stale), never from the request body;
3. only if the sidecar accepted it, tells Telegram the call was received (so the caller sees "ringing" instead of the call timing out).

The sidecar then runs the normal handoff, feeds the ring to py-tgcalls' own update handler (py-tgcalls then accepts the call
and does the key exchange), and starts the conversation. If anything fails the call simply rings out, becomes a missed call
and the callback path rings the owner back.

**Cost and risk, measured by the sidecar on every call** (`handoff_ms`, `transport_ms`, `live_ms`,
`ring_age_ms_at_answer` in the call record): the answer is not instant. It has to disconnect the messaging adapter, take
the session, connect, and connect Gemini Live before accepting. Telegram rings for a limited time (a ring older than
`incoming_max_age_s`, 50 s, is not answered). Read those numbers from the first real calls before relying on it. If the
latency is too high, the clean fix is a second, separately signed-in session for the sidecar alone (no handoff, no
disconnect), which needs a second login and is deliberately not done here.

## Tests

```bash
.venv/bin/python -m pytest -q                      # sidecar
(cd plugin && ../.venv/bin/python -m pytest -q)    # plugin tools
TGV_TEST_STATE_DB=~/.hermes/profiles/<p>/state.db .venv/bin/python -m pytest -q tests/test_writer_and_summarizer.py   # real thread write, on a scratch copy
```

Run them with a clean environment (`env -u PYTHONPATH -u VIRTUAL_ENV`): a stray `PYTHONPATH` pulls Hermes's own numpy into
the venv. The adapter hooks are tested by `tests/plugins/test_telegram_userbot_voice_calls.py` inside patch 085.

## Operations

- Logs: `journalctl --user -u tgvoice.service`. Call records: `<data dir>/calls/<id>.json` (no keys, hashes or phone numbers are ever logged).
- Voice pace is a property of the Gemini voice, not of the prompt (measured: all male voices 2.6 to 3.0 words/s, wording changed it by about 1 percent); `bin/pace_check.py` measures it.
- Mem0 with the Ollama provider needs the `ollama` Python package declared as a plugin dependency, or Hermes drops it the next
  time it rebuilds its environment. See `docs/en/telegram-voice.md`.
