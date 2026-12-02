#!/usr/bin/env python3
"""Two-way live sync of new chat turns between OpenCode and Antigravity.

OpenCode -> AGY
    New user/assistant text is appended to the paired Antigravity brain
    transcript (`brain/<id>/.system_generated/logs/transcript.jsonl`).
    Written lines are tagged `"hub": "opencode-livesync"`.

AGY -> OpenCode
    New USER_INPUT / PLANNER_RESPONSE lines are appended to the paired
    OpenCode session. Assistant rows are written in OpenCode's **full**
    shape (`agent`, `model`, `content`, `snapshot`, `finish`, `tokens`).
    Partial assistant rows crash OpenCode's decoder
    (`Session.MessageDecodeError / SchemaError: Missing key "agent"`)
    and make the whole session unopenable.

Loop guard
    * AGY lines with `"hub"` set are never written back into OpenCode.
    * OpenCode messages with id `msg_hub_*` are never written into AGY.

Unpaired original AGY chats are **not** imported automatically. Use the hub
mini app / MCP (`chats_import_to_opencode`) or `--import-aggy` for that, so a
bad import cannot take the sync loop down.

  python3 livesync.py                # two-way sync of already-paired chats
  python3 livesync.py --import-aggy  # also import unpaired original AGY chats
  python3 livesync.py --repair       # delete incomplete msg_sync_*/msg_hub_* rows, then exit
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid

HOME = os.path.expanduser("~")
OC_DB = os.path.join(HOME, ".local/share/opencode/opencode.db")
BRAIN = os.path.join(HOME, ".gemini/antigravity-cli/brain")
SUM = os.path.join(HOME, ".gemini/antigravity-cli/conversation_summaries.db")
STATE = os.path.join(HOME, ".local/share/agent-hub/livesync.json")
LOCK = os.path.join(HOME, ".local/share/agent-hub/livesync.lock")
CLAUDE_PROJECTS = os.path.join(HOME, ".claude", "projects")
CODEX_HOME = os.path.join(HOME, ".codex")
CODEX_DB = os.path.join(CODEX_HOME, "state_5.sqlite")
OC_BIN = "/data/user/0/ai.antigem/files/usr/bin/opencode"
POLL = 2.0
HUB_TAG = "opencode-livesync"
SNAP_EMPTY = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
DEFAULT_PROJECT = "436c3ffa1c50b3cba369fe68ec227058458384d2"
AGY_PROJECT = "e1bdddc2-ecaa-495d-8985-94ee07c84551"
AGY_WS = "file:///data/user/0/com.agy/files/antigravity/proud-mendeleev"
MODEL = {"id": "glm-5.3-flashx-legal", "providerID": "zai-coding-plan", "variant": "default"}
CC_VERSION = "2.1.334"

ANTIGEM = re.compile(r"<antigem-expansion[^>]*>[\s\S]*?</antigem-expansion>")
USER_REQ = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.S)


def clean(s: str) -> str:
    return ANTIGEM.sub("", s or "").strip()


def now_ms() -> int:
    return int(time.time() * 1000)


def now_iso(ms: int | None = None) -> str:
    ms = now_ms() if ms is None else ms
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def sha1(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()


def load_state() -> dict:
    try:
        st = json.load(open(STATE))
    except Exception:
        st = {}
    st.setdefault("pairs", {})        # oc_id -> agy_id
    st.setdefault("rev", {})          # agy_id -> oc_id
    st.setdefault("oc_seq", {})       # oc_id -> last mirrored seq into AGY
    st.setdefault("agy_n", {})        # agy_id -> last mirrored line count into OC
    st.setdefault("imported", {})     # agy_id -> oc_id we imported
    st.setdefault("claude", {})       # oc_id -> claude session id
    st.setdefault("claude_n", {})     # claude session id -> line count seen
    st.setdefault("oc_seq_cc", {})    # oc_id -> last seq mirrored into Claude
    st.setdefault("codex", {})        # oc_id -> codex thread id
    st.setdefault("codex_n", {})      # codex thread id -> rollout line count
    st.setdefault("oc_seq_cx", {})    # oc_id -> last seq mirrored into Codex
    # rebuild reverse map; drop duplicate / broken pairs
    seen_agy, seen_oc = set(), set()
    for oc_id, agy_id in list(st["pairs"].items()):
        if agy_id in seen_agy or oc_id in seen_oc:
            st["pairs"].pop(oc_id, None)
            continue
        seen_agy.add(agy_id)
        seen_oc.add(oc_id)
        st["rev"][agy_id] = oc_id
    return st


def save_state(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATE)


# ---------------------------------------------------------------------------
# repair
# ---------------------------------------------------------------------------

def repair_opencode_stubs() -> int:
    """Delete assistant rows that OpenCode cannot decode, and hub stubs."""
    n = 0
    db = sqlite3.connect(OC_DB, timeout=5)
    db.execute("PRAGMA busy_timeout=5000")
    cur = db.execute(
        "DELETE FROM session_part WHERE message_id IN "
        "(SELECT id FROM session_message WHERE id LIKE 'msg_sync_%' OR id LIKE 'msg_hub_%')"
    )
    n += cur.rowcount
    cur = db.execute(
        "DELETE FROM session_message WHERE id LIKE 'msg_sync_%' OR id LIKE 'msg_hub_%'"
    )
    n += cur.rowcount
    bad = []
    for mid, data in db.execute("SELECT id, data FROM session_message WHERE type='assistant'"):
        try:
            j = json.loads(data or "")
        except Exception:
            j = {}
        if "agent" not in j:
            bad.append(mid)
    if bad:
        q = ",".join("?" for _ in bad)
        cur = db.execute(f"DELETE FROM session_part WHERE message_id IN ({q})", bad)
        n += cur.rowcount
        cur = db.execute(f"DELETE FROM session_message WHERE id IN ({q})", bad)
        n += cur.rowcount
    db.commit()
    db.close()
    return n


# ---------------------------------------------------------------------------
# OpenCode
# ---------------------------------------------------------------------------

def oc_sessions() -> list[tuple]:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA busy_timeout=2000")
    rows = db.execute(
        "SELECT id, COALESCE(title,''), time_updated, COALESCE(model,'') "
        "FROM session_v2 WHERE time_archived IS NULL ORDER BY time_updated DESC"
    ).fetchall()
    db.close()
    return rows


def oc_max_seq(session_id: str) -> int:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    seq = db.execute(
        "SELECT COALESCE(MAX(seq),0) FROM session_message WHERE session_id=?", (session_id,)
    ).fetchone()[0]
    db.close()
    return seq


def oc_session_model(session_id: str) -> dict:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    row = db.execute("SELECT model FROM session_v2 WHERE id=?", (session_id,)).fetchone()
    db.close()
    if row and row[0]:
        try:
            m = json.loads(row[0])
            if isinstance(m, dict) and m.get("id"):
                m.setdefault("variant", "default")
                m.setdefault("providerID", "zai-coding-plan")
                return m
        except Exception:
            pass
    return dict(MODEL)


def oc_busy(session_id: str) -> bool:
    """True if the session looks like it is still generating."""
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    row = db.execute(
        "SELECT time_updated, time_busy, time_idle FROM session_v2 WHERE id=?", (session_id,)
    ).fetchone()
    db.close()
    if not row:
        return False
    updated, busy, idle = row
    now = now_ms()
    # busy recently, or updated in the last 4s with no idle stamp after it
    if busy and now - busy < 30_000 and (not idle or idle < busy):
        return True
    if updated and now - updated < 4_000:
        return True
    return False


def oc_after(session_id: str, after_seq: int) -> list[dict]:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA busy_timeout=2000")
    rows = db.execute(
        "SELECT id, type, seq, time_created, data FROM session_message "
        "WHERE session_id=? AND seq>? AND type IN ('user','assistant') ORDER BY seq",
        (session_id, after_seq),
    ).fetchall()
    out = []
    for mid, mtype, seq, tc, data in rows:
        if mid.startswith("msg_hub_") or mid.startswith("msg_sync_"):
            continue  # we wrote this from AGY; do not echo back
        text = ""
        if mtype == "user":
            try:
                text = clean((json.loads(data or "{}").get("text")) or "")
            except Exception:
                text = ""
        else:
            texts = []
            for (pdata,) in db.execute(
                "SELECT data FROM session_part WHERE message_id=? AND type='text' ORDER BY ordinal",
                (mid,),
            ):
                try:
                    texts.append(json.loads(pdata).get("text") or "")
                except Exception:
                    pass
            text = "\n".join(t for t in texts if t)
        if text:
            out.append({"id": mid, "role": mtype, "text": text, "seq": seq, "created": tc})
    db.close()
    return out


def oc_append(session_id: str, role: str, text: str, created_ms: int, model: dict | None = None) -> str | None:
    """Append a complete, decodable message. Returns message id or None."""
    created_ms = created_ms or now_ms()
    mid = "msg_hub_" + sha1(f"{session_id}|{role}|{text[:120]}|{created_ms}")[:20]
    db = sqlite3.connect(OC_DB, timeout=5, isolation_level=None)
    try:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("BEGIN IMMEDIATE")
        exists = db.execute("SELECT 1 FROM session_message WHERE id=?", (mid,)).fetchone()
        if exists:
            db.execute("ROLLBACK")
            return mid
        seq = db.execute(
            "SELECT COALESCE(MAX(seq),0)+1 FROM session_message WHERE session_id=?",
            (session_id,),
        ).fetchone()[0]
        if role == "user":
            data = json.dumps({"time": {"created": created_ms}, "text": text})
            db.execute(
                "INSERT INTO session_message (id,session_id,type,seq,time_created,time_updated,data) "
                "VALUES (?,?,?,?,?,?,?)",
                (mid, session_id, "user", seq, created_ms, created_ms, data),
            )
        else:
            mdl = model or oc_session_model(session_id)
            snap = SNAP_EMPTY
            row = db.execute(
                "SELECT data FROM session_message WHERE session_id=? AND type='assistant' "
                "ORDER BY seq DESC LIMIT 1",
                (session_id,),
            ).fetchone()
            if row:
                try:
                    s = json.loads(row[0]).get("snapshot") or {}
                    if s.get("start"):
                        snap = s["start"]
                except Exception:
                    pass
            data = json.dumps(
                {
                    "time": {
                        "created": created_ms,
                        "firstToken": created_ms,
                        "streamed": created_ms,
                        "completed": created_ms,
                    },
                    "agent": "build",
                    "model": mdl,
                    "content": [],
                    "snapshot": {"start": snap, "end": snap, "files": []},
                    "finish": "stop",
                    "rawFinish": "stop",
                    "cost": 0,
                    "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                }
            )
            db.execute(
                "INSERT INTO session_message (id,session_id,type,seq,time_created,time_updated,data) "
                "VALUES (?,?,?,?,?,?,?)",
                (mid, session_id, "assistant", seq, created_ms, created_ms, data),
            )
            db.execute(
                "INSERT INTO session_part (message_id,session_id,ordinal,type,call_id,time_created,time_updated,data) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (
                    mid,
                    session_id,
                    0,
                    "text",
                    None,
                    created_ms,
                    created_ms,
                    json.dumps({"type": "text", "text": text}, ensure_ascii=False),
                ),
            )
        db.execute(
            "UPDATE session_v2 SET time_updated=? WHERE id=?",
            (created_ms, session_id),
        )
        db.execute("COMMIT")
        return mid
    except Exception:
        try:
            db.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        db.close()


def oc_find_by_title(title: str) -> str | None:
    if not title:
        return None
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    row = db.execute(
        "SELECT id FROM session_v2 WHERE title=? AND time_archived IS NULL LIMIT 1", (title,)
    ).fetchone()
    db.close()
    return row[0] if row else None


def oc_session_exists(session_id: str) -> bool:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    row = db.execute("SELECT 1 FROM session_v2 WHERE id=?", (session_id,)).fetchone()
    db.close()
    return bool(row)


# ---------------------------------------------------------------------------
# Antigravity brain
# ---------------------------------------------------------------------------

def agy_path(conv_id: str) -> str:
    return os.path.join(BRAIN, conv_id, ".system_generated/logs/transcript.jsonl")


def agy_title(conv_id: str) -> str:
    t = os.path.join(BRAIN, conv_id, "custom_title.txt")
    if os.path.exists(t):
        try:
            return open(t).read().strip()
        except Exception:
            pass
    return ""


def agy_brains() -> list[str]:
    out = []
    try:
        names = os.listdir(BRAIN)
    except FileNotFoundError:
        return out
    for name in names:
        if name.startswith(".") or name == "tempmediaStorage":
            continue
        if os.path.isfile(agy_path(name)):
            out.append(name)
    return out


def agy_lines(conv_id: str) -> list[dict]:
    out = []
    try:
        with open(agy_path(conv_id)) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    return out


def agy_is_mirror(conv_id: str) -> bool:
    """True if this brain was created/appended by livesync (not a native AGY chat)."""
    lines = agy_lines(conv_id)
    if not lines:
        # empty stub created by us for a new OC session
        return os.path.exists(os.path.join(BRAIN, conv_id, "scratch"))
    hub = sum(1 for x in lines if x.get("hub") == HUB_TAG)
    return hub > 0 and hub >= len(lines) // 2


def agy_append(conv_id: str, role: str, text: str, created_ms: int) -> bool:
    path = agy_path(conv_id)
    if not os.path.exists(path):
        return False
    lines = agy_lines(conv_id)
    idx = lines[-1].get("step_index", -1) if lines else -1
    idx += 1
    ts = now_iso(created_ms)
    if role == "user":
        rec = {
            "step_index": idx,
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": ts,
            "content": (
                f"<USER_REQUEST>\n {text}\n</USER_REQUEST>\n"
                f"<ADDITIONAL_METADATA>\nThe current local time is: {ts}.\n</ADDITIONAL_METADATA>"
            ),
            "hub": HUB_TAG,
        }
    else:
        rec = {
            "step_index": idx,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": ts,
            "content": text,
            "hub": HUB_TAG,
        }
    blob = json.dumps(rec, ensure_ascii=False) + "\n"
    with open(path, "a") as f:
        f.write(blob)
    full = os.path.join(BRAIN, conv_id, ".system_generated/logs/transcript_full.jsonl")
    if os.path.exists(full):
        with open(full, "a") as f:
            f.write(blob)
    try:
        db = sqlite3.connect(SUM, timeout=3)
        db.execute(
            "UPDATE conversation_summaries SET last_modified_time=?, step_count=? WHERE conversation_id=?",
            (
                time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(created_ms / 1000)),
                idx + 1,
                conv_id,
            ),
        )
        db.commit()
        db.close()
    except Exception:
        pass
    return True


def ensure_brain(oc_id: str, title: str, msgs: list[dict]) -> str:
    """Find a brain with this title, or create one seeded with msgs."""
    for conv_id in agy_brains():
        if agy_title(conv_id) == title:
            return conv_id
    conv_id = str(uuid.uuid4())
    folder = os.path.join(BRAIN, conv_id)
    logs = os.path.join(folder, ".system_generated", "logs")
    os.makedirs(os.path.join(logs, "chunks", "transcript"), exist_ok=True)
    os.makedirs(os.path.join(logs, "chunks", "transcript_full"), exist_ok=True)
    os.makedirs(os.path.join(folder, "scratch"), exist_ok=True)
    lines = []
    t0 = now_ms()
    for i, m in enumerate(msgs):
        ts = now_iso(m.get("created") or t0)
        text = (m.get("text") or "").replace("\n", " ")
        if m.get("role") == "user":
            lines.append(
                json.dumps(
                    {
                        "step_index": i,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": ts,
                        "content": f"<USER_REQUEST>\n {text}\n</USER_REQUEST>",
                        "hub": HUB_TAG,
                    },
                    ensure_ascii=False,
                )
            )
        else:
            lines.append(
                json.dumps(
                    {
                        "step_index": i,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": ts,
                        "content": text,
                        "hub": HUB_TAG,
                    },
                    ensure_ascii=False,
                )
            )
    blob = "\n".join(lines) + "\n"
    for dest in (
        os.path.join(logs, "transcript.jsonl"),
        os.path.join(logs, "transcript_full.jsonl"),
        os.path.join(logs, "chunks", "transcript", "00000000.jsonl"),
        os.path.join(logs, "chunks", "transcript_full", "00000000.jsonl"),
    ):
        with open(dest, "w") as f:
            f.write(blob)
    with open(os.path.join(folder, "custom_title.txt"), "w") as f:
        f.write(title)
    try:
        db = sqlite3.connect(SUM, timeout=3)
        db.execute(
            "INSERT OR IGNORE INTO conversation_summaries "
            "(conversation_id, title, preview, step_count, last_modified_time, workspace_uris, "
            " status, source, project_id, agent_name, parent_conversation_id, nesting_depth, "
            " battle_id, winning_conversation_id, not_fully_idle, killed, "
            " last_user_input_time, last_user_input_step_index, app_data_dir, raw_summary, group_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                conv_id,
                title,
                (msgs[0].get("text") or title)[:80] if msgs else title,
                len(msgs),
                now_iso(),
                "[]",
                "CASCADE_RUN_STATUS_IDLE",
                "",
                "",
                "antigravity-cli",
                "",
                0,
                "",
                "",
                0,
                0,
                now_iso(),
                max(0, len(msgs) - 1),
                "antigravity-cli",
                None,
                "",
            ),
        )
        db.commit()
        db.close()
    except Exception:
        pass
    return conv_id


# ---------------------------------------------------------------------------
# Import an original AGY chat into OpenCode (once)
# ---------------------------------------------------------------------------

def import_agy_to_opencode(conv_id: str, title: str, msgs: list[dict]) -> str | None:
    """Create an OpenCode session from an AGY transcript. Returns oc_id."""
    oc_id = "ses_" + sha1(f"agy{conv_id}")[:24]
    if oc_session_exists(oc_id):
        return oc_id
    try:
        db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
        row = db.execute(
            "SELECT project_id, directory FROM session_v2 ORDER BY time_created DESC LIMIT 1"
        ).fetchone()
        db.close()
        project_id = row[0] if row else DEFAULT_PROJECT
        directory = row[1] if row and row[1] else os.path.join(HOME, "projects", "dazzling-faraday")
    except Exception:
        project_id = DEFAULT_PROJECT
        directory = os.path.join(HOME, "projects", "dazzling-faraday")

    created = now_ms()
    if msgs:
        created = parse_iso_ms(msgs[0].get("created"))
    payload = {
        "info": {
            "id": oc_id,
            "projectID": project_id,
            "model": MODEL,
            "cost": 0,
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            "outcome": "succeeded",
            "time": {"created": created, "updated": now_ms()},
            "title": title or f"Antigravity {conv_id[:8]}",
            "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
            "location": {"directory": directory},
        },
        "messages": [],
    }
    t = created
    for i, m in enumerate(msgs):
        t += 1000
        mid = f"msg_agy_{i}_" + sha1(f"{conv_id}{i}")[:16]
        if m["role"] == "user":
            payload["messages"].append(
                {
                    "id": mid,
                    "time": {"created": t},
                    "text": m["text"],
                    "files": [],
                    "type": "user",
                }
            )
        else:
            payload["messages"].append(
                {
                    "id": mid,
                    "time": {"created": t, "firstToken": t, "streamed": t, "completed": t},
                    "type": "assistant",
                    "agent": "build",
                    "model": MODEL,
                    "content": [{"type": "text", "text": m["text"]}],
                    "snapshot": {"start": SNAP_EMPTY, "end": SNAP_EMPTY, "files": []},
                    "finish": "stop",
                    "rawFinish": "stop",
                    "cost": 0,
                    "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
                }
            )
    payload["messages"].append(
        {
            "id": f"msg_agy_idle_{conv_id[:8]}",
            "time": {"created": t + 1000},
            "type": "idle",
            "outcome": "succeeded",
        }
    )
    tmp = os.path.join(HOME, ".local/share/agent-hub", f"import-{conv_id}.json")
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "w") as f:
        json.dump(payload, f)
    try:
        r = subprocess.run(
            [OC_BIN, "api", "post", "/api/experimental/session/import", "--data", f"@{tmp}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        body = (r.stdout or "") + (r.stderr or "")
        ok = r.returncode == 0 and "Unauthorized" not in body and "error" not in body.lower()
        if not ok:
            r2 = subprocess.run(
                [OC_BIN, "session", "import", tmp],
                capture_output=True,
                text=True,
                timeout=30,
            )
            body2 = (r2.stdout or "") + (r2.stderr or "")
            if r2.returncode == 0:
                ok = True
                body = body2
        print(f"import {conv_id[:8]} -> {oc_id}: {'ok' if ok else body[:200]}", flush=True)
        return oc_id if ok or oc_session_exists(oc_id) else None
    except Exception as e:
        print("import error", e, flush=True)
        return None


def agy_to_plain(lines: list[dict]) -> list[dict]:
    out = []
    for rec in lines:
        typ = rec.get("type")
        text = rec.get("content") or ""
        if typ == "USER_INPUT":
            m = USER_REQ.search(text)
            text = m.group(1) if m else text
            out.append({"role": "user", "text": clean(text), "created": rec.get("created_at")})
        elif typ == "PLANNER_RESPONSE":
            out.append({"role": "assistant", "text": (text or "").strip(), "created": rec.get("created_at")})
    return [m for m in out if m["text"]]


def parse_iso_ms(s) -> int:
    if not s:
        return now_ms()
    if isinstance(s, (int, float)):
        return int(s)
    try:
        from datetime import datetime, timezone

        s2 = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s2)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return now_ms()


# ---------------------------------------------------------------------------
# pairing
# ---------------------------------------------------------------------------

def pair_new_items(st: dict) -> None:
    """Pair OC sessions and AGY brains one-to-one; create a brain for new OC sessions."""
    sessions = oc_sessions()
    alive_oc = {s[0] for s in sessions}
    alive_agy = set(agy_brains())

    # drop pairs whose side disappeared
    for oc_id in list(st["pairs"].keys()):
        agy_id = st["pairs"][oc_id]
        if oc_id not in alive_oc or agy_id not in alive_agy:
            st["pairs"].pop(oc_id, None)
            st["rev"].pop(agy_id, None)

    used_agy = set(st["pairs"].values())
    used_oc = set(st["pairs"].keys())

    # pair remaining OC sessions by exact title to an unused brain
    for sid, title, updated, model in sessions:
        if sid in used_oc or not title:
            continue
        for conv_id in alive_agy:
            if conv_id in used_agy:
                continue
            if agy_title(conv_id) == title:
                st["pairs"][sid] = conv_id
                st["rev"][conv_id] = sid
                used_agy.add(conv_id)
                used_oc.add(sid)
                st["oc_seq"].setdefault(sid, oc_max_seq(sid))
                st["agy_n"].setdefault(conv_id, len(agy_lines(conv_id)))
                print(f"paired by title {sid[:16]} <-> {conv_id[:8]} ({title[:40]})", flush=True)
                break

    # new OC session -> create an AGY brain (never steal a paired brain)
    for sid, title, updated, model in sessions:
        if sid in used_oc:
            continue
        title = title or sid
        msgs = oc_after(sid, max(0, oc_max_seq(sid) - 40))
        conv_id = str(uuid.uuid4())
        folder = os.path.join(BRAIN, conv_id)
        logs = os.path.join(folder, ".system_generated", "logs")
        os.makedirs(os.path.join(logs, "chunks", "transcript"), exist_ok=True)
        os.makedirs(os.path.join(logs, "chunks", "transcript_full"), exist_ok=True)
        os.makedirs(os.path.join(folder, "scratch"), exist_ok=True)
        lines = []
        t0 = now_ms()
        for i, m in enumerate(msgs):
            ts = now_iso(m.get("created") or t0)
            text = (m.get("text") or "").replace("\n", " ")
            if m.get("role") == "user":
                lines.append(json.dumps({
                    "step_index": i, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                    "status": "DONE", "created_at": ts,
                    "content": f"<USER_REQUEST>\n {text}\n</USER_REQUEST>",
                    "hub": HUB_TAG,
                }, ensure_ascii=False))
            else:
                lines.append(json.dumps({
                    "step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE",
                    "status": "DONE", "created_at": ts, "content": text, "hub": HUB_TAG,
                }, ensure_ascii=False))
        blob = "\n".join(lines) + "\n"
        for dest in (
            os.path.join(logs, "transcript.jsonl"),
            os.path.join(logs, "transcript_full.jsonl"),
            os.path.join(logs, "chunks", "transcript", "00000000.jsonl"),
            os.path.join(logs, "chunks", "transcript_full", "00000000.jsonl"),
        ):
            with open(dest, "w") as f:
                f.write(blob)
        with open(os.path.join(folder, "custom_title.txt"), "w") as f:
            f.write(title)
        try:
            db = sqlite3.connect(SUM, timeout=3)
            db.execute(
                "INSERT OR IGNORE INTO conversation_summaries "
                "(conversation_id, title, preview, step_count, last_modified_time, workspace_uris, "
                " status, source, project_id, agent_name, parent_conversation_id, nesting_depth, "
                " battle_id, winning_conversation_id, not_fully_idle, killed, "
                " last_user_input_time, last_user_input_step_index, app_data_dir, raw_summary, group_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    conv_id, title, (msgs[0].get("text") or title)[:80] if msgs else title,
                    len(msgs), now_iso(), "[]", "CASCADE_RUN_STATUS_IDLE", "", "",
                    "antigravity-cli", "", 0, "", "", 0, 0, now_iso(),
                    max(0, len(msgs) - 1), "antigravity-cli", None, "",
                ),
            )
            db.commit()
            db.close()
        except Exception:
            pass
        st["pairs"][sid] = conv_id
        st["rev"][conv_id] = sid
        used_agy.add(conv_id)
        used_oc.add(sid)
        st["oc_seq"][sid] = oc_max_seq(sid)
        st["agy_n"][conv_id] = len(msgs)
        tag_agy_project(conv_id, title, len(msgs))
        print(f"created brain for OC {sid[:16]} -> {conv_id[:8]} ({title[:40]})", flush=True)

    # original AGY chats -> import into OpenCode (opt-in)
    if not IMPORT_AGY:
        return
    for conv_id in alive_agy:
        if conv_id in used_agy or conv_id in st["imported"]:
            continue
        if agy_is_mirror(conv_id):
            continue
        title = agy_title(conv_id)
        oc_id = oc_find_by_title(title) if title else None
        if not oc_id or oc_id in used_oc:
            msgs = agy_to_plain(agy_lines(conv_id))
            if not msgs:
                continue
            oc_id = import_agy_to_opencode(conv_id, title, msgs)
            if not oc_id or oc_id in used_oc:
                continue
        st["pairs"][oc_id] = conv_id
        st["rev"][conv_id] = oc_id
        st["imported"][conv_id] = oc_id
        used_agy.add(conv_id)
        used_oc.add(oc_id)
        st["oc_seq"].setdefault(oc_id, oc_max_seq(oc_id))
        st["agy_n"].setdefault(conv_id, len(agy_lines(conv_id)))
        print(f"imported AGY {conv_id[:8]} -> OC {oc_id[:16]} ({title[:40]})", flush=True)


# ---------------------------------------------------------------------------
# main loop
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Claude Code (~/ .claude/projects/<cwd>/<session>.jsonl)
# ---------------------------------------------------------------------------

def claude_project_dir(cwd: str | None) -> str:
    enc = (cwd or os.path.join(HOME, "projects", "dazzling-faraday")).replace("/", "-")
    path = os.path.join(CLAUDE_PROJECTS, enc)
    os.makedirs(path, exist_ok=True)
    return path


def claude_sid(oc_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "agent-hub/" + oc_id))


def claude_jsonl(oc_id: str, cwd: str | None) -> str:
    return os.path.join(claude_project_dir(cwd), claude_sid(oc_id) + ".jsonl")


def iso_ms(ms: int | None = None) -> str:
    ms = now_ms() if ms is None else ms
    return time.strftime("%Y-%m-%dT%H:%M:%S.%fZ", time.gmtime(ms / 1000))[:-3] + "Z"


def claude_append(path: str, session_id: str, role: str, text: str, created_ms: int, parent: str | None, cwd: str) -> str:
    uid = str(uuid.uuid4())
    msg = (
        {"role": role, "content": text}
        if role == "user"
        else {"role": "assistant", "content": [{"type": "text", "text": text}]}
    )
    rec = {
        "type": role,
        "sessionId": session_id,
        "uuid": uid,
        "parentUuid": parent,
        "timestamp": iso_ms(created_ms),
        "cwd": cwd,
        "version": CC_VERSION,
        "gitBranch": "master",
        "isSidechain": False,
        "userType": "external",
        "message": msg,
        "hub": HUB_TAG,
    }
    with open(path, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return uid


def claude_seed(oc_id: str, title: str, cwd: str | None, msgs: list[dict]) -> str:
    path = claude_jsonl(oc_id, cwd)
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return path
    sid = claude_sid(oc_id)
    cwd = cwd or os.path.join(HOME, "projects", "dazzling-faraday")
    parent = None
    with open(path, "w") as f:
        f.write(
            json.dumps(
                {
                    "type": "summary",
                    "summary": title or oc_id,
                    "leafUuid": None,
                    "sessionId": sid,
                    "hub": HUB_TAG,
                }
            )
            + "\n"
        )
        for m in msgs:
            parent = claude_append(path, sid, m["role"], m["text"], m.get("created") or now_ms(), parent, cwd)
    return path


def claude_lines(path: str) -> list[dict]:
    out = []
    try:
        with open(path) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except Exception:
                    pass
    except FileNotFoundError:
        pass
    return out


def claude_all_jsonl() -> list[str]:
    out = []
    if not os.path.isdir(CLAUDE_PROJECTS):
        return out
    for root, _, files in os.walk(CLAUDE_PROJECTS):
        for name in files:
            if name.endswith(".jsonl"):
                out.append(os.path.join(root, name))
    return out


def sync_claude(st: dict, sessions: list[tuple]) -> None:
    """Two-way OC <-> Claude Code for every OpenCode session."""
    session_by_id = {s[0]: s for s in sessions}

    def cwd_of(sid: str) -> str:
        db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
        row = db.execute("SELECT directory FROM session_v2 WHERE id=?", (sid,)).fetchone()
        db.close()
        return row[0] if row and row[0] else os.path.join(HOME, "projects", "dazzling-faraday")

    # OC -> Claude (and seed)
    for sid, title, updated, model in sessions:
        cwd = cwd_of(sid)
        cpath = claude_jsonl(sid, cwd)
        csid = claude_sid(sid)
        st["claude"][sid] = csid
        if not os.path.exists(cpath) or os.path.getsize(cpath) == 0:
            msgs = oc_after(sid, 0)
            claude_seed(sid, title, cwd, msgs)
            st["claude_n"][csid] = 1 + len(msgs)
            st["oc_seq_cc"][sid] = oc_max_seq(sid)
            continue
        last_cc = st["oc_seq_cc"].get(sid)
        if last_cc is None:
            st["oc_seq_cc"][sid] = oc_max_seq(sid)
        elif not oc_busy(sid):
            parent = None
            for rec in reversed(claude_lines(cpath)):
                if rec.get("uuid"):
                    parent = rec["uuid"]
                    break
            for m in oc_after(sid, last_cc):
                parent = claude_append(cpath, csid, m["role"], m["text"], m["created"], parent, cwd)
                st["oc_seq_cc"][sid] = m["seq"]

    # Claude -> OpenCode
    for path in claude_all_jsonl():
        lines = claude_lines(path)
        csid = next((r.get("sessionId") for r in lines if r.get("sessionId")), None)
        if not csid:
            continue
        oc_id = next((oc for oc, c in st["claude"].items() if c == csid), None)
        if not oc_id or oc_id not in session_by_id:
            continue
        n = len(lines)
        seen = st["claude_n"].get(csid)
        if seen is None:
            st["claude_n"][csid] = n
            continue
        if n <= seen:
            continue
        model = oc_session_model(oc_id)
        for rec in lines[seen:]:
            if rec.get("hub") == HUB_TAG:
                continue
            typ = rec.get("type")
            msg = rec.get("message") or {}
            if typ == "user":
                text = msg.get("content") if isinstance(msg.get("content"), str) else ""
                if text:
                    oc_append(oc_id, "user", clean(text), parse_iso_ms(rec.get("timestamp")), model)
            elif typ == "assistant":
                content = msg.get("content")
                if isinstance(content, list):
                    text = "\n".join(
                        x.get("text") or "" for x in content if isinstance(x, dict) and x.get("type") == "text"
                    )
                else:
                    text = content if isinstance(content, str) else ""
                text = (text or "").strip()
                if text:
                    oc_append(oc_id, "assistant", text, parse_iso_ms(rec.get("timestamp")), model)
        st["claude_n"][csid] = n


def tag_agy_project(conv_id: str, title: str, step_count: int = 1) -> None:
    """Give a brain folder a project_id so the Agent Manager lists it."""
    try:
        db = sqlite3.connect(SUM, timeout=3)
        db.execute(
            "UPDATE conversation_summaries SET project_id=?, workspace_uris=?, app_data_dir='antigravity-cli' "
            "WHERE conversation_id=? AND (project_id='' OR project_id IS NULL)",
            (AGY_PROJECT, f'["{AGY_WS}"]', conv_id),
        )
        db.commit()
        db.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Codex (~/.codex/sessions/**/rollout-*.jsonl + state_5.sqlite threads)
# ---------------------------------------------------------------------------

def codex_sid(oc_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "agent-hub-codex/" + oc_id))


def codex_rollout_path(thread_id: str, created_ms: int) -> str:
    d = time.strftime("%Y/%m/%d", time.gmtime(created_ms / 1000))
    stamp = time.strftime("%Y-%m-%dT%H-%M-%S", time.gmtime(created_ms / 1000))
    path = os.path.join(CODEX_HOME, "sessions", d, f"rollout-{stamp}-{thread_id}.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def codex_insert_thread(thread_id: str, title: str, cwd: str, created_ms: int, rollout: str) -> None:
    db = sqlite3.connect(CODEX_DB, timeout=5, isolation_level=None)
    try:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("BEGIN IMMEDIATE")
        exists = db.execute("SELECT 1 FROM threads WHERE id=?", (thread_id,)).fetchone()
        if exists:
            db.execute("ROLLBACK")
            return
        db.execute(
            "INSERT INTO threads "
            "(id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, "
            " sandbox_policy, approval_mode, tokens_used, has_user_event, archived, cli_version, "
            " first_user_message, memory_mode, model, preview, recency_at, recency_at_ms, "
            " history_mode, is_pinned, originator, thread_source, created_at_ms, updated_at_ms) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                thread_id, rollout, created_ms // 1000, created_ms // 1000, "exec", "openai",
                cwd, title, '{"type":"managed","file_system":{"type":"restricted","entries":[{"path":{"type":"special","value":{"kind":"root"}},"access":"read"}]},"network":"restricted"}',
                "never", 0, 1, 0, "0.172.0", title, "enabled", "gpt-6.2-sol",
                title, created_ms // 1000, created_ms, "paginated", 0, "agent-hub", "user",
                created_ms, created_ms,
            ),
        )
        db.execute("COMMIT")
    except Exception as e:
        try:
            db.execute("ROLLBACK")
        except Exception:
            pass
        print("codex insert thread", e, flush=True)
    finally:
        db.close()


def codex_append(path: str, role: str, text: str, created_ms: int) -> None:
    # ordinal = current line count
    n = 0
    try:
        with open(path) as f:
            n = sum(1 for _ in f)
    except FileNotFoundError:
        n = 0
    if role == "user":
        payload = {
            "type": "message",
            "id": "msg_" + sha1(f"{path}{n}{text[:40]}")[:24],
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }
    else:
        payload = {
            "type": "message",
            "id": "msg_" + sha1(f"{path}{n}{text[:40]}")[:24],
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        }
    rec = {
        "timestamp": iso_ms(created_ms),
        "ordinal": n,
        "type": "response_item",
        "payload": payload,
        "hub": HUB_TAG,
    }
    with open(path, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def codex_seed(oc_id: str, title: str, cwd: str, msgs: list[dict]) -> str:
    thread_id = codex_sid(oc_id)
    created = (msgs[0].get("created") if msgs else None) or now_ms()
    rollout = codex_rollout_path(thread_id, created)
    if os.path.exists(rollout) and os.path.getsize(rollout) > 0:
        return rollout
    meta = {
        "timestamp": iso_ms(created),
        "ordinal": 0,
        "type": "session_meta",
        "payload": {
            "account_scoped": True,
            "session_id": thread_id,
            "id": thread_id,
            "timestamp": iso_ms(created),
            "cwd": cwd,
            "runtime_workspace_roots": [cwd],
            "originator": "agent-hub",
            "cli_version": "0.172.0",
            "source": "exec",
            "thread_source": "user",
            "model_provider": "openai",
            "hub": HUB_TAG,
        },
    }
    with open(rollout, "w") as f:
        f.write(json.dumps(meta) + "\n")
        for i, m in enumerate(msgs):
            role = m["role"]
            text = m["text"]
            payload = {
                "type": "message",
                "id": "msg_" + sha1(f"{rollout}{i}{text[:40]}")[:24],
                "role": role,
                "content": [
                    {"type": "input_text" if role == "user" else "output_text", "text": text}
                ],
            }
            rec = {
                "timestamp": iso_ms(m.get("created") or created),
                "ordinal": i + 1,
                "type": "response_item",
                "payload": payload,
                "hub": HUB_TAG,
            }
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    codex_insert_thread(thread_id, title or oc_id, cwd, created, rollout)
    return rollout


def codex_all_rollouts() -> list[str]:
    out = []
    root = os.path.join(CODEX_HOME, "sessions")
    if not os.path.isdir(root):
        return out
    for r, _, files in os.walk(root):
        for name in files:
            if name.startswith("rollout-") and name.endswith(".jsonl"):
                out.append(os.path.join(r, name))
    return out


def sync_codex(st: dict, sessions: list[tuple]) -> None:
    session_by_id = {s[0]: s for s in sessions}

    def cwd_of(sid: str) -> str:
        db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
        row = db.execute("SELECT directory FROM session_v2 WHERE id=?", (sid,)).fetchone()
        db.close()
        return row[0] if row and row[0] else os.path.join(HOME, "projects", "dazzling-faraday")

    for sid, title, updated, model in sessions:
        cwd = cwd_of(sid)
        thread_id = codex_sid(sid)
        st["codex"][sid] = thread_id
        existing = None
        for p in codex_all_rollouts():
            if thread_id in p:
                existing = p
                break
        if not existing:
            msgs = oc_after(sid, 0)
            existing = codex_seed(sid, title, cwd, msgs)
            st["codex_n"][thread_id] = 1 + len(msgs)
            st["oc_seq_cx"][sid] = oc_max_seq(sid)
            continue
        last_cx = st["oc_seq_cx"].get(sid)
        if last_cx is None:
            st["oc_seq_cx"][sid] = oc_max_seq(sid)
        elif not oc_busy(sid):
            for m in oc_after(sid, last_cx):
                codex_append(existing, m["role"], m["text"], m["created"])
                st["oc_seq_cx"][sid] = m["seq"]

    # Codex -> OpenCode
    for path in codex_all_rollouts():
        lines = []
        try:
            with open(path) as f:
                for line in f:
                    try:
                        lines.append(json.loads(line))
                    except Exception:
                        pass
        except FileNotFoundError:
            continue
        thread_id = None
        for rec in lines:
            pl = rec.get("payload") or {}
            if rec.get("type") == "session_meta" and pl.get("session_id"):
                thread_id = pl["session_id"]
                break
        if not thread_id:
            continue
        oc_id = next((oc for oc, c in st["codex"].items() if c == thread_id), None)
        if not oc_id or oc_id not in session_by_id:
            continue
        n = len(lines)
        seen = st["codex_n"].get(thread_id)
        if seen is None:
            st["codex_n"][thread_id] = n
            continue
        if n <= seen:
            continue
        model = oc_session_model(oc_id)
        for rec in lines[seen:]:
            if rec.get("hub") == HUB_TAG:
                continue
            if rec.get("type") != "response_item":
                continue
            pl = rec.get("payload") or {}
            if pl.get("type") != "message":
                continue
            role = pl.get("role")
            content = pl.get("content") or []
            text = ""
            if isinstance(content, list):
                parts = []
                for x in content:
                    if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text"):
                        parts.append(x.get("text") or "")
                text = "\n".join(parts)
            elif isinstance(content, str):
                text = content
            text = (text or "").strip()
            if not text:
                continue
            if role == "user":
                oc_append(oc_id, "user", clean(text), parse_iso_ms(rec.get("timestamp")), model)
            elif role == "assistant":
                oc_append(oc_id, "assistant", text, parse_iso_ms(rec.get("timestamp")), model)
        st["codex_n"][thread_id] = n


def sync_pair(st: dict, oc_id: str, agy_id: str) -> None:
    path = agy_path(agy_id)
    if not os.path.exists(path):
        return

    # ---- OpenCode -> AGY ----
    if not oc_busy(oc_id):
        last_oc = st["oc_seq"].get(oc_id)
        if last_oc is None:
            st["oc_seq"][oc_id] = oc_max_seq(oc_id)
        else:
            for m in oc_after(oc_id, last_oc):
                if agy_append(agy_id, m["role"], m["text"], m["created"]):
                    st["oc_seq"][oc_id] = m["seq"]
                    st["agy_n"][agy_id] = st["agy_n"].get(agy_id, 0) + 1

    # ---- AGY -> OpenCode ----
    lines = agy_lines(agy_id)
    n = len(lines)
    seen = st["agy_n"].get(agy_id)
    if seen is None:
        st["agy_n"][agy_id] = n
        return
    if n <= seen:
        return
    model = oc_session_model(oc_id)
    for rec in lines[seen:]:
        if rec.get("hub") == HUB_TAG:
            continue
        typ = rec.get("type")
        text = rec.get("content") or ""
        if typ == "USER_INPUT":
            m = USER_REQ.search(text)
            text = m.group(1) if m else text
            text = clean(text)
            if text:
                oc_append(oc_id, "user", text, parse_iso_ms(rec.get("created_at")), model)
        elif typ == "PLANNER_RESPONSE":
            text = (text or "").strip()
            if text:
                oc_append(oc_id, "assistant", text, parse_iso_ms(rec.get("created_at")), model)
    st["agy_n"][agy_id] = n


def acquire_lock() -> bool:
    os.makedirs(os.path.dirname(LOCK), exist_ok=True)
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        return True
    except FileExistsError:
        # stale lock?
        try:
            pid = int(open(LOCK).read().strip() or 0)
        except Exception:
            pid = 0
        if pid and os.path.exists(f"/proc/{pid}"):
            return False
        try:
            os.remove(LOCK)
        except Exception:
            pass
        return acquire_lock()


def release_lock() -> None:
    try:
        os.remove(LOCK)
    except Exception:
        pass


def loop() -> None:
    st = load_state()
    print("livesync started (two-way; complete assistant rows)", flush=True)
    while True:
        try:
            pair_new_items(st)
            sessions = oc_sessions()
            for oc_id, agy_id in list(st["pairs"].items()):
                try:
                    sync_pair(st, oc_id, agy_id)
                    tag_agy_project(agy_id, "")
                except Exception as e:
                    print(f"pair {oc_id[:12]} error {e}", flush=True)
            try:
                sync_claude(st, sessions)
            except Exception as e:
                print("claude sync error", e, flush=True)
            try:
                sync_codex(st, sessions)
            except Exception as e:
                print("codex sync error", e, flush=True)
            save_state(st)
        except Exception as e:
            import traceback
            print("livesync error", e, flush=True)
            traceback.print_exc()
        time.sleep(POLL)


IMPORT_AGY = False  # opt-in: --import-aggy


def main() -> None:
    global IMPORT_AGY
    if "--repair" in sys.argv:
        n = repair_opencode_stubs()
        print(f"repaired: removed {n} rows")
        return
    if "--import-aggy" in sys.argv:
        IMPORT_AGY = True
    if not acquire_lock():
        print("another livesync is already running", flush=True)
        return
    try:
        n = repair_opencode_stubs()
        if n:
            print(f"startup repair: removed {n} rows", flush=True)
        loop()
    finally:
        release_lock()


if __name__ == "__main__":
    main()
