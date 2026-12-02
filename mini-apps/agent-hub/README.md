# Agent Hub

One place for OpenCode, Antigravity, Claude Code and Codex chats, and one place
for custom AI providers.

- **Unified chats** — list, read, search, rename and delete chats from every agent
  (OpenCode sessions, Antigravity conversations, Claude Code transcripts).
- **Shared threads** — a cross-agent conversation both OpenCode and Antigravity can
  append to. Continue the same discussion from either side.
- **Handoff** — import an Antigravity or shared chat into OpenCode as a new session.
- **Provider mirror** — a custom endpoint added here (or in one agent) is written
  to the others: OpenCode always, Codex for OpenAI-compatible, Claude Code for
  Anthropic-compatible.

The hub listens on `127.0.0.1:8795` because a mini app cannot reach the IDE
server's port (AntiGem blocks the app's own local ports). The IDE server also
exposes the same API under `/api/agents-hub/` for the app itself.

Install the mini app: copy `mini-apps/agent-hub/` into `~/mini-apps/agent-hub/`.

## Livesync (two-way)

`scripts/livesync.py` keeps paired OpenCode sessions and Antigravity brain
transcripts in step.

- **OpenCode → Antigravity**: new user/assistant text is appended to
  `brain/<id>/.system_generated/logs/transcript.jsonl`.
- **Antigravity → OpenCode**: new `USER_INPUT` / `PLANNER_RESPONSE` lines are
  appended to the paired session. Assistant rows are written in OpenCode's
  **full** shape (`agent`, `model`, `content`, `snapshot`, `finish`, `tokens`).
  Partial assistant rows crash OpenCode's decoder
  (`SchemaError: Missing key "agent"`) and make the whole session unopenable.

Loop guard: AGY lines tagged `"hub": "opencode-livesync"` never go back into
OpenCode; OpenCode messages with id `msg_hub_*` never go back into AGY.

New OpenCode sessions get an AGY brain on the next poll. Unpaired original
Antigravity chats are **not** imported automatically — use the hub mini app /
MCP, or `--import-aggy`.

```bash
python3 scripts/livesync.py                # two-way sync of paired chats
python3 scripts/livesync.py --import-aggy  # also import unpaired AGY chats
python3 scripts/livesync.py --repair       # delete leftover stub / broken rows
```

Pairing is one-to-one by title (`livesync.json`). Start it alongside the hub:

```bash
python3 scripts/livesync.py &
```

