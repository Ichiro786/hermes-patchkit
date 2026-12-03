"""Runs inside Hermes's own Python. Appends one assistant message to an existing session through the
persistence API, the same route Hermes uses to mirror cron and send_message deliveries into a chat.

stdin: {"session_id": "...", "text": "..."}   stdout: "ok" on success. Exit 0 on success, 1 otherwise.
Env: HERMES_HOME (the profile), HERMES_AGENT_ROOT (the Hermes source tree).
"""
from __future__ import annotations

import json
import os
import sys
import warnings

MAX_CHARS = 20000


def main() -> int:
    warnings.simplefilter("ignore")
    try:
        request = json.load(sys.stdin)
        session_id = str(request["session_id"]).strip()
        text = str(request["text"]).strip()[:MAX_CHARS]
        if not session_id or not text:
            print("empty")
            return 1
        sys.path.insert(0, os.environ["HERMES_AGENT_ROOT"])
        from persistence.conversation.messages import NewMessage
        from persistence_assembly import open_persistence, profile_scope

        with open_persistence(profile_scope()) as store:
            store.messages.append(session_id, NewMessage(role="assistant", content=text))
    except Exception as exc:
        print(f"error:{type(exc).__name__}")
        return 1
    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
