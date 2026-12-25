import json
import re

from .domain import MAX_FRAME, RemError, digest, identifier, json_text, now, require_bool, require_int


def _validate_episode(entries, tool_steps):
    if not isinstance(entries, list) or not entries or not isinstance(tool_steps, list):
        raise RemError("BAD_REQUEST")
    roles = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {"entry_id", "parent_id", "timestamp", "role"}:
            raise RemError("BAD_REQUEST")
        entry_id = identifier(entry["entry_id"])
        if entry["parent_id"] is not None:
            identifier(entry["parent_id"])
        timestamp = entry["timestamp"]
        role = entry["role"]
        allowed_roles = ("user",) if index == 0 else ("assistant", "toolResult")
        if not isinstance(timestamp, str) or not 1 <= len(timestamp) <= 40:
            raise RemError("BAD_REQUEST")
        if entry_id in roles or role not in allowed_roles:
            raise RemError("BAD_REQUEST")
        roles[entry_id] = (role, index)
    if not any(role == "assistant" for role, _ in roles.values()):
        raise RemError("BAD_REQUEST")

    calls = set()
    call_positions = set()
    results = set()
    for step in tool_steps:
        if not isinstance(step, dict) or set(step) != {"call_id", "tool_name", "call", "result"}:
            raise RemError("BAD_REQUEST")
        call_id, tool_name = step["call_id"], step["tool_name"]
        if not all(isinstance(value, str) and 1 <= len(value) <= 512 for value in (call_id, tool_name)):
            raise RemError("BAD_REQUEST")
        call, result = step["call"], step["result"]
        if call_id in calls or (call is None and result is None):
            raise RemError("BAD_REQUEST")
        calls.add(call_id)
        if call is not None:
            if not isinstance(call, dict) or set(call) != {"entry_id", "content_index"}:
                raise RemError("BAD_REQUEST")
            call_entry = identifier(call["entry_id"])
            position = (call_entry, require_int(call["content_index"], 0, MAX_FRAME))
            if roles.get(call_entry, (None, 0))[0] != "assistant" or position in call_positions:
                raise RemError("BAD_REQUEST")
            call_positions.add(position)
        if result is not None:
            if not isinstance(result, dict) or set(result) != {"entry_id", "is_error"}:
                raise RemError("BAD_REQUEST")
            result_entry = identifier(result["entry_id"])
            if roles.get(result_entry, (None, 0))[0] != "toolResult" or result_entry in results:
                raise RemError("BAD_REQUEST")
            if call is not None and roles[call_entry][1] >= roles[result_entry][1]:
                raise RemError("BAD_REQUEST")
            require_bool(result["is_error"])
            results.add(result_entry)
    if results != {entry_id for entry_id, (role, _) in roles.items() if role == "toolResult"}:
        raise RemError("BAD_REQUEST")


def context_tags(tags):
    if not isinstance(tags, dict) or len(tags) > 8:
        raise RemError("INVALID_CONTEXT")
    for key, value in tags.items():
        if (not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,30}", key)
                or not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", value)):
            raise RemError("INVALID_CONTEXT")
    return tags


def save_episode(db, session_id, payload):
    if set(payload) - {"context"} != {"token", "entries", "tool_steps"}:
        raise RemError("BAD_REQUEST")
    entries, tool_steps = payload["entries"], payload["tool_steps"]
    _validate_episode(entries, tool_steps)
    episode = {"entries": entries, "tool_steps": tool_steps}
    # Reopening a session under different settings must not relabel old evidence.
    fingerprint = digest(episode)
    tags = context_tags(payload.get("context", {}))
    if tags:
        episode["context"] = tags
    body = json_text(episode)
    # The response also includes the session and capture metadata.
    if len(body) > MAX_FRAME - 1024:
        raise RemError("FRAME_TOO_LARGE")
    insert = db.execute(
        "INSERT INTO episodes(session_id,fingerprint,captured_at,body) VALUES (?,?,?,?) "
        "ON CONFLICT(session_id,fingerprint) DO NOTHING",
        (session_id, fingerprint, now(), body),
    )
    row = db.execute(
        "SELECT id FROM episodes WHERE session_id=? AND fingerprint=?", (session_id, fingerprint)
    ).fetchone()
    return {"id": f"ep{row['id']}", "created": insert.rowcount == 1}


def get_episode(db, payload):
    if set(payload) != {"token", "id"}:
        raise RemError("BAD_REQUEST")
    episode_id = payload["id"]
    if not isinstance(episode_id, str) or not re.fullmatch(r"ep[1-9][0-9]{0,17}", episode_id):
        raise RemError("BAD_REQUEST")
    row = db.execute(
        "SELECT session_id,captured_at,body FROM episodes WHERE id=?", (int(episode_id[2:]),)
    ).fetchone()
    if row is None:
        raise RemError("BAD_SCOPE")
    return {
        "id": episode_id,
        "session_id": row["session_id"],
        "captured_at": row["captured_at"],
        **json.loads(row["body"]),
    }
