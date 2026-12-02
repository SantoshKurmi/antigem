#!/usr/bin/env python3
"""One-way live mirror of new OpenCode turns into the paired Antigravity brain.

OpenCode -> AGY: new user/assistant text is appended to the paired brain
transcript so the AGY CLI can read it.

AGY -> OpenCode: **never** written directly into opencode.db. Writing partial
assistant rows (`{"time":...,"type":"assistant"}`) crashes OpenCode's decoder
(Session.MessageDecodeError / SchemaError: Missing key "agent") and the whole
session becomes unopenable. The other direction is the hub MCP tools
(`chats_read agent=antigravity`) and the mini app.

Also repairs leftover `msg_sync_*` stubs from the old two-way writer.

  python3 livesync.py            # mirror loop
  python3 livesync.py --repair   # delete msg_sync_* stubs, then exit
"""
import json
import os
import sqlite3
import time
import uuid
import hashlib
import re
import sys

HOME = os.path.expanduser("~")
OC_DB = os.path.join(HOME, ".local/share/opencode/opencode.db")
BRAIN = os.path.join(HOME, ".gemini/antigravity-cli/brain")
SUM = os.path.join(HOME, ".gemini/antigravity-cli/conversation_summaries.db")
STATE = os.path.join(HOME, ".local/share/agent-hub/livesync.json")
POLL = 3.0

antigem_re = re.compile(r"<antigem-expansion[^>]*>[\s\S]*?</antigem-expansion>")
# lines we appended (skip on any future read-back)
HUB_TAG = ',"hub":"opencode-livesync"'


def clean(s: str) -> str:
    return antigem_re.sub("", s or "").strip()


def now_ms() -> int:
    return int(time.time() * 1000)


def now_iso(ms=None) -> str:
    ms = ms or now_ms()
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ms / 1000))


def load_state() -> dict:
    try:
        return json.load(open(STATE))
    except Exception:
        return {"pairs": {}, "oc_seq": {}, "agy_n": {}}


def save_state(st: dict) -> None:
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(st, open(tmp, "w"), indent=2)
    os.replace(tmp, STATE)


def repair_opencode_stubs() -> int:
    """Delete incomplete msg_sync_* rows that crash OpenCode's decoder.

    A valid assistant row must carry at least the `agent` key. Old livesync
    wrote `{"time":...,"type":"assistant"}` which is enough to 500 every
    /session/:id/message request.
    """
    if not os.path.exists(OC_DB):
        return 0
    db = sqlite3.connect(OC_DB, timeout=10)
    db.execute("PRAGMA busy_timeout=10000")
    n = 0
    # 1) any msg_sync_* leftover
    cur = db.execute(
        "DELETE FROM session_part WHERE message_id IN "
        "(SELECT id FROM session_message WHERE id LIKE 'msg_sync_%')"
    )
    n += cur.rowcount
    cur = db.execute("DELETE FROM session_message WHERE id LIKE 'msg_sync_%'")
    n += cur.rowcount
    # 2) any assistant row missing `agent` (belt and suspenders)
    bad = []
    for mid, data in db.execute(
        "SELECT id, data FROM session_message WHERE type='assistant'"
    ):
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


def oc_sessions() -> list[tuple]:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA busy_timeout=2000")
    rows = db.execute(
        "SELECT id, title, time_updated FROM session_v2 WHERE time_archived IS NULL ORDER BY time_updated DESC"
    ).fetchall()
    db.close()
    return rows


def oc_after(session_id: str, after_seq: int) -> list[dict]:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    db.execute("PRAGMA busy_timeout=2000")
    rows = db.execute(
        "SELECT id, type, seq, time_created FROM session_message "
        "WHERE session_id=? AND seq>? AND type IN ('user','assistant') ORDER BY seq",
        (session_id, after_seq),
    ).fetchall()
    out = []
    for mid, mtype, seq, tc in rows:
        text = ""
        if mtype == "user":
            row = db.execute(
                "SELECT data FROM session_message WHERE id=?", (mid,)
            ).fetchone()
            if row:
                try:
                    text = clean(json.loads(row[0]).get("text") or "")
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
            text = "\n".join(texts)
        if text:
            out.append({"id": mid, "role": mtype, "text": text, "seq": seq, "created": tc})
    db.close()
    return out


def oc_max_seq(session_id: str) -> int:
    db = sqlite3.connect(f"file:{OC_DB}?mode=ro", uri=True, timeout=3)
    seq = db.execute(
        "SELECT COALESCE(MAX(seq),0) FROM session_message WHERE session_id=?", (session_id,)
    ).fetchone()[0]
    db.close()
    return seq


def agy_path(conv_id: str) -> str:
    return os.path.join(BRAIN, conv_id, ".system_generated/logs/transcript.jsonl")


def agy_lines(conv_id: str) -> list[dict]:
    path = agy_path(conv_id)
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
            "hub": "opencode-livesync",
        }
    else:
        rec = {
            "step_index": idx,
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": "DONE",
            "created_at": ts,
            "content": text,
            "hub": "opencode-livesync",
        }
    with open(path, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    try:
        db = sqlite3.connect(SUM, timeout=3)
        db.execute(
            "UPDATE conversation_summaries SET last_modified_time=? WHERE conversation_id=?",
            (time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(created_ms / 1000)), conv_id),
        )
        db.commit()
        db.close()
    except Exception:
        pass
    return True


def ensure_brain(oc_id: str, title: str, msgs: list[dict]) -> str:
    # already have a brain with this title?
    for conv_id in os.listdir(BRAIN):
        t = os.path.join(BRAIN, conv_id, "custom_title.txt")
        if os.path.exists(t) and open(t).read().strip() == title:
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
                        "hub": "opencode-livesync",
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
                        "hub": "opencode-livesync",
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
        open(dest, "w").write(blob)
    open(os.path.join(folder, "custom_title.txt"), "w").write(title)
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


def loop():
    st = load_state()
    print("livesync started (OC -> AGY only; never writes opencode.db)", flush=True)
    while True:
        try:
            sessions = oc_sessions()
            for sid, title, updated in sessions:
                title = title or sid
                pair = st["pairs"].get(sid)
                if not pair:
                    msgs = oc_after(sid, st["oc_seq"].get(sid, -1))
                    if not msgs:
                        pair = ensure_brain(sid, title, [])
                        st["pairs"][sid] = pair
                        st["oc_seq"][sid] = oc_max_seq(sid)
                        st["agy_n"][pair] = 0
                        continue
                    pair = ensure_brain(sid, title, msgs)
                    st["pairs"][sid] = pair
                    st["oc_seq"][sid] = oc_max_seq(sid)
                    st["agy_n"][pair] = len(msgs)
                    continue
                # existing pair: new opencode turns -> AGY
                msgs = oc_after(sid, st["oc_seq"].get(sid, 0))
                for m in msgs:
                    if agy_append(pair, m["role"], m["text"], m["created"]):
                        st["oc_seq"][sid] = m["seq"]
                        st["agy_n"][pair] = st["agy_n"].get(pair, 0) + 1
            save_state(st)
        except Exception as e:
            print("livesync error", e, flush=True)
        time.sleep(POLL)


def main():
    if "--repair" in sys.argv:
        n = repair_opencode_stubs()
        print(f"repaired: removed {n} stub rows")
        return
    # always repair on startup so a crashed old writer cannot linger
    n = repair_opencode_stubs()
    if n:
        print(f"startup repair: removed {n} stub rows", flush=True)
    loop()


if __name__ == "__main__":
    main()
