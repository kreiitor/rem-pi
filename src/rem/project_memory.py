import json
import re

from .domain import RemError, digest, identifier, json_text, now, ref_number, require_memory_mode
from .episodes import get_episode, save_episode
from .memory_recall import PROBE_LIMIT, save_usage
from .memory_review import propose_probe, reviewed_probe
from .support import environment, record_basis, supported, support_detail

MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS rem_measurements (
    id INTEGER PRIMARY KEY, origin TEXT NOT NULL UNIQUE,
    episode TEXT NOT NULL, session TEXT NOT NULL,
    probe TEXT NOT NULL, scope TEXT NOT NULL, variant TEXT,
    body TEXT NOT NULL, recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS rem_measurements_by_scope ON rem_measurements(probe, scope, id);
CREATE TABLE IF NOT EXISTS rem_memory_versions (
    id INTEGER PRIMARY KEY, probe TEXT NOT NULL, scope TEXT NOT NULL,
    memory_key TEXT NOT NULL, revision INTEGER NOT NULL, kind TEXT NOT NULL,
    status TEXT NOT NULL, value TEXT NOT NULL, generation TEXT NOT NULL,
    evidence TEXT NOT NULL, reason TEXT NOT NULL, supersedes INTEGER,
    recorded_at TEXT NOT NULL, UNIQUE(probe, scope, memory_key, revision)
);
CREATE TABLE IF NOT EXISTS rem_memory_current (
    probe TEXT NOT NULL, scope TEXT NOT NULL, memory_key TEXT NOT NULL,
    id INTEGER NOT NULL REFERENCES rem_memory_versions(id),
    PRIMARY KEY(probe, scope, memory_key)
);
CREATE TABLE IF NOT EXISTS rem_capture_audit (
    id INTEGER PRIMARY KEY, episode TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS rem_capture_episode ON rem_capture_audit(episode, id);
CREATE TABLE IF NOT EXISTS rem_action_feedback (
    id INTEGER PRIMARY KEY, episode TEXT NOT NULL, memory_id INTEGER NOT NULL,
    call_id TEXT NOT NULL, body TEXT NOT NULL, UNIQUE(episode, memory_id, call_id)
);
CREATE INDEX IF NOT EXISTS rem_feedback_memory ON rem_action_feedback(memory_id, id);
CREATE TABLE IF NOT EXISTS rem_blocked_baseline (
    probe TEXT NOT NULL, scope TEXT NOT NULL, episode TEXT NOT NULL, call_id TEXT NOT NULL,
    PRIMARY KEY(probe, scope)
);
"""

NAME = re.compile(r"[a-z][a-z0-9_-]{0,39}")
SCOPE = re.compile(r"[0-9a-f]{64}")
SCALAR = re.compile(r"[a-zA-Z0-9_.-]{1,48}")
COMMAND = re.compile(r"[^\x00-\x1f\x7f]{1,300}")
REJECTED = {"tool_error", "invalid_output", "scope_changed", "source_mismatch", "intervention_precedes_baseline",
            "ambiguous_measurement"}


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _scalar(value):
    return type(value) is bool or (type(value) is int and abs(value) <= 2**53 - 1) or _matches(SCALAR, value)


def _ref(prefix, number):
    return f"{prefix}{number}"


def _source_record(row):
    return {
        "id": _ref("obs", row["id"]), "episode": row["episode"], "session_id": row["session"],
        "probe": row["probe"], "scope": row["scope"], "variant": row["variant"],
        **json.loads(row["body"]), "recorded_at": row["recorded_at"],
    }


def _version(row):
    return {
        "id": _ref("mem", row["id"]), "probe": row["probe"], "scope": row["scope"],
        "key": row["memory_key"], "revision": row["revision"], "kind": row["kind"],
        "status": row["status"], "value": json.loads(row["value"]), "generation": row["generation"],
        "evidence": json.loads(row["evidence"]), "reason": row["reason"],
        "supersedes": _ref("mem", row["supersedes"]) if row["supersedes"] else None,
        "recorded_at": row["recorded_at"],
    }


def _head(db, probe, scope, key):
    return db.execute(
        """SELECT v.* FROM rem_memory_current c JOIN rem_memory_versions v ON c.id=v.id
           WHERE c.probe=? AND c.scope=? AND c.memory_key=?""", (probe, scope, key),
    ).fetchone()


def _revise(db, source, key, kind, status, value, evidence, reason, generation="new"):
    probe, scope = source["probe"], source["scope"]
    current = _head(db, probe, scope, key)
    if current and current["status"] == "withdrawn":
        # Withdrawal is sticky until the project explicitly defines a new scope.
        return None
    revision = current["revision"] + 1 if current else 1
    inserted = db.execute(
        """INSERT INTO rem_memory_versions
           (probe,scope,memory_key,revision,kind,status,value,generation,evidence,reason,supersedes,recorded_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (probe, scope, key, revision, kind, status, json_text(value), generation,
         json_text(evidence), reason, current["id"] if current else None, now()),
    )
    db.execute(
        """INSERT INTO rem_memory_current VALUES (?,?,?,?)
           ON CONFLICT(probe,scope,memory_key) DO UPDATE SET id=excluded.id""",
        (probe, scope, key, inserted.lastrowid),
    )
    return {"id": _ref("mem", inserted.lastrowid), "kind": kind, "status": status, "reason": reason}


def _with_observation(db, source, key, kind, value):
    current = _head(db, source["probe"], source["scope"], key)
    ref = source["id"]
    if not current:
        return _revise(db, source, key, kind, "supported", value, [ref], "first_direct_measurement")
    if current["status"] in ("withdrawn", "conflicted"):
        return None
    evidence = json.loads(current["evidence"])
    if not any(supported(db, ref_number("obs", old), source.get("conditions", {})) for old in evidence):
        return _revise(db, source, key, kind, "supported", value, [ref], "premises_revalidated")
    if current["value"] != json_text(value):
        return _revise(db, source, key, kind, "conflicted", None, [*evidence, ref],
                       "incompatible_observations_in_same_scope")
    if current["generation"] == "corroborated":
        return None
    first = db.execute("SELECT session FROM rem_measurements WHERE id=?", (ref_number("obs", evidence[0]),)).fetchone()
    if first["session"] == source["session_id"]:
        return None
    return _revise(db, source, key, kind, "supported", value, [*evidence, ref],
                   "repeated_in_another_session", "corroborated")


def _learn(db, source):
    probe, scope, variant = source["probe"], source["scope"], source["variant"]
    ref = source["id"]
    changes = []
    if variant is None:
        change = _with_observation(db, source, "baseline", "belief", source["observed"])
        if change:
            changes.append(change)
        # A bare baseline result only resolves the paired question if the belief is usable.
        belief = _head(db, probe, scope, "baseline")
        if belief["status"] == "supported":
            for key, kind in (("question", "uncertainty"), ("check", "intention")):
                current = _head(db, probe, scope, key)
                if current and current["status"] == "open":
                    changes.append(_revise(db, source, key, kind, "resolved", source["observed"],
                                           [*json.loads(current["evidence"]), ref], "baseline_observed"))
        elif belief["status"] == "conflicted" and change:
            for key, kind in (("question", "uncertainty"), ("check", "intention")):
                changes.append(_revise(db, source, key, kind, "review", None, json.loads(belief["evidence"]),
                                       "scope_missing_a_relevant_condition"))
        return [item for item in changes if item]

    key = "skill-" + variant
    current = _head(db, probe, scope, key)
    if json_text(source["observed"]) == json_text(source["expected"]):
        changes.append(_with_observation(db, source, key, "skill", source["observed"]))
    elif current and current["status"] == "supported":
        changes.append(_revise(db, source, key, "skill", "conflicted", None,
                               [*json.loads(current["evidence"]), ref], "variant_no_longer_matches_expectation"))

    if not _head(db, probe, scope, "baseline"):
        for key, kind in (("question", "uncertainty"), ("check", "intention")):
            if not _head(db, probe, scope, key):
                changes.append(_revise(db, source, key, kind, "open", None, [ref],
                                       "variant_does_not_measure_baseline"))
    return [item for item in changes if item]


def capture_memory(store, session, payload, config):
    required = {"token", "entries", "tool_steps", "measurements", "rejections"}
    if set(payload) - {"context", "conditions"} not in (required, required | {"turn_id", "feedback"},
                            required | {"turn_id", "feedback", "general_usage"}):
        raise RemError("BAD_REQUEST")
    db = store.db
    conditions = environment(payload)
    episode = save_episode(db, session, {key: payload[key] for key in ("token", "entries", "tool_steps", "context") if key in payload})
    episode_id = episode["id"]
    steps = {step["call_id"]: step for step in payload["tool_steps"]}
    entries = {entry["entry_id"]: entry for entry in payload["entries"]}
    measurements = payload["measurements"]
    rejections = payload["rejections"]
    if not isinstance(measurements, list) or not isinstance(rejections, list) or len(measurements) + len(rejections) > 40:
        raise RemError("BAD_REQUEST")
    decisions = []
    seen = set()

    def matching(step, item):
        return (step and step["tool_name"] == "bash" and step["call"] is not None and step["result"] is not None
                and step["call"]["entry_id"] == item["call_entry_id"]
                and step["result"]["entry_id"] == item["result_entry_id"])

    for item in measurements:
        fields = {"call_id", "call_entry_id", "result_entry_id", "probe", "scope", "variant",
                  "command", "observed", "expected"}
        if (not isinstance(item, dict) or set(item) - {"basis"} not in (fields, fields | {"review"})
                or not isinstance(item["call_id"], str) or type(item.get("review", False)) is not bool):
            raise RemError("BAD_REQUEST")
        call = item["call_id"]
        step = steps.get(call)
        if (not matching(step, item) or step["result"]["is_error"] or call in seen
                or not _matches(NAME, item["probe"]) or not _matches(SCOPE, item["scope"])
                or not _matches(COMMAND, item["command"]) or not _scalar(item["observed"])):
            raise RemError("BAD_REQUEST")
        if item["variant"] is None:
            if item["expected"] is not None:
                raise RemError("BAD_REQUEST")
        elif item.get("review"):
            raise RemError("BAD_REQUEST")
        elif not _matches(NAME, item["variant"]) or not _scalar(item["expected"]):
            raise RemError("BAD_REQUEST")
        seen.add(call)

    # Walk in source order. A copied fork with the same entry, timestamp and call has the same origin.
    order = {entry_id: index for index, entry_id in enumerate(entries)}
    for item in sorted(measurements, key=lambda value: order[value["result_entry_id"]]):
        call_entry = entries[item["call_entry_id"]]
        result_entry = entries[item["result_entry_id"]]
        if item.get("review") and any(
            step["call_id"] != item["call_id"] and (not step["call"] or order[step["call"]["entry_id"]] <= order[item["result_entry_id"]])
            for step in steps.values()
        ):
            raise RemError("BAD_SCOPE")
        origin = digest([item["call_id"], call_entry["entry_id"], call_entry["timestamp"],
                         result_entry["entry_id"], result_entry["timestamp"]])
        body = {key: item[key] for key in ("call_id", "call_entry_id", "result_entry_id", "command",
                                          "observed", "expected")}
        body["call_role"] = "assistant"
        body["result_role"] = "toolResult"
        insert = db.execute(
            """INSERT INTO rem_measurements(origin,episode,session,probe,scope,variant,body,recorded_at)
               VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(origin) DO NOTHING""",
            (origin, episode_id, session, item["probe"], item["scope"], item["variant"], json_text(body), now()),
        )
        if not insert.rowcount:
            decisions.append({"call_id": item["call_id"], "reason": "duplicate_origin"})
            continue
        record = db.execute("SELECT * FROM rem_measurements WHERE id=?", (insert.lastrowid,)).fetchone()
        source = _source_record(record)
        if "basis" in item:
            record_basis(db, source, item["basis"], conditions)
            if not supported(db, record["id"], conditions):
                decisions.append({"call_id": item["call_id"], "observation": source["id"], "reason": "missing_support"})
                continue
            source["conditions"] = conditions
        if item.get("review"):
            review = propose_probe(store, session, source, config)
            decisions.append({"call_id": item["call_id"], "observation": source["id"], "phase": "review", **review})
            continue
        if source["variant"] is None:
            db.execute("DELETE FROM rem_blocked_baseline WHERE probe=? AND scope=?", (source["probe"], source["scope"]))
        changes = _learn(db, source)
        reason = "changed_memory" if changes else "no_revision"
        if source["variant"] is not None and json_text(source["observed"]) != json_text(source["expected"]):
            reason = "variant_expectation_not_met"
        decisions.append({"call_id": item["call_id"], "observation": source["id"],
                          "phase": "baseline" if source["variant"] is None else "variant",
                          "reason": reason, "changes": changes})

    for item in rejections:
        if (not isinstance(item, dict) or set(item) != {"call_id", "call_entry_id", "result_entry_id", "reason"}
                or not isinstance(item["call_id"], str) or item["call_id"] in seen
                or not isinstance(item["reason"], str) or item["reason"] not in REJECTED
                or not matching(steps.get(item["call_id"]), item)):
            raise RemError("BAD_REQUEST")
        seen.add(item["call_id"])
        decisions.append({"call_id": item["call_id"], "reason": item["reason"]})
    for decision in decisions:
        if episode["created"] or "observation" in decision:
            db.execute("INSERT INTO rem_capture_audit(episode,detail) VALUES (?,?)", (episode_id, json_text(decision)))
    if "feedback" in payload:
        _record_feedback(store, session, episode_id, payload, steps, entries, decisions)
    if "general_usage" in payload:
        save_usage(store, session, episode_id, payload, config)
    return {**episode, "decisions": decisions}


def _record_feedback(store, session, episode_id, payload, steps, entries, decisions):
    db = store.db
    turn = identifier(payload["turn_id"])
    feedback = payload["feedback"]
    if not isinstance(feedback, list) or len(feedback) > 32:
        raise RemError("BAD_REQUEST")
    if not feedback:
        return
    # Each version must have been injected in this run before the matching action.
    delivered = {
        ref for row in db.execute(
            "SELECT detail FROM audit WHERE session=? AND turn=? AND event='memory_context_delivered'",
            (session, turn),
        ) for ref in json.loads(row["detail"])["refs"]
    }
    by_call = {item["call_id"]: item for item in decisions}
    measured = {item["call_id"]: item for item in payload["measurements"]}
    order = {entry_id: index for index, entry_id in enumerate(entries)}
    for item in feedback:
        if not isinstance(item, dict) or set(item) != {"ref", "probe", "scope", "variant", "call_id", "acceptance"}:
            raise RemError("BAD_REQUEST")
        ref, call_id = item["ref"], item["call_id"]
        memory_id = ref_number("mem", ref)
        if not isinstance(call_id, str) or ref not in delivered:
            raise RemError("BAD_REQUEST")
        version = db.execute("SELECT * FROM rem_memory_versions WHERE id=?", (memory_id,)).fetchone()
        step, decision = steps.get(call_id), by_call.get(call_id)
        if (not version or not step or not step["call"] or not step["result"] or not decision
                or step["tool_name"] != "bash" or item["probe"] != version["probe"] or item["scope"] != version["scope"]):
            raise RemError("BAD_REQUEST")
        if item["variant"] is None:
            if (version["kind"], version["status"]) not in {("belief", "supported"), ("intention", "open")}:
                raise RemError("BAD_REQUEST")
        elif (not _matches(NAME, item["variant"]) or version["kind"] != "skill" or version["status"] != "supported"
              or version["memory_key"] != "skill-" + item["variant"]):
            raise RemError("BAD_REQUEST")
        measurement = measured.get(call_id)
        if measurement and any(measurement[key] != item[key] for key in ("probe", "scope", "variant")):
            raise RemError("BAD_REQUEST")
        acceptance = item["acceptance"]
        if acceptance is not None and decision["reason"] == "duplicate_origin":
            acceptance = None
        elif acceptance is not None:
            acceptance = _acceptance_record(acceptance, step, steps, order, measurement, decision)
        detail = {"ref": ref, "turn_id": turn, "relation": "action_match", "call_id": call_id,
                  "call_entry_id": step["call"]["entry_id"], "result_entry_id": step["result"]["entry_id"],
                  "observation": decision.get("observation"), "outcome": decision["reason"], "acceptance": acceptance}
        inserted = db.execute(
            "INSERT OR IGNORE INTO rem_action_feedback(episode,memory_id,call_id,body) VALUES (?,?,?,?)",
            (episode_id, memory_id, call_id, json_text(detail)),
        )
        if (inserted.rowcount and item["variant"] is None and decision["reason"] == "intervention_precedes_baseline"
                and not any(other["probe"] == item["probe"] and other["scope"] == item["scope"]
                            and other["variant"] is None for other in measured.values())):
            db.execute(
                """INSERT INTO rem_blocked_baseline VALUES (?,?,?,?) ON CONFLICT(probe,scope)
                   DO UPDATE SET episode=excluded.episode,call_id=excluded.call_id""",
                (item["probe"], item["scope"], episode_id, call_id),
            )


def _acceptance_record(acceptance, step, steps, order, measurement, decision):
    if (not measurement or measurement["variant"] is None or not decision.get("observation")
            or not isinstance(acceptance, dict) or set(acceptance) != {"call_id", "artifact", "before", "after", "status"}
            or not isinstance(acceptance["call_id"], str) or not _matches(re.compile(r"[a-zA-Z0-9_./ -]{1,160}"), acceptance["artifact"])
            or not _matches(SCOPE, acceptance["after"]) or acceptance["after"] == acceptance["before"]
            or (acceptance["before"] is not None and not _matches(SCOPE, acceptance["before"]))
            or acceptance["status"] not in ("passed", "failed")):
        raise RemError("BAD_REQUEST")
    check = steps.get(acceptance["call_id"])
    if (not check or check["tool_name"] != "bash" or not check["call"] or not check["result"]
            or check["result"]["is_error"] or order[check["call"]["entry_id"]] <= order[step["result"]["entry_id"]]):
        raise RemError("BAD_REQUEST")
    return {**acceptance, "call_entry_id": check["call"]["entry_id"], "result_entry_id": check["result"]["entry_id"]}


def recall_memory(store, session, payload, config):
    require_memory_mode(config)
    conditions = environment(payload)
    query = payload.get("probes")
    if not isinstance(query, list) or len(query) > PROBE_LIMIT:
        raise RemError("BAD_REQUEST")
    groups = []
    for candidate in query:
        if (not isinstance(candidate, dict) or not {"id", "scope"} <= set(candidate) <= {"id", "scope", "decision", "review", "verifier"}
                or "verifier" in candidate and not _matches(SCOPE, candidate["verifier"])
                or type(candidate.get("review", False)) is not bool
                or type(candidate.get("decision", False)) is not bool
                or not _matches(NAME, candidate["id"]) or not _matches(SCOPE, candidate["scope"])):
            raise RemError("BAD_REQUEST")
        probe, scope = candidate["id"], candidate["scope"]
        method = {}
        if candidate.get("verifier"):
            prior = store.db.execute("""SELECT b.verifier FROM rem_measurements m
                LEFT JOIN rem_bases b ON b.observation=m.id WHERE m.probe=? AND m.variant IS NULL
                ORDER BY m.id DESC LIMIT 1""", (probe,)).fetchone()
            if prior:
                method = {"verifier_current": candidate["verifier"] == prior["verifier"]}
        if candidate.get("review"):
            review = reviewed_probe(store.db, probe, scope)
            if review.get("observation") and not supported(store.db, ref_number("obs", review["observation"]), conditions):
                review = {"status": "missing_support"}
            groups.append({"probe": probe, "scope": scope, "review": review, **method})
            continue
        current = store.db.execute(
            """SELECT v.* FROM rem_memory_current c JOIN rem_memory_versions v ON c.id=v.id
               WHERE c.probe=? AND c.scope=? AND v.status IN ('open','supported','conflicted','review')
               ORDER BY CASE v.kind WHEN 'belief' THEN 0 WHEN 'uncertainty' THEN 1
               WHEN 'intention' THEN 2 ELSE 3 END, v.id DESC LIMIT 5""",
            (probe, scope),
        ).fetchall()
        historical = None
        if not _head(store.db, probe, scope, "baseline"):
            row = store.db.execute(
                """SELECT v.id FROM rem_memory_current c JOIN rem_memory_versions v ON c.id=v.id
                   WHERE c.probe=? AND c.scope<>? AND v.status IN ('open','supported','conflicted','review')
                   ORDER BY v.id DESC LIMIT 1""", (probe, scope),
            ).fetchone()
            historical = _ref("mem", row["id"]) if row else None
        if current or historical:
            blocked = None
            if candidate.get("decision"):
                blocked = store.db.execute(
                    "SELECT episode FROM rem_blocked_baseline WHERE probe=? AND scope=?", (probe, scope),
                ).fetchone()
            cards, invalid = [], []
            for row in current:
                card = _version(row)
                if card["status"] == "supported":
                    card["evidence"] = [ref for ref in card["evidence"] if supported(store.db, ref_number("obs", ref), conditions)]
                    if not card["evidence"]:
                        invalid.append(card["id"])
                        continue
                cards.append(card)
            groups.append({"probe": probe, "scope": scope, "cards": cards, **method,
                           "historical": historical, "blocked": dict(blocked) if blocked else None,
                           **({"unsupported": invalid} if invalid else {})})
    return {"groups": groups}


def inspect_memory(store, session, payload, config):
    ref = payload.get("id")
    if isinstance(ref, str) and ref.startswith("obs"):
        row = store.db.execute("SELECT * FROM rem_measurements WHERE id=?", (ref_number("obs", ref),)).fetchone()
        if row:
            return {**_source_record(row), **support_detail(store.db, row["id"])}
    elif isinstance(ref, str) and ref.startswith("ep"):
        episode = get_episode(store.db, {"token": payload["token"], "id": ref})
        changes = store.db.execute(
            "SELECT detail FROM rem_capture_audit WHERE episode=? ORDER BY id LIMIT 40", (ref,),
        ).fetchall()
        feedback = store.db.execute("SELECT body FROM rem_action_feedback WHERE episode=? ORDER BY id LIMIT 32", (ref,))
        return {"id": ref, "session_id": episode["session_id"], "decisions": [json.loads(row["detail"]) for row in changes],
                "feedback": [json.loads(row["body"]) for row in feedback]}
    else:
        row = store.db.execute("SELECT * FROM rem_memory_versions WHERE id=?", (ref_number("mem", ref),)).fetchone()
        if row:
            feedback = store.db.execute(
                "SELECT episode,body FROM rem_action_feedback WHERE memory_id=? ORDER BY id DESC LIMIT 12", (row["id"],),
            )
            return {**_version(row), "recent_feedback": [{"episode": item["episode"], **json.loads(item["body"])} for item in feedback]}
    raise RemError("BAD_SCOPE")


def withdraw_memory(store, session, payload, config):
    ref = payload.get("id")
    row = store.db.execute("SELECT * FROM rem_memory_versions WHERE id=?", (ref_number("mem", ref),)).fetchone()
    if row is None:
        raise RemError("BAD_SCOPE")
    current = _head(store.db, row["probe"], row["scope"], row["memory_key"])
    if current["id"] != row["id"]:
        raise RemError("STALE_REVISION")
    if current["status"] == "withdrawn":
        return {"id": ref, "status": "withdrawn"}
    return _revise(store.db, row, row["memory_key"], row["kind"], "withdrawn", None,
                   json.loads(row["evidence"]), "manual_withdrawal")


def record_memory_delivery(store, session, payload, config):
    require_memory_mode(config)
    turn = identifier(payload.get("turn_id"))
    refs = payload.get("refs")
    if not isinstance(refs, list) or not 1 <= len(refs) <= 24:
        raise RemError("BAD_REQUEST")
    conditions = environment(payload)
    for ref in refs:
        row = store.db.execute("""SELECT v.* FROM rem_memory_current c JOIN rem_memory_versions v ON v.id=c.id
                                  WHERE v.id=? AND v.status<>'withdrawn'""", (ref_number("mem", ref),)).fetchone()
        if not row:
            raise RemError("STALE_REVISION")
        if row["status"] == "supported" and conditions.get(row["probe"], {}).get("scope") == row["scope"]:
            if not any(supported(store.db, ref_number("obs", item), conditions) for item in json.loads(row["evidence"])):
                raise RemError("STALE_REVISION")
    store.audit(session, turn, "memory_context_delivered", refs=refs)
    return {"recorded": True}
