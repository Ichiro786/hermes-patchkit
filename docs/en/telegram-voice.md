# Telegram voice calls for the userbot (Hermes v0.23.5)

This extends [the Telegram userbot](telegram-userbot-v0.23.5.md) so the assistant can place and answer 1:1 voice calls
with its owner. It is two things that work together and are both opt-in:

| Piece | Where | What it is |
|---|---|---|
| Patch `085-telegram-userbot-voice-calls` | `patches/v0.23.5/` (depends on `079`) | Two small, fail-soft hooks in the `telegram_userbot` adapter: ring the owner back after a missed call, and forward a ringing call to the sidecar. |
| `telegram-voice` sidecar and plugin | `examples/sidecars/telegram-voice/` | A loopback process that holds the Telegram session for the length of one call, bridges the audio to Gemini Live, and writes the call into the assistant's Telegram thread. Includes the Hermes plugin with the `telegram_call_owner` / `telegram_call_status` tools. |

The sidecar's own README has the design, install steps, configuration and API:
[`examples/sidecars/telegram-voice/README.md`](../../examples/sidecars/telegram-voice/README.md).

## Apply the patch (scratch first, as for 079)

```sh
PATCH=patches/v0.23.5/085-telegram-userbot-voice-calls.patch
git -C "$SCRATCH/hermes-agent" apply --check "$PATCH"     # after 079 is applied
git -C "$SCRATCH/hermes-agent" apply "$PATCH"
git -C "$SCRATCH/hermes-agent" apply --reverse --check "$PATCH"
```

Focused tests: `tests/plugins/test_telegram_userbot_voice_calls.py` (27 tests, no Telethon needed) plus the existing
079 suites, which all still pass with the patch applied (144).

The hooks only run when the sidecar is installed (its token file exists and it listens on loopback). Without it the
adapter behaves exactly as before. A gateway restart is needed to load the patched adapter; the adapter's behaviour for
text messages does not change.

## Safety properties worth reviewing

- Loopback only: the adapter refuses any sidecar address that is not `127.0.0.1`, `localhost` or `::1`, and never logs the token.
- A ring is forwarded only if the caller is in the adapter's allowlist **as an explicit id** (a `*` wildcard never matches), is not the assistant's own account, the call is addressed to the assistant and is not a video call.
- The sidecar does not trust the adapter: it decodes the Telegram update again and checks the caller, addressee, age and type itself, and answers nothing unless `TGV_ANSWER_INCOMING` is set.
- Neither hook can break messaging: handler registration is wrapped so a failure only logs, and every failure while handling a ring or a missed call is caught.

## Mem0 with Ollama: declare `ollama` or Hermes drops it

If a profile uses the Mem0 memory plugin with the Ollama provider (`mem0.json` has `"provider": "ollama"`), the `ollama`
Python package must be a **declared** dependency. Mem0's setup wizard installs it with a plain `uv pip install`, outside the
Hermes package manager. The next time Hermes rebuilds its environment (for example when another plugin with
dependencies is admitted, such as this one's Telethon) it rebuilds from declarations, silently drops `ollama`, and Mem0
then fails to start with `The 'ollama' library is required`.

Fix, in the profile's mem0 plugin (`~/.hermes/profiles/<profile>/plugins/mem0/`):

```diff
--- a/pyproject.toml
+++ b/pyproject.toml
@@
 dependencies = [
     "mem0ai>=2.0.10,<3",
     "httpx>=0.27,<1",
+    "ollama>=0.6,<1",
 ]
--- a/plugin.yaml
+++ b/plugin.yaml
@@
 pip_dependencies:
   - mem0ai>=2.0.10,<3
+  - ollama>=0.6,<1
```

Then let Hermes admit it and restart the gateway:

```sh
hermes --profile <profile> plugins enable mem0       # re-admits the declaration and builds a new environment generation
hermes pm status                                      # outcome: ok
systemctl --user restart hermes-gateway.service       # loads the new environment
```

Verify without touching live memory: initialise the backend from `mem0.json` with the new environment's Python and run
one read-only `search`. The new environment must be a superset of the old one (compare the `*.dist-info` lists). Plugin
auto-update must be off, or a catalog update will overwrite the local edit.
