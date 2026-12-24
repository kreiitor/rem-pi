from datetime import datetime, timedelta, timezone
from uuid import uuid4

from .domain import RemError, identifier, require_int
from .general_memory import _isolate


TASK_SCHEMA = """
CREATE TABLE IF NOT EXISTS rem_tasks (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, state TEXT NOT NULL,
    revision INTEGER NOT NULL, checkpoint TEXT, writer TEXT, expires_at INTEGER NOT NULL,
    ended_at INTEGER
);
CREATE TABLE IF NOT EXISTS rem_task_workers (
    task TEXT NOT NULL, session TEXT NOT NULL, PRIMARY KEY(task,session)
);
CREATE INDEX IF NOT EXISTS rem_tasks_expiry ON rem_tasks(expires_at) WHERE state='active';
"""


def expire_tasks(db):
    stamp = int(datetime.now(timezone.utc).timestamp())
    db.execute("""UPDATE rem_tasks SET state='expired',checkpoint=NULL,writer=NULL,ended_at=?
                  WHERE state='active' AND expires_at<=?""", (stamp, stamp))
    db.execute("""DELETE FROM rem_task_workers WHERE EXISTS (
                  SELECT 1 FROM rem_tasks WHERE id=rem_task_workers.task AND state!='active')""")


def task_operation(store, session, payload, config):
    _isolate(config)
    db = store.db
    action = payload.get("action")
    if action == "start":
        hours = require_int(payload.get("hours", 72), 1, 720)
        expires = int((datetime.now(timezone.utc) + timedelta(hours=hours)).timestamp())
        task = "task-" + uuid4().hex
        db.execute("INSERT INTO rem_tasks VALUES (?,?,'active',0,NULL,NULL,?,NULL)", (task, session, expires))
        return {"task": task, "state": "active", "revision": 0, "expires_at": expires, "role": "owner"}
    task = identifier(payload.get("task"), "BAD_SCOPE")
    row = db.execute("SELECT * FROM rem_tasks WHERE id=?", (task,)).fetchone()
    owner = row and row["owner"] == session
    worker = row and db.execute("SELECT 1 FROM rem_task_workers WHERE task=? AND session=?", (task, session)).fetchone()
    if not (owner or worker):
        raise RemError("DENIED")
    if row["state"] != "active":
        return {"task": task, "state": row["state"]}

    result = {"task": task, "state": "active", "revision": row["revision"],
              "expires_at": row["expires_at"], "role": "owner" if owner else "worker"}
    if action == "read":
        return {**result, "checkpoint": row["checkpoint"], "writer_session": row["writer"]}
    if action == "write":
        if require_int(payload.get("revision"), 0, 2**53 - 1) != row["revision"]:
            raise RemError("STALE_REVISION")
        checkpoint = payload.get("checkpoint")
        if (not isinstance(checkpoint, str) or not checkpoint.strip()
                or len(checkpoint) > 3000 or "\x00" in checkpoint):
            raise RemError("BAD_REQUEST")
        db.execute("UPDATE rem_tasks SET checkpoint=?,writer=?,revision=revision+1 WHERE id=?",
                   (checkpoint, session, task))
        return {**result, "revision": row["revision"] + 1}
    if not owner:
        raise RemError("DENIED")
    if action in ("grant", "revoke"):
        worker_session = identifier(payload.get("worker"), "BAD_SCOPE")
        if worker_session == session:
            raise RemError("BAD_SCOPE")
        if action == "grant":
            if not db.execute("SELECT 1 FROM sessions WHERE id=?", (worker_session,)).fetchone():
                raise RemError("BAD_SCOPE")
            db.execute("INSERT OR IGNORE INTO rem_task_workers VALUES (?,?)", (task, worker_session))
        else:
            db.execute("DELETE FROM rem_task_workers WHERE task=? AND session=?", (task, worker_session))
        return {**result, "worker": worker_session, "granted": action == "grant"}
    if action in ("completed", "cancelled"):
        stamp = int(datetime.now(timezone.utc).timestamp())
        db.execute("UPDATE rem_tasks SET state=?,checkpoint=NULL,writer=NULL,ended_at=? WHERE id=?",
                   (action, stamp, task))
        db.execute("DELETE FROM rem_task_workers WHERE task=?", (task,))
        return {"task": task, "state": action}
    raise RemError("BAD_REQUEST")
