# Agent Hub

One place for OpenCode, Antigravity, Claude Code and Codex chats, and one place
for custom AI providers.

- **Unified chats** — list, read, search, rename and delete chats from every agent
  (OpenCode sessions, Antigravity conversations, Claude Code transcripts).
- **Shared threads** — a cross-agent conversation OpenCode, Antigravity and Claude
  Code can all append to.
- **Handoff** — import an Antigravity or shared chat into OpenCode as a new session.
- **Provider / model mirror** — a custom endpoint (and its models) added in one
  agent is written to the others: OpenCode always, Codex for OpenAI-compatible,
  Claude Code for Anthropic-compatible. Codex defaults to `glm-5.3-flashx-legal`.
- **Livesync** — new turns in OpenCode appear in Antigravity, Claude Code and
  Codex, and the other way around.

The hub listens on `127.0.0.1:8795` because a mini app cannot reach the IDE
server's port (AntiGem blocks the app's own local ports). The IDE server also
exposes the same API under `/api/agents-hub/` for the app itself.

Install the mini app: copy `mini-apps/agent-hub/` into `~/mini-apps/agent-hub/`.

## Livesync (OpenCode ↔ Antigravity ↔ Claude Code ↔ Codex)

`scripts/livesync.py` keeps the same chats in step across agents. Jarvis has
no store of its own — it rides the agent chats (AGY by default), so it sees
the same linked history.

- **OpenCode → Antigravity**: new user/assistant text is appended to
  `brain/<id>/.system_generated/logs/transcript.jsonl`. Brains are attached to
  the existing Antigravity project so the Agent Manager lists them.
- **Antigravity → OpenCode**: new `USER_INPUT` / `PLANNER_RESPONSE` lines are
  appended to the paired session. Assistant rows are written in OpenCode's
  **full** shape (`agent`, `model`, `content`, `snapshot`, `finish`, `tokens`).
  Partial assistant rows crash OpenCode's decoder
  (`SchemaError: Missing key "agent"`) and make the whole session unopenable.
- **OpenCode ↔ Claude Code**: each OpenCode session is mirrored to
  `~/.claude/projects/<cwd>/<uuid>.jsonl` and watched both ways.
- **OpenCode ↔ Codex**: each OpenCode session is mirrored to a Codex rollout
  (`~/.codex/sessions/**/rollout-*.jsonl`) and watched both ways.

Loop guard: AGY/Claude lines tagged `"hub": "opencode-livesync"` never echo
back; OpenCode messages with id `msg_hub_*` never re-mirror.

New OpenCode sessions get an AGY brain, a Claude transcript and a Codex
rollout on the next poll. Unpaired original Antigravity chats are **not** imported automatically —
use the hub mini app / MCP, or `--import-aggy`. Codex is not required; if it
is installed later, the hub already mirrors providers to it.

```bash
python3 scripts/livesync.py                # three-way sync of paired chats
python3 scripts/livesync.py --import-aggy  # also import unpaired AGY chats
python3 scripts/livesync.py --repair       # delete leftover stub / broken rows
```

Pairing is one-to-one by title (`livesync.json`). The hub spawns livesync on
`serve`; you can also run it standalone.

