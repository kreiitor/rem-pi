"""Draft, publish and restore versioned project cards in one database transaction."""
import json
import re

from .domain import RemError, digest, identifier, json_text, now, ref_number, require_memory_mode
from .episodes import get_episode
from .support import environment, supported
from .memory_evidence import (
    observation_tool, parse_reading, replace_reading, require_fresh_sources, review_evidence, revision_history,
)
from .retrieval import ROUTE_LIMIT as RELEVANCE_POOL_LIMIT, terms as _terms

GENERAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS rem_general_cards (
    id INTEGER PRIMARY KEY,
    head INTEGER
);
CREATE TABLE IF NOT EXISTS rem_general_drafts (
    id INTEGER PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
    episode TEXT NOT NULL, body TEXT NOT NULL, model TEXT NOT NULL,
    replaces INTEGER, state TEXT NOT NULL DEFAULT 'pending',
    published INTEGER, created_at TEXT NOT NULL, reviewed_at TEXT
);
CREATE TABLE IF NOT EXISTS rem_general_versions (
    id INTEGER PRIMARY KEY, card INTEGER NOT NULL, revision INTEGER NOT NULL,
    draft INTEGER NOT NULL, supersedes INTEGER, status TEXT NOT NULL,
    recorded_at TEXT NOT NULL, UNIQUE(card, revision)
);
CREATE TABLE IF NOT EXISTS rem_general_restorations (
    version INTEGER PRIMARY KEY, restored_from INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS rem_general_delivery (
    session TEXT NOT NULL, turn TEXT NOT NULL, version INTEGER NOT NULL, after_entry TEXT NOT NULL,
    PRIMARY KEY(session, turn, version)
);
CREATE TABLE IF NOT EXISTS rem_general_usage (
    card INTEGER NOT NULL, sequence INTEGER NOT NULL, version INTEGER NOT NULL,
    episode TEXT NOT NULL, body TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY(card, sequence), UNIQUE(version, episode)
);
CREATE INDEX IF NOT EXISTS rem_general_usage_version ON rem_general_usage(version, sequence);
CREATE INDEX IF NOT EXISTS rem_general_usage_episode ON rem_general_usage(episode);
CREATE INDEX IF NOT EXISTS rem_general_draft_replacements ON rem_general_drafts(replaces, state);
CREATE TABLE IF NOT EXISTS rem_reading_reviews (
    version INTEGER PRIMARY KEY, sequence INTEGER NOT NULL, pending INTEGER UNIQUE
);
CREATE TABLE IF NOT EXISTS rem_probe_reviews (
    probe TEXT PRIMARY KEY, card INTEGER UNIQUE, pending INTEGER UNIQUE,
    latest INTEGER NOT NULL REFERENCES rem_measurements(id)
);
"""

KINDS = {"belief", "skill", "intention", "uncertainty"}
EPISODE_ONLY = {"repository", "state", "one_off", "unquoted_intent"}
# These Pi tools can show what is in the checkout, but cannot demonstrate a working procedure.
PI_FILE_TOOLS = {"read", "grep", "find", "ls"}
MAX_INHERITED_TERMS = 24
DECISION_LIMIT = 240


def index_pending_readings(db):
    # Some prior builds wrote comparison drafts before tracking the review sequence.
    pending = db.execute("""SELECT d.id,d.body,d.replaces,u.sequence FROM rem_general_drafts d
                            JOIN rem_general_usage u ON u.episode=d.episode AND u.version=d.replaces
                            JOIN rem_general_cards c ON c.head=d.replaces
                            LEFT JOIN rem_reading_reviews r ON r.version=d.replaces
                            WHERE d.state='pending' AND d.model='rem-local' AND r.version IS NULL
                            ORDER BY u.sequence DESC""")
    for draft in pending.fetchall():
        if json.loads(draft["body"]).get("origin", {}).get("method") in ("reading_change", "question_answer"):
            db.execute("INSERT OR IGNORE INTO rem_reading_reviews(version,sequence,pending) VALUES (?,?,?)",
                       (draft["replaces"], draft["sequence"], draft["id"]))


def short_text(value, limit):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise RemError("INVALID_CANDIDATE")
    return value.strip()


def get_version(db, ref):
    row = db.execute(
        """SELECT v.*, c.head, d.episode, d.body, r.restored_from FROM rem_general_versions v
           JOIN rem_general_cards c ON c.id=v.card
           JOIN rem_general_drafts d ON d.id=v.draft
           LEFT JOIN rem_general_restorations r ON r.version=v.id WHERE v.id=?""",
        (ref_number("gm", ref),),
    ).fetchone()
    if not row:
        raise RemError("BAD_SCOPE")
    return row


def active_version(db, ref):
    row = get_version(db, ref)
    if row["head"] != row["id"] or row["status"] != "approved":
        raise RemError("STALE_REVISION")
    return row


def skill_supported(db, body):
    origin = body.get("origin", {})
    if origin.get("method") != "dream_skill":
        return True
    for ref in origin["versions"]:
        row = get_version(db, ref)
        if row["head"] != row["id"] or row["status"] != "approved" or db.execute(
            "SELECT 1 FROM rem_general_drafts WHERE replaces=? AND state='pending'", (row["id"],)
        ).fetchone():
            return False
    return True


def card_record(row):
    return {
        "id": f"gm{row['id']}", "card": f"card{row['card']}",
        "revision": row["revision"], "status": row["status"],
        "supersedes": f"gm{row['supersedes']}" if row["supersedes"] else None,
        "episode": row["episode"], **json.loads(row["body"]),
    }


def _review_context(db, row, episode):
    body = json.loads(row["body"])
    fields = ("kind", "decision", "statement", "scope", "verify", "terms", "context", "failure_entries", "unknown")
    previous = None
    if row["replaces"]:
        old = get_version(db, f"gm{row['replaces']}")
        old_body = json.loads(old["body"])
        old_episode = get_episode(db, {"token": None, "id": old["episode"]})
        previous = {key: old_body[key] for key in fields if key in old_body}
        previous.update(episode=old_episode["id"], session_id=old_episode["session_id"],
                        **review_evidence(old_episode, old_body))
    return {
        "previous": previous,
        "changed": [key for key in fields if previous and previous.get(key) != body.get(key)],
        **review_evidence(episode, body),
        "review": "What would this change next time? Check the original evidence, scope, exceptions and verification order before approving.",
    }


def probe_binding(source):
    return {"id": source["probe"], "scope": source["scope"], "value": source["observed"]}


def reviewed_head(db, probe):
    return db.execute(
        """SELECT c.head, r.pending, r.latest FROM rem_probe_reviews r
           LEFT JOIN rem_general_cards c ON c.id=r.card WHERE r.probe=?""", (probe,)
    ).fetchone()


def _retention_reason(candidate):
    """Return a short reason for leaving this item in the episode only."""
    route = candidate.get("retention")
    if isinstance(route, str) and route in EPISODE_ONLY:
        return route
    if route != "experience":
        return "missing_retention"
    if not candidate.get("decision"):
        return "missing_decision"
    if not isinstance(candidate.get("kind"), str) or candidate["kind"] not in KINDS:
        return "invalid_kind"
    decision = short_text(candidate["decision"], DECISION_LIMIT).casefold()
    if any(isinstance(candidate.get(key), str) and decision == candidate[key].strip().casefold()
           for key in ("statement", "verify")):
        return "missing_decision"
    return None


def _check_revision_kind(previous, kind):
    if previous and previous["kind"] != kind and {previous["kind"], kind} != {"belief", "uncertainty"}:
        raise RemError("REVISION_KIND_MISMATCH")


def open_question(store, session, payload, config):
    """The user supplies the question. The episode supplies context, never an answer."""
    require_memory_mode(config)
    episode = get_episode(store.db, {"token": payload["token"], "id": payload.get("episode")})
    subject = short_text(payload.get("subject"), 40)
    check = short_text(payload.get("check"), 500)
    origin = {"actor": "user", "method": "question", "session_id": session}
    if check.startswith("@"):
        tool = check[1:]
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{0,79}", tool) or tool.startswith("rem_") or tool in PI_FILE_TOOLS:
            raise RemError("INVALID_VERIFIER")
        origin["tool"] = tool
        check = f"If permitted, call `{tool}` with no arguments before other actions. Check for pre-existing overrides."
    candidate = {
        "retention": "experience", "kind": "uncertainty", "statement": "Unresolved: " + subject,
        "decision": payload.get("decision"), "scope": "When revisiting " + subject,
        "verify": check, "terms": [subject], "entries": [episode["entries"][0]["entry_id"]],
    }
    return save_drafts(store, session, {"token": payload["token"], "episode": episode["id"], "model": "manual",
                       "candidates": [candidate]}, config, question=origin)


def save_drafts(store, session, payload, config, *, comparison=False, probe_source=None, consolidation=None, question=None):
    require_memory_mode(config)
    db = store.db
    episode = get_episode(db, {"token": payload["token"], "id": payload.get("episode")})
    if episode["session_id"] != session and consolidation is None:
        raise RemError("RESUME_SOURCE_SESSION")
    roles = {entry["entry_id"]: entry["role"] for entry in episode["entries"]}
    private_results = {step["result"]["entry_id"] for step in episode["tool_steps"]
                       if step["result"] and step["tool_name"] in ("rem_propose_memory", "rem_checkpoint")}
    proposal = payload.get("proposal_call")
    if proposal is not None:
        if payload.get("model") != "pi-agent":
            raise RemError("INVALID_PROPOSAL_SOURCE")
        order = {entry_id: index for index, entry_id in enumerate(roles)}
        step = next((step for step in episode["tool_steps"] if step["call_id"] == proposal), None)
        if not step or step["tool_name"] != "rem_propose_memory" or not step["call"] or not step["result"] or step["result"]["is_error"]:
            raise RemError("INVALID_PROPOSAL_SOURCE")
        call_entry = step["call"]["entry_id"]
        evidence = {
            item["result"]["entry_id"] for item in episode["tool_steps"]
            if item["call"] and item["result"] and not item["result"]["is_error"]
            and item["result"]["entry_id"] not in private_results
            and order[item["result"]["entry_id"]] < order[call_entry]
        }
        origin = {"actor": "assistant", "method": "tool_proposal", "session_id": session,
                  "call_entry_id": call_entry, "result_entry_id": step["result"]["entry_id"]}
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or len(candidates) > 4:
        raise RemError("INVALID_CANDIDATE")
    if proposal is not None and len(candidates) != 1:
        raise RemError("INVALID_CANDIDATE")
    model = short_text(payload.get("model"), 100)
    replaces = payload.get("replaces")
    previous = None if replaces is None else active_version(db, replaces)
    previous_body = json.loads(previous["body"]) if previous is not None else None
    if previous_body and previous_body.get("probe") and not probe_source:
        raise RemError("PROBE_MEASUREMENT_REQUIRED")
    if previous_body and previous_body.get("origin", {}).get("tool") and not comparison:
        raise RemError("QUESTION_MEASUREMENT_REQUIRED")
    if previous_body and not probe_source and previous_body.get("context", {}) != episode.get("context", {}):
        raise RemError("DIFFERENT_CONTEXT")
    history = revision_history(db, previous["card"]) if previous else (set(), set())
    generated_locally = bool(probe_source or consolidation or comparison)
    drafts, skipped = [], []
    for index, candidate in enumerate(candidates):
        if not isinstance(candidate, dict):
            raise RemError("INVALID_CANDIDATE")
        if not generated_locally:
            reason = _retention_reason(candidate)
            if reason:
                skipped.append({"index": index, "reason": reason})
                continue
        if set(candidate) - {"failure_entries", "unknown", "retention", "decision"} != {
            "kind", "statement", "scope", "verify", "terms", "entries"
        }:
            raise RemError("INVALID_CANDIDATE")
        kind, terms, refs = candidate["kind"], candidate["terms"], candidate["entries"]
        if not isinstance(kind, str) or kind not in KINDS:
            raise RemError("INVALID_CANDIDATE")
        _check_revision_kind(previous_body, kind)
        if not isinstance(terms, list) or not 1 <= len(terms) <= 6:
            raise RemError("INVALID_CANDIDATE")
        terms = list(dict.fromkeys(short_text(term, 40) for term in terms))
        if any(not _terms(term) for term in terms):
            raise RemError("INVALID_CANDIDATE")
        if (not isinstance(refs, list) or not 1 <= len(refs) <= 6
                or any(not isinstance(ref, str) or ref not in roles or ref in private_results for ref in refs)
                or len(set(refs)) != len(refs) or all(roles[ref] == "assistant" for ref in refs)):
            raise RemError("INVALID_EVIDENCE_REFERENCE")
        if proposal is not None and (
            not set(refs) <= evidence | ({episode["entries"][0]["entry_id"]} if kind in ("intention", "uncertainty") else set())
            or kind in ("belief", "skill") and not set(refs) & evidence
        ):
            raise RemError("INVALID_PROPOSAL_SOURCE")
        tools = require_fresh_sources(episode, history, refs, kind, call_entry if proposal is not None else None)
        if kind == "intention":
            user = episode["entries"][0]
            if user["entry_id"] not in refs or (user["entry_id"], user["timestamp"]) in history[1]:
                raise RemError("USER_INTENT_REQUIRED")
        if not generated_locally and kind in ("belief", "skill") and tools <= PI_FILE_TOOLS:
            skipped.append({"index": index, "reason": "repository"})
            continue
        if previous and drafts:
            raise RemError("REVISION_TOO_MANY_CANDIDATES")
        body = {
            "kind": kind, "statement": short_text(candidate["statement"], 280),
            "scope": short_text(candidate["scope"], 240),
            "verify": short_text(candidate["verify"], 500), "terms": terms,
            "sources": [{"entry_id": ref, "role": roles[ref]} for ref in roles if ref in refs],
        }
        if "decision" in candidate:
            body["decision"] = short_text(candidate["decision"], DECISION_LIMIT)
        if episode.get("context") and not probe_source:
            body["context"] = episode["context"]
        failures = candidate.get("failure_entries", [])
        if (not isinstance(failures, list) or len(failures) > 3 or not all(isinstance(v, str) for v in failures)
                or len(set(failures)) != len(failures)):
            raise RemError("INVALID_EVIDENCE_REFERENCE")
        if failures:
            errors = {step["result"]["entry_id"] for step in episode["tool_steps"]
                      if step["call"] and step["result"] and step["result"]["is_error"]
                      and (proposal is None or order[step["result"]["entry_id"]] < order[call_entry])}
            if not set(failures) <= errors - private_results or set(failures) & set(refs):
                raise RemError("INVALID_EVIDENCE_REFERENCE")
            body["failure_entries"] = failures
        if "unknown" in candidate:
            body["unknown"] = short_text(candidate["unknown"], 160)
        if previous_body is not None:
            inherited = dict.fromkeys(previous_body["terms"] + previous_body.get("previous_terms", []))
            body["previous_terms"] = [term for term in inherited if term not in terms][:MAX_INHERITED_TERMS]
        reading = parse_reading(episode, payload.get("reading"))
        if (reading and kind == "belief" and payload["reading"]["entry"] in refs
                and observation_tool(db, {**body, "episode": episode["id"]}, {episode["id"]: episode}) == reading["tool"]
                and replace_reading(body, reading["value"], reading["value"])):
            body["reading"] = reading
        if comparison:
            if "reading" not in body:
                return {"episode": episode["id"], "drafts": []}
            method = "question_answer" if previous_body["kind"] == "uncertainty" else "reading_change"
            body["origin"] = {"actor": "rem", "method": method, "session_id": session,
                              "result_entry_id": payload["reading"]["entry"]}
        if probe_source:
            body["probe"] = probe_binding(probe_source)
            body["origin"] = {"actor": "rem", "method": "probe_measurement", "session_id": session,
                              "observation": probe_source["id"], "result_entry_id": probe_source["result_entry_id"]}
        if consolidation:
            body["origin"] = consolidation
        if question:
            body["origin"] = question
        # Identical proposals from the same episode are one candidate even if generated twice.
        identity = [episode["id"], replaces, body]
        if proposal is not None:
            fingerprint = digest([*identity, "tool_proposal"])
            body = {**body, "origin": origin}
        else:
            fingerprint = digest(identity)
        db.execute(
            """INSERT INTO rem_general_drafts(fingerprint,episode,body,model,replaces,created_at)
               VALUES (?,?,?,?,?,?) ON CONFLICT(fingerprint) DO NOTHING""",
            (fingerprint, episode["id"], json_text(body), model, previous["id"] if previous else None, now()),
        )
        row = db.execute("SELECT id,state,body FROM rem_general_drafts WHERE fingerprint=?", (fingerprint,)).fetchone()
        drafts.append({"id": f"draft{row['id']}", "state": row["state"], **json.loads(row["body"])})
    result = {"episode": episode["id"], "drafts": drafts}
    if skipped:
        result["skipped"] = skipped
    return result


def review_draft(store, session, payload, config):
    require_memory_mode(config)
    db = store.db
    decision = payload.get("decision")
    if decision == "list":
        rows = db.execute(
            """SELECT id,episode,body FROM rem_general_drafts
               WHERE state='pending' ORDER BY id DESC LIMIT 10"""
        )
        pending = []
        for row in rows:
            body = json.loads(row["body"])
            pending.append({"id": f"draft{row['id']}", "episode": row["episode"], "kind": body["kind"],
                            "statement": body["statement"], "decision": body.get("decision")})
        return {"pending": pending}
    draft = identifier(payload.get("id"))
    row = db.execute("SELECT * FROM rem_general_drafts WHERE id=?", (ref_number("draft", draft),)).fetchone()
    if not row:
        raise RemError("BAD_SCOPE")
    if decision == "inspect":
        source = get_episode(db, {"token": payload["token"], "id": row["episode"]})
        return {
            "id": draft, "state": row["state"], "episode": row["episode"], "session_id": source["session_id"],
            "model": row["model"], "replaces": f"gm{row['replaces']}" if row["replaces"] else None,
            "published": f"gm{row['published']}" if row["published"] else None,
            **json.loads(row["body"]), **_review_context(db, row, source),
        }
    if decision not in ("approve", "reject"):
        raise RemError("BAD_REQUEST")
    state = "approved" if decision == "approve" else "rejected"
    if row["state"] == state:
        return {"id": draft, "state": state, "published": f"gm{row['published']}" if row["published"] else None}
    if row["state"] != "pending":
        raise RemError("STALE_REVISION" if row["state"] == "superseded" else "ALREADY_REVIEWED")
    published = None
    body = json.loads(row["body"])
    probe = body.get("probe")
    if state == "approved":
        if not skill_supported(db, body):
            raise RemError("STALE_REVISION")
        old = active_version(db, f"gm{row['replaces']}") if row["replaces"] else None
        if old:
            _check_revision_kind(json.loads(old["body"]), body["kind"])
        episode = get_episode(db, {"token": None, "id": row["episode"]})
        if probe:
            track = reviewed_head(db, probe["id"])
            if not track or track["pending"] != row["id"] or track["head"] != row["replaces"]:
                raise RemError("STALE_REVISION")
            scopes = payload.get("review_scopes")
            if not isinstance(scopes, dict) or scopes.get(probe["id"]) != probe["scope"]:
                raise RemError("PROBE_SCOPE_CHANGED")
            evidence = db.execute("SELECT * FROM rem_measurements WHERE id=?", (
                ref_number("obs", body["origin"]["observation"]),
            )).fetchone()
            if not evidence or evidence["episode"] != row["episode"] or evidence["variant"] is not None:
                raise RemError("INVALID_EVIDENCE_REFERENCE")
            if not supported(db, evidence["id"], environment(payload)):
                raise RemError("PROBE_SCOPE_CHANGED")
            reading = {**dict(evidence), **json.loads(evidence["body"])}
            if (json_text(probe_binding(reading)) != json_text(probe)
                    or reading["result_entry_id"] != body["origin"]["result_entry_id"]
                    or body["sources"] != [{"role": "toolResult", "entry_id": reading["result_entry_id"]}]):
                raise RemError("INVALID_EVIDENCE_REFERENCE")
        refs = {item["entry_id"] for item in body["sources"]}
        history = revision_history(db, old["card"]) if old else (set(), set())
        require_fresh_sources(episode, history, refs, body["kind"], body.get("origin", {}).get("call_entry_id"))
        card = old["card"] if old else db.execute("INSERT INTO rem_general_cards DEFAULT VALUES").lastrowid
        revision = old["revision"] + 1 if old else 1
        published = _publish(db, card, revision, row["id"], row["replaces"], "approved")
        if probe:
            db.execute("UPDATE rem_probe_reviews SET card=? WHERE probe=?", (card, probe["id"]))
    if probe:
        db.execute("UPDATE rem_probe_reviews SET pending=NULL WHERE pending=?", (row["id"],))
    if body.get("origin", {}).get("method") in ("reading_change", "question_answer"):
        db.execute("UPDATE rem_reading_reviews SET pending=NULL WHERE pending=?", (row["id"],))
    db.execute("UPDATE rem_general_drafts SET state=?,published=?,reviewed_at=? WHERE id=?",
               (state, published, now(), row["id"]))
    store.audit(session, None, "general_draft_review", draft=draft, decision=decision, published=published)
    return {"id": draft, "state": state, "published": f"gm{published}" if published else None}


def _publish(db, card, revision, draft, previous, status):
    new_id = db.execute(
        """INSERT INTO rem_general_versions(card,revision,draft,supersedes,status,recorded_at)
           VALUES (?,?,?,?,?,?)""", (card, revision, draft, previous, status, now()),
    ).lastrowid
    db.execute("UPDATE rem_general_cards SET head=? WHERE id=?", (new_id, card))
    if previous:
        db.execute("""UPDATE rem_general_drafts SET state='superseded', reviewed_at=?
                      WHERE replaces=? AND state='pending' AND id<>?""", (now(), previous, draft))
        db.execute("UPDATE rem_probe_reviews SET pending=NULL WHERE card=?", (card,))
        db.execute("DELETE FROM rem_reading_reviews WHERE version=?", (previous,))
    return new_id


def restore_general(store, session, payload, config):
    require_memory_mode(config)
    db = store.db
    historical = get_version(db, payload.get("id"))
    current = get_version(db, payload.get("expected_head"))
    if historical["card"] != current["card"] or current["head"] != current["id"]:
        raise RemError("STALE_REVISION")
    if historical["id"] == current["id"] or historical["status"] != "approved":
        raise RemError("RESTORE_REQUIRES_HISTORICAL_VERSION")
    if current["status"] == "approved" and historical["draft"] == current["draft"]:
        return {"current": f"gm{current['id']}", "changed": False, "new_evidence": False}
    version = _publish(db, current["card"], current["revision"] + 1, historical["draft"], current["id"], "approved")
    db.execute("INSERT INTO rem_general_restorations VALUES (?,?)", (version, historical["id"]))
    store.audit(session, None, "general_restored", version=version, restored_from=historical["id"],
                supersedes=current["id"], new_evidence=False)
    return {"current": f"gm{version}", "restored_from": f"gm{historical['id']}",
            "changed": True, "new_evidence": False}


def inspect_general(store, session, payload, config):
    require_memory_mode(config)
    db = store.db
    row = get_version(db, payload.get("id"))
    if payload.get("withdraw"):
        if row["status"] == "withdrawn" and row["head"] == row["id"]:
            return card_record(row)
        row = active_version(db, payload["id"])
        new_id = _publish(db, row["card"], row["revision"] + 1, row["draft"], row["id"], "withdrawn")
        return card_record(get_version(db, f"gm{new_id}"))
    source = get_episode(db, {"token": None, "id": row["episode"]})
    usage = db.execute(
        """SELECT u.*, e.session_id FROM rem_general_usage u JOIN episodes e ON u.episode='ep'||e.id
           WHERE u.card=? ORDER BY u.sequence DESC LIMIT 10""", (row["card"],),
    )
    change = "approved_evidence"
    if row["status"] == "withdrawn":
        change = "withdrawn"
    elif row["restored_from"] is not None:
        change = "restored"
    return {
        **card_record(row), "current": f"gm{row['head']}", "session_id": source["session_id"],
        "change": change,
        "restored_from": f"gm{row['restored_from']}" if row["restored_from"] else None,
        "recent_usage": [
            {"number": item["sequence"], "version": f"gm{item['version']}", "episode": item["episode"],
             "session_id": item["session_id"], **json.loads(item["body"])} for item in usage
        ],
    }
