"""Observation-bound support. A proof needs one complete group of current premises."""
import json
import re

from .domain import RemError, digest, ref_number

SUPPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS rem_bases (
    observation INTEGER PRIMARY KEY REFERENCES rem_measurements(id),
    file_scope TEXT NOT NULL, verifier TEXT NOT NULL, group_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rem_premises (
    observation INTEGER NOT NULL REFERENCES rem_bases(observation),
    alternative INTEGER NOT NULL, probe TEXT NOT NULL, origin INTEGER,
    output_digest TEXT, PRIMARY KEY(observation, alternative, probe)
);
CREATE INDEX IF NOT EXISTS rem_reverse_premises ON rem_premises(probe, observation);
"""


def _name(value):
    return isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", value)


def _hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)


def environment(payload):
    scopes = payload.get("conditions", {})
    if not isinstance(scopes, dict) or len(scopes) > 12:
        raise RemError("BAD_SCOPE")
    for name, item in scopes.items():
        if (not _name(name) or not isinstance(item, dict) or set(item) - {"fresh"} != {"scope", "review"}
                or type(item.get("fresh", False)) is not bool
                or not _hash(item["scope"]) or type(item["review"]) is not bool):
            raise RemError("BAD_SCOPE")
    return scopes


def _premise(db, name, conditions, path, memo):
    binding = conditions.get(name)
    # A value that needs a fresh reading cannot serve as a durable premise in a later turn.
    if not binding or binding.get("fresh") or name in path:
        return None
    scope = binding["scope"]
    if binding["review"]:
        from .memory_review import reviewed_probe
        card = reviewed_probe(db, name, scope)
        if card["status"] == "approved":
            observation = ref_number("obs", card["observation"])
            if supported(db, observation, conditions, (*path, name), memo):
                return observation, digest(card["value"])
        return None
    row = db.execute("""SELECT v.value,v.evidence FROM rem_memory_current c
                        JOIN rem_memory_versions v ON v.id=c.id
                        WHERE c.probe=? AND c.scope=? AND c.memory_key='baseline' AND v.status='supported'
                        AND NOT EXISTS (SELECT 1 FROM rem_blocked_baseline b WHERE b.probe=c.probe AND b.scope=c.scope)""",
                     (name, scope)).fetchone()
    if row:
        for ref in reversed(json.loads(row["evidence"])):
            observation = ref_number("obs", ref)
            if supported(db, observation, conditions, (*path, name), memo):
                return observation, digest(json.loads(row["value"]))
    return None


def record_basis(db, source, basis, conditions):
    if (not isinstance(basis, dict) or set(basis) != {"file_scope", "verifier", "groups"}
            or not _hash(basis["file_scope"]) or not _hash(basis["verifier"])
            or not isinstance(basis["groups"], list) or len(basis["groups"]) > 4):
        raise RemError("BAD_SCOPE")
    observation = ref_number("obs", source["id"])
    db.execute("INSERT INTO rem_bases VALUES (?,?,?,?)",
               (observation, basis["file_scope"], basis["verifier"], len(basis["groups"])))
    for index, group in enumerate(basis["groups"]):
        if (not isinstance(group, list) or not 1 <= len(group) <= 4
                or any(not _name(name) or name == source["probe"] for name in group) or len(set(group)) != len(group)):
            raise RemError("BAD_SCOPE")
        for name in group:
            # An alternative unavailable at capture cannot retroactively justify this observation.
            current = _premise(db, name, conditions, (source["probe"],), {})
            db.execute("INSERT INTO rem_premises VALUES (?,?,?,?,?)",
                       (observation, index, name, *(current or (None, None))))


def supported(db, observation, conditions, path=(), memo=None):
    if memo is None:
        memo = {}
    if observation in memo:
        return memo[observation]
    rows = db.execute("SELECT * FROM rem_premises WHERE observation=? ORDER BY alternative", (observation,))
    groups = {}
    for row in rows:
        name = row["probe"]
        current = _premise(db, name, conditions, path, memo) if row["origin"] else None
        valid = bool(current and current[1] == row["output_digest"])
        groups.setdefault(row["alternative"], []).append(valid)
    result = not groups or any(all(items) for items in groups.values())
    memo[observation] = result
    return result


def support_detail(db, observation):
    row = db.execute("SELECT * FROM rem_bases WHERE observation=?", (observation,)).fetchone()
    if not row:
        return {}
    groups = [[] for _ in range(row["group_count"])]
    for premise in db.execute("SELECT * FROM rem_premises WHERE observation=?", (observation,)):
        groups[premise["alternative"]].append({"probe": premise["probe"],
            "observation": f"obs{premise['origin']}" if premise["origin"] else None})
    return {"basis": {"file_scope": row["file_scope"], "verifier": row["verifier"], "groups": groups}}
