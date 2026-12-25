import json
import sqlite3
from pathlib import Path

from .domain import RemError, digest, evidence_id, json_text, now, scope_json
from .project_memory import MEMORY_SCHEMA
from .general_memory import GENERAL_SCHEMA, index_pending_readings
from .tasks import TASK_SCHEMA
from .support import SUPPORT_SCHEMA
from .vector_cache import VECTOR_SCHEMA


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY, token TEXT NOT NULL, config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    session TEXT NOT NULL, id TEXT NOT NULL, module TEXT, deps TEXT,
    offered INTEGER NOT NULL DEFAULT 0, closed INTEGER NOT NULL DEFAULT 0,
    hints TEXT NOT NULL DEFAULT '[]', PRIMARY KEY(session, id)
);
CREATE TABLE IF NOT EXISTS requests (
    id TEXT PRIMARY KEY, digest TEXT NOT NULL, response TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    captured_at TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(session_id, fingerprint)
);
CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY, identity TEXT NOT NULL UNIQUE, content TEXT NOT NULL,
    source TEXT UNIQUE, session TEXT, turn TEXT, call_id TEXT, kind TEXT,
    module TEXT, deps TEXT, action TEXT, target TEXT, outcome TEXT,
    executed INTEGER NOT NULL, duration_ms INTEGER NOT NULL,
    payload TEXT NOT NULL, recorded_at TEXT NOT NULL, withdrawn INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS observations_scope ON observations(module, deps, kind, action, target);
CREATE INDEX IF NOT EXISTS observations_turn ON observations(session, turn, call_id, kind);
CREATE TABLE IF NOT EXISTS belief_versions (
    key TEXT NOT NULL, revision INTEGER NOT NULL, module TEXT NOT NULL, deps TEXT,
    status TEXT NOT NULL, value INTEGER, evidence_ids TEXT NOT NULL,
    supersedes INTEGER, recorded_at TEXT NOT NULL, PRIMARY KEY(key, revision)
);
CREATE INDEX IF NOT EXISTS belief_scope ON belief_versions(key, module, deps, revision);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY, session TEXT NOT NULL, turn TEXT, event TEXT NOT NULL,
    detail TEXT NOT NULL, recorded_at TEXT NOT NULL
);
"""

class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None, timeout=0.2)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.executescript("BEGIN;\n" + SCHEMA + MEMORY_SCHEMA + GENERAL_SCHEMA + TASK_SCHEMA + SUPPORT_SCHEMA + VECTOR_SCHEMA)
            index_pending_readings(self.db)
            self.db.commit()
        except BaseException:
            self.db.close()
            raise

    def audit(self, session, turn, event, **detail):
        self.db.execute(
            "INSERT INTO audit(session,turn,event,detail,recorded_at) VALUES (?,?,?,?,?)",
            (session, turn, event, json_text(detail), now()),
        )

    def turn(self, session, turn_id, scope=None):
        self.db.execute("INSERT OR IGNORE INTO turns(session,id) VALUES (?,?)", (session, turn_id))
        row = self.db.execute("SELECT * FROM turns WHERE session=? AND id=?", (session, turn_id)).fetchone()
        if row["closed"]:
            raise RemError("TURN_CLOSED")
        if scope is not None:
            self.db.execute(
                "UPDATE turns SET module=?,deps=? WHERE session=? AND id=?", (*scope, session, turn_id)
            )
        return row

    def latest(self, key, scope):
        return self.db.execute(
            """SELECT * FROM belief_versions WHERE key=? AND module=? AND deps IS ?
               ORDER BY revision DESC LIMIT 1""",
            (key, *scope),
        ).fetchone()

    @staticmethod
    def belief_record(row):
        if row is None:
            return None
        return {
            "id": f"{row['key']}@{row['revision']}", "key": row["key"],
            "revision": row["revision"], "scope": scope_json((row["module"], row["deps"])),
            "value": bool(row["value"]) if row["value"] is not None else None,
            "status": row["status"], "evidence_ids": json.loads(row["evidence_ids"]),
            "supersedes": row["supersedes"], "recorded_at": row["recorded_at"],
        }

    def revise(self, key, scope, status, value, refs, session, turn):
        previous = self.latest(key, scope)
        refs_text = json_text(refs)
        if previous and (previous["status"], previous["value"], previous["evidence_ids"]) == (status, value, refs_text):
            return self.belief_record(previous)
        last = self.db.execute("SELECT MAX(revision) AS rev FROM belief_versions WHERE key=?", (key,)).fetchone()["rev"]
        revision = (last or 0) + 1
        self.db.execute(
            "INSERT INTO belief_versions VALUES (?,?,?,?,?,?,?,?,?)",
            (key, revision, *scope, status, value, refs_text, last, now()),
        )
        self.audit(session, turn, "revised", key=key, revision=revision, state=status, refs=refs)
        return self.belief_record(self.latest(key, scope))

    def evidence_belief(self, key, scope, target, session, turn):
        hits = self.db.execute(
            """SELECT MIN(id) AS ref,outcome FROM observations
               WHERE module=? AND deps=? AND target IS ? AND kind='end' AND executed=1
                 AND action='check' AND withdrawn=0 AND outcome IN ('passes','fails')
               GROUP BY outcome ORDER BY outcome""",
            (*scope, target),
        ).fetchall()
        if not hits:
            return self.revise(key, scope, "withdrawn", None, [], session, turn)
        status = "supported" if len(hits) == 1 else "conflicted"
        value = (hits[0]["outcome"] == "passes") if status == "supported" else None
        return self.revise(key, scope, status, value, [evidence_id(hit["ref"]) for hit in hits], session, turn)

    def observed(self, session, turn, event, scope, executed, outcome, source_hash):
        call_id = event["call_id"]
        event_identity = digest([session, turn, call_id, event["kind"]])
        content = digest(event)
        payload = json_text({"eligible": event["eligible"]} if "eligible" in event else {})
        previous = self.db.execute(
            "SELECT * FROM observations WHERE identity=? OR source=? ORDER BY identity=? DESC LIMIT 1",
            (event_identity, source_hash, event_identity),
        ).fetchone()
        if previous:
            if previous["content"] != content:
                same_source = source_hash is not None and previous["source"] == source_hash and previous["identity"] != event_identity
                same_observation = (
                    previous["module"], previous["deps"], previous["action"], previous["target"],
                    previous["outcome"], bool(previous["executed"]), previous["duration_ms"], previous["payload"],
                ) == (*scope, event["action"], event["target"], outcome, executed, event.get("duration_ms", 0), payload)
                if not same_source or not same_observation:
                    raise RemError("ID_CONFLICT")
            return previous["id"], True
        cursor = self.db.execute(
            """INSERT INTO observations(identity,content,source,session,turn,call_id,kind,module,deps,
                                        action,target,outcome,executed,duration_ms,payload,recorded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (event_identity, content, source_hash, session, turn, call_id, event["kind"], *scope, event["action"],
             event["target"], outcome, executed, event.get("duration_ms", 0), payload, now()),
        )
        return cursor.lastrowid, False
