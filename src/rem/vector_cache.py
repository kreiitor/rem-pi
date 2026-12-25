"""Disposable, repository-local embeddings. Never cache queries, keys or service URLs."""
import base64
import math
import re
import struct

from .domain import RemError, ref_number, require_memory_mode

VECTOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS rem_vectors (
    provider TEXT NOT NULL, version INTEGER NOT NULL, content TEXT NOT NULL,
    vector BLOB NOT NULL, PRIMARY KEY(provider, version, content)
);
CREATE INDEX IF NOT EXISTS rem_vectors_by_version ON rem_vectors(version);
CREATE TRIGGER IF NOT EXISTS rem_deactivate_vectors AFTER UPDATE OF head ON rem_general_cards
BEGIN
    DELETE FROM rem_vectors WHERE version=OLD.head;
END;
"""


def _fingerprint(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise RemError("BAD_REQUEST")
    return value


def _decode(text):
    if not isinstance(text, str) or not 1 <= len(text) <= 45000:
        raise RemError("BAD_REQUEST")
    try:
        data = base64.b64decode(text, validate=True)
    except ValueError as error:
        raise RemError("BAD_REQUEST") from error
    if not data or len(data) % 4 or len(data) > 32768:
        raise RemError("BAD_REQUEST")
    values = struct.unpack(f"<{len(data) // 4}f", data)
    if not math.isclose(math.hypot(*values), 1, rel_tol=1e-5):
        raise RemError("BAD_REQUEST")
    return data


def vector_cache(store, session, payload, config):
    require_memory_mode(config)
    db = store.db
    action = payload.get("action")
    if action == "clear":
        count = db.execute("DELETE FROM rem_vectors").rowcount
        store.audit(session, None, "embedding_cache_cleared", count=count)
        return {"cleared": count}
    provider = _fingerprint(payload.get("provider"))
    items = payload.get("items")
    if action not in ("get", "put") or not isinstance(items, list) or not 1 <= len(items) <= 64:
        raise RemError("BAD_REQUEST")
    vectors = {}
    consumed = size = 0
    for item in items:
        if not isinstance(item, dict):
            raise RemError("BAD_REQUEST")
        version = ref_number("gm", item.get("id"))
        content = _fingerprint(item.get("content"))
        if not db.execute("""SELECT 1 FROM rem_general_cards c JOIN rem_general_versions v ON v.id=c.head
                             WHERE v.id=? AND v.status='approved'""", (version,)).fetchone():
            consumed += 1
            continue
        if action == "put":
            db.execute("INSERT OR REPLACE INTO rem_vectors VALUES (?,?,?,?)",
                       (provider, version, content, _decode(item.get("vector"))))
        else:
            row = db.execute("SELECT vector FROM rem_vectors WHERE provider=? AND version=? AND content=?",
                             (provider, version, content)).fetchone()
            if row:
                encoded = base64.b64encode(row[0]).decode("ascii")
                if size + len(encoded) > 58000:
                    break
                vectors[item["id"]] = encoded
                size += len(encoded)
        consumed += 1
    return {"consumed": consumed, "vectors": vectors}
