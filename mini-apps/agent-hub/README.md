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
