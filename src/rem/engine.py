import json
import secrets
from pathlib import Path

from .domain import (
    CHECK_MS, KEY_NPM, MODES, VERSION, RemError, clean_event,
    digest, evidence_id, evidence_number, identifier, json_text, require_bool,
    require_int, scope_json, scope_of,
)
from .store import Store
from .episodes import get_episode, save_episode
from .dream import dream
from .vector_cache import vector_cache
from . import general_memory, memory_recall, memory_review, project_memory, tasks


MEMORY_OPERATIONS = {
    "dream": dream,
    "vector_cache": vector_cache,
    "capture_memory": project_memory.capture_memory,
    "save_general_drafts": general_memory.save_drafts,
    "open_question": general_memory.open_question,
    "compare_general": memory_review.compare_general,
    "review_general_draft": general_memory.review_draft,
    "recall_general": memory_recall.recall_general,
    "general_search_page": memory_recall.general_search_page,
    "task_checkpoint": tasks.task_operation,
    "inspect_general": general_memory.inspect_general,
    "restore_general": general_memory.restore_general,
    "deliver_general": memory_recall.deliver_general,
    "recall_memory": project_memory.recall_memory,
    "inspect_memory": project_memory.inspect_memory,
    "withdraw_memory": project_memory.withdraw_memory,
    "record_memory_delivery": project_memory.record_memory_delivery,
}
UNCACHED_READS = {"general_search_page", "recall_general", "recall_memory", "vector_cache"}


class Engine:
    def __init__(self, root: Path):
        self.root = root
        self.store = None
        self.store_repo = None

    def dispatch(self, request):
        if not isinstance(request, dict):
            raise RemError("BAD_REQUEST")
        if type(request.get("v")) is not int or request["v"] != VERSION:
            raise RemError("BAD_VERSION")
        if set(request) != {"v", "request_id", "repo_id", "session_id", "op", "payload"}:
            raise RemError("BAD_REQUEST")
        repo = identifier(request["repo_id"], "BAD_SCOPE")
        session = identifier(request["session_id"], "BAD_SCOPE")
        identifier(request["request_id"])
        operation, payload = request["op"], request["payload"]
        allowed = {
            "open", "lookup", "observe", "report_offer", "explain",
            "withdraw", "close", "status", "save_episode", "get_episode",
        }
        if not isinstance(operation, str) or operation not in allowed | MEMORY_OPERATIONS.keys() or not isinstance(payload, dict):
            raise RemError("BAD_REQUEST")
        if self.store is None or self.store_repo != repo:
            if self.store is not None:
                self.store.db.close()
            self.store = Store(self.root / digest(repo) / "memory.sqlite3")
            self.store_repo = repo
        store = self.store
        if operation in ("open", "task_checkpoint"):
            # Expiry must persist even if the requested action is denied later.
            tasks.expire_tasks(store.db)
        store.db.execute("BEGIN IMMEDIATE")
        try:
            row = store.db.execute("SELECT token,config FROM sessions WHERE id=?", (session,)).fetchone()
            if operation != "open":
                if not row or not self._authorized(row["token"], payload):
                    raise RemError("DENIED")
                config = json.loads(row["config"])
                if config["mode"] == "observe" and operation in ("lookup", "report_offer"):
                    raise RemError("DENIED")

            request_digest = digest(request)
            action = payload.get("action")
            cache = operation not in UNCACHED_READS and not (operation == "task_checkpoint" and action == "read")
            if operation == "dream" and action not in ("merge", "propose"):
                cache = False
            previous = store.db.execute("SELECT digest,response FROM requests WHERE id=?", (request["request_id"],)).fetchone()
            if previous:
                if previous["digest"] != request_digest:
                    raise RemError("ID_CONFLICT")
                result = json.loads(previous["response"])
                if result.get("invalidated"):
                    raise RemError("STALE_REVISION")
            else:
                if operation == "open":
                    result = self._open(store, session, payload, row)
                elif operation == "save_episode":
                    result = save_episode(store.db, session, payload)
                elif operation == "get_episode":
                    result = get_episode(store.db, payload)
                elif operation in MEMORY_OPERATIONS:
                    result = MEMORY_OPERATIONS[operation](store, session, payload, config)
                else:
                    result = getattr(self, operation)(store, session, payload, config)
                if cache:
                    store.db.execute(
                        "INSERT INTO requests(id,digest,response) VALUES (?,?,?)",
                        (request["request_id"], request_digest, json_text(result)),
                    )
            store.db.execute("COMMIT")
            return result
        except BaseException:
            store.db.execute("ROLLBACK")
            raise

    @staticmethod
    def _authorized(token, payload):
        supplied = payload.get("token")
        return isinstance(supplied, str) and secrets.compare_digest(token, supplied)

    @staticmethod
    def _config(payload):
        mode = payload.get("mode")
        if mode not in MODES:
            raise RemError("DENIED")
        if payload.get("reason") not in ("startup", "new", "resume", "fork", "reload"):
            raise RemError("BAD_REQUEST")
        if payload.get("authorized_checks") or require_bool(payload.get("isolated", False)):
            raise RemError("DENIED")
        return {
            "tree": identifier(payload.get("worktree"), "BAD_SCOPE"),
            "mode": mode,
            "isolated": False,
        }

    def _open(self, store, session, payload, previous):
        config = self._config(payload)
        if previous:
            # Earlier sessions also stored check budgets. Match the project and mode.
            saved = json.loads(previous["config"])
            if any(saved.get(key) != value for key, value in config.items()):
                raise RemError("BAD_SCOPE")
            token = previous["token"]
        else:
            token = secrets.token_urlsafe(24)
            store.db.execute("INSERT INTO sessions VALUES (?,?,?)", (session, token, json_text(config)))
        store.audit(session, None, "session_opened", mode=config["mode"], reason=payload["reason"])
        return {"token": token, "v": VERSION}

    def _turn(self, store, session, payload, scope=None):
        turn_id = identifier(payload.get("turn_id"))
        store.turn(session, turn_id, scope)
        return turn_id

    def lookup(self, store, session, payload, config):
        scope = scope_of(payload["scope"])
        if payload.get("task_tag", scope[0]) != scope[0]:
            raise RemError("BAD_SCOPE")
        self._turn(store, session, payload, scope)
        current = store.latest(KEY_NPM, scope)
        belief = store.belief_record(current) or {
            "revision": 0, "status": "unknown", "value": None, "evidence_ids": [],
        }
        return {"scope": scope_json(scope), "beliefs": [belief], "reason": "ok"}

    def observe(self, store, session, payload, config):
        turn = self._turn(store, session, payload)
        events = payload.get("events")
        if not isinstance(events, list) or not 1 <= len(events) <= 24:
            raise RemError("BAD_REQUEST")
        results = []
        for event in map(clean_event, events):
            identity = digest([session, turn, event["call_id"], event["kind"]])
            old = store.db.execute(
                "SELECT id,content FROM observations WHERE identity=?", (identity,)
            ).fetchone()
            if old:
                if old["content"] != digest(event):
                    raise RemError("ID_CONFLICT")
                results.append({"event_id": evidence_id(old["id"]), "duplicate": True})
            else:
                results.append(self._observe_one(store, session, turn, event))
        return {"events": results}

    def _observe_one(self, store, session, turn, event):
        scope = scope_of(event["scope"])
        call_id, action, target = event["call_id"], event["action"], event["target"]
        executed = False
        outcome = None
        pair = None
        if event["kind"] == "end":
            pair = store.db.execute(
                "SELECT * FROM observations WHERE session=? AND turn=? AND call_id=? AND kind='start'",
                (session, turn, call_id),
            ).fetchone()
            matched = (
                pair and pair["action"] == action and pair["target"] == target
                and pair["module"] == scope[0] and pair["deps"] == scope[1]
            )
            executed = bool(matched and event["executed"] and event["eligible"])
            outcome = event["outcome"] if executed else "unexecuted"
            if matched and event["executed"] and not event["eligible"]:
                scope = (pair["module"], pair["deps"])
                outcome = "environment_error"
            if executed and action == "check" and event["duration_ms"] > CHECK_MS:
                outcome = "timeout"
        source = event.get("source_id") if event["kind"] == "end" and executed else None
        row_id, duplicate = store.observed(
            session, turn, event, scope, executed, outcome, digest(source) if source else None
        )
        if duplicate:
            return {"event_id": evidence_id(row_id), "duplicate": True}
        ref = evidence_id(row_id)
        if event["kind"] == "start":
            return {"event_id": ref, "duplicate": False}
        belief = None
        if executed and scope[0] == "npm" and outcome in ("passes", "fails"):
            belief = store.evidence_belief(KEY_NPM, scope, None, session, turn)
        return {"event_id": ref, "duplicate": False, "executed": executed, "outcome": outcome, "belief": belief}

    def report_offer(self, store, session, payload, config):
        scope = scope_of(payload["scope"])
        turn = self._turn(store, session, payload)
        turn_row = store.db.execute("SELECT * FROM turns WHERE session=? AND id=?", (session, turn)).fetchone()
        if (turn_row["module"], turn_row["deps"]) != scope:
            raise RemError("STALE_REVISION")
        if payload.get("decision") != "injected" or payload.get("offer_id") is not None:
            raise RemError("BAD_REQUEST")
        current = store.latest(KEY_NPM, scope)
        revision = current["revision"] if current else 0
        refs = json.loads(current["evidence_ids"]) if current else []
        if payload.get("expected_revision") != revision or payload.get("refs", []) != refs:
            raise RemError("STALE_REVISION")
        input_bound = require_int(payload.get("input_bound", 0), 0, 384)
        store.audit(session, turn, "injected", refs=refs, input_bound=input_bound)
        return {"state": "injected"}

    def explain(self, store, session, payload, config):
        value = payload.get("id")
        if isinstance(value, str) and "@" in value:
            key, _, revision_text = value.partition("@")
            if key != KEY_NPM:
                raise RemError("BAD_SCOPE")
            if not revision_text.isascii() or not revision_text.isdigit():
                raise RemError("BAD_SCOPE")
            revision = require_int(int(revision_text), 1, 2**53 - 1, "BAD_SCOPE")
            row = store.db.execute(
                "SELECT * FROM belief_versions WHERE key=? AND revision=?", (key, revision)
            ).fetchone()
            if not row:
                raise RemError("BAD_SCOPE")
            belief = store.belief_record(row)
            sources = [self._source(store, ref) for ref in belief["evidence_ids"]]
            if any(source.get("withdrawn") for source in sources):
                belief.update(status="withdrawn", value=None)
            belief["sources"] = sources
            return belief
        return self._source(store, value)

    @staticmethod
    def _source(store, ref):
        row = store.db.execute("SELECT * FROM observations WHERE id=? AND (module='npm' OR module IS NULL)", (evidence_number(ref),)).fetchone()
        if row is None:
            raise RemError("BAD_SCOPE")
        if row["withdrawn"]:
            return {"id": ref, "withdrawn": True}
        return {
            "id": ref, "session_id": row["session"], "turn_id": row["turn"],
            "tool_call_id": row["call_id"], "scope": scope_json((row["module"], row["deps"])),
            "kind": row["kind"], "action": row["action"], "target": row["target"],
            "outcome": row["outcome"], "executed": bool(row["executed"]),
            "observed_at": row["recorded_at"], **json.loads(row["payload"]),
        }

    def withdraw(self, store, session, payload, config):
        ref = payload.get("id")
        row = store.db.execute(
            "SELECT * FROM observations WHERE id=? AND module='npm' AND kind='end'", (evidence_number(ref),)
        ).fetchone()
        if row is None:
            raise RemError("BAD_SCOPE")
        scope = (row["module"], row["deps"])
        expected = payload.get("expected_revision")
        if expected is not None:
            current = store.latest(KEY_NPM, scope)
            if not current or current["revision"] != expected:
                raise RemError("STALE_REVISION")
        remove = require_bool(payload.get("delete", False))
        store.db.execute("UPDATE observations SET withdrawn=1 WHERE id=?", (row["id"],))
        if remove:
            store.db.execute(
                """UPDATE observations SET session=NULL,turn=NULL,call_id=NULL,module=NULL,deps=NULL,
                   action=NULL,target=NULL,outcome=NULL,executed=0,duration_ms=0,payload='{}'
                   WHERE id=? OR (session=? AND call_id=? AND kind='start')""",
                (row["id"], row["session"], row["call_id"]),
            )
        if scope[0] == "npm" and row["outcome"] in ("passes", "fails"):
            store.evidence_belief(KEY_NPM, scope, None, session, None)
        store.db.execute(
            "UPDATE requests SET response=? WHERE instr(response,?)>0",
            (json_text({"invalidated": True}), ref),
        )
        store.audit(session, None, "withdrawn", ref=ref, deleted=remove)
        return {"id": ref, "withdrawn": True, "deleted": remove}

    def close(self, store, session, payload, config):
        turn = self._turn(store, session, payload)
        stop = payload.get("stop", "finished")
        valid_stops = ("finished", "aborted", "disabled", "shutdown", "budget_exhausted", "model_error")
        if stop not in valid_stops:
            raise RemError("BAD_REQUEST")
        usage = payload.get("usage", {})
        fields = {"model_requests", "tool_actions", "input_tokens", "output_tokens", "memory_input_bound", "wall_ms"}
        if not isinstance(usage, dict) or usage.keys() - fields:
            raise RemError("BAD_REQUEST")
        for value in usage.values():
            require_int(value, 0, 1_000_000_000)
        store.db.execute("UPDATE turns SET closed=1 WHERE session=? AND id=?", (session, turn))
        latest = store.db.execute(
            "SELECT MAX(id) AS value FROM observations WHERE session=? AND turn=?", (session, turn)
        ).fetchone()["value"]
        store.audit(session, turn, "task_closed", stop=stop, usage=usage)
        return {"last_event": evidence_id(latest) if latest is not None else None}

    @staticmethod
    def status(store, session, payload, config):
        return {"mode": config["mode"]}
