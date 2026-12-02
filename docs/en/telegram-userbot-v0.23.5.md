# Telegram userbot on Hermes v0.23.5

This port targets `NousResearch/hermes-agent` tag `v0.23.5`, commit `a428f5344f777ccafe389c79d5b09384abef1437`. It is messaging only. Use `manifests/upstream-v0.23.5.yaml` with the explicit patch ID `telegram-userbot-platform-plugin`. Do not reuse a profile from another release: the old `with-telegram-userbot` profile also selects a forward monitor. Patch 079 requires no other patches.

## Rebuild and test in scratch

Set `SCRATCH` to a new, private directory outside the live install and `PATCHKIT` to the reviewed PatchKit checkout. These commands are for scratch only:

```sh
git clone --depth 1 --branch v0.23.5 https://github.com/NousResearch/hermes-agent.git "$SCRATCH/hermes-agent"
test "$(git -C "$SCRATCH/hermes-agent" rev-parse HEAD)" = a428f5344f777ccafe389c79d5b09384abef1437
python3 "$PATCHKIT/scripts/update.py" --repo "$SCRATCH/hermes-agent" \
  --manifest "$PATCHKIT/manifests/upstream-v0.23.5.yaml" \
  --patch telegram-userbot-platform-plugin --upstream v0.23.5 --no-fetch \
  --report-dir "$SCRATCH/reports"
PATCH="$PATCHKIT/patches/v0.23.5/079-telegram-userbot-platform-plugin.patch"
git -C "$SCRATCH/hermes-agent" apply --check "$PATCH"
git -C "$SCRATCH/hermes-agent" apply "$PATCH"
git -C "$SCRATCH/hermes-agent" apply --reverse --check "$PATCH"
```

Use Hermes PM to build a scratch Python test environment, separately from the installed runtime. Invoke the test runner with an explicit scratch `HERMES_PYTHON`, `HERMES_HOME`, and `HERMES_RUNTIME_DIR`, a private `HOME`, and no inherited credentials:

```sh
cd "$SCRATCH/hermes-agent"
PYTHON=$(command -v python3)
mkdir -m 700 "$SCRATCH/test-home" "$SCRATCH/test-runtime"
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$SCRATCH/test-home" TMPDIR="$SCRATCH" \
  HERMES_HOME="$SCRATCH/test-home/.hermes" HERMES_RUNTIME_DIR="$SCRATCH/test-runtime" \
  "$PYTHON" -m pm.build_env --source "$PWD" --out "$SCRATCH/test-venv" \
  --group dev --group test --extra messaging --cache "$SCRATCH/uv-cache"
env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$SCRATCH/test-home" TMPDIR="$SCRATCH" \
  HERMES_HOME="$SCRATCH/test-home/.hermes" HERMES_RUNTIME_DIR="$SCRATCH/test-runtime" \
  HERMES_PYTHON="$SCRATCH/test-venv/bin/python" \
  bash scripts/run_tests.sh \
  tests/plugins/test_telegram_userbot_platform_plugin.py \
  tests/providers/test_plugin_discovery.py \
  tests/gateway/test_platform_registry.py \
  tests/gateway/test_status_command.py \
  tests/gateway/test_telegram_userbot_admission.py \
  tests/gateway/test_telegram_userbot_approval.py \
  tests/gateway/test_telegram_userbot_failed_delivery.py \
  tests/gateway/test_telegram_userbot_settlement.py \
  tests/gateway/test_telegram_userbot_startup_replay.py \
  tests/gateway/test_telegram_userbot_suppression.py \
  tests/gateway/test_duplicate_user_message.py \
  tests/gateway/test_preagent_setup_timeout.py
```

## Deployment gates (not part of the scratch build)

1. Review the PR and obtain explicit approval to apply. Do not change the Hermes version or release channel. On the team VM, do not ship the userbot plugin directory in the shared bundled plugin tree: v0.23.5 discovers bundled platforms even without `plugins.enabled`. Stage the reviewed core changes separately and put the three reviewed plugin files only under `~/.hermes/profiles/atlas/plugins/platforms/telegram_userbot/`. Never copy `.env` or a session from a build tree. Verify that the adapter is absent from effective platform discovery for the default and other served profiles. The built-in Telegram Bot API adapter is separate.
2. Verify that only Atlas will connect in multiplex mode. Require an explicit list containing exactly the intended numeric user ID, no allowed chats, and `allow_all_users: false`. Keep the generic gateway-wide grants unset for Atlas where possible. Verify both the adapter intake and the gateway's authorization with nonmatching and allow-all fallbacks before enabling the platform. Do not enable downloading media, marking messages read, or human pacing.
3. Use only the account holder's authorized spare number. The operator enters application credentials directly into the Atlas profile's mode-0600 `.env`, never into chat or a command line. Use a profile-local file session and a private work directory. Verify that no effective `TELEGRAM_USERBOT_SESSION_STRING` override exists, without printing values. Do not expose credential values or session data in logs or reports.
4. Provision Telethon through the managed plugin dependency workflow. Verify it in the sealed runtime selected after a restart, not just the current shell. Get separate authorization before stopping or starting the live gateway. Never use `--replace` against a running gateway. Agree on an exact foreground bootstrap sequence before running it; the operator must be present to enter login verification interactively.
5. Verify the file session exists with mode 0600 and the allowlist is nonempty before starting the background gateway. Verify a message in each direction, including a proactive send by Atlas through the running gateway's profile-scoped adapter, using agreed non-sensitive test text. The adapter does not register a standalone sender that could open the same SQLite session from another process. Voice calls are a separate design and approval gate.
