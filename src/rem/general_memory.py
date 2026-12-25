import json
import math
import re

from .domain import MAX_FRAME, RemError, digest, identifier, json_text, now
from .episodes import get_episode
from .project_memory import _number
from .retrieval import SEMANTIC_MARGIN, SEMANTIC_THRESHOLD, candidate_routes, terms as _terms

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
MAX_INHERITED_TERMS = 24
RECALL_LIMIT = 3
RELEVANCE_POOL_LIMIT = 12
RANKER_POOL_LIMIT = 16
SEMANTIC_PAGE_SIZE = 12
SEMANTIC_SCAN_LIMIT = 120


def index_pending_readings(db):
    # Some prior builds wrote comparison drafts before tracking the review sequence.
    pending = db.execute("""SELECT d.id,d.body,d.replaces,u.sequence FROM rem_general_drafts d
                            JOIN rem_general_usage u ON u.episode=d.episode AND u.version=d.replaces
                            JOIN rem_general_cards c ON c.head=d.replaces
                            LEFT JOIN rem_reading_reviews r ON r.version=d.replaces
                            WHERE d.state='pending' AND d.model='rem-local' AND r.version IS NULL
                            ORDER BY u.sequence DESC""")
    for draft in pending.fetchall():
        if json.loads(draft["body"]).get("origin", {}).get("method") == "reading_change":
            db.execute("INSERT OR IGNORE INTO rem_reading_reviews(version,sequence,pending) VALUES (?,?,?)",
                       (draft["replaces"], draft["sequence"], draft["id"]))


def _short_text(value, limit):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit
            or any(ord(char) < 32 or ord(char) == 127 for char in value)):
        raise RemError("INVALID_CANDIDATE")
    return value.strip()


def _isolate(config):
    if config["isolated"] or config["mode"] == "observe":
        raise RemError("DENIED")


def _version(db, ref):
    row = db.execute(
        """SELECT v.*, c.head, d.episode, d.body, r.restored_from FROM rem_general_versions v
           JOIN rem_general_cards c ON c.id=v.card
           JOIN rem_general_drafts d ON d.id=v.draft
           LEFT JOIN rem_general_restorations r ON r.version=v.id WHERE v.id=?""",
        (_number("gm", ref),),
    ).fetchone()
    if not row:
        raise RemError("BAD_SCOPE")
    return row


def _active_version(db, ref):
    row = _version(db, ref)
    if row["head"] != row["id"] or row["status"] != "approved":
        raise RemError("STALE_REVISION")
    return row


def _card(row):
    return {
        "id": f"gm{row['id']}", "card": f"card{row['card']}",
        "revision": row["revision"], "status": row["status"],
        "supersedes": f"gm{row['supersedes']}" if row["supersedes"] else None,
        "episode": row["episode"], **json.loads(row["body"]),
    }


def _revision_history(db, card):
    rows = db.execute(
        """SELECT DISTINCT d.episode, e.body FROM rem_general_versions v
           JOIN rem_general_drafts d ON d.id=v.draft
           JOIN episodes e ON e.id=CAST(substr(d.episode,3) AS INTEGER) WHERE v.card=?""", (card,),
    )
    episodes, origins = set(), set()
    for row in rows:
        episodes.add(row["episode"])
        # Pi forks can copy both IDs and timestamps into a new session.
        origins.update((entry["entry_id"], entry["timestamp"]) for entry in json.loads(row["body"])["entries"])
    return episodes, origins


def _fresh_sources(episode, history, refs, kind, proposal_entry=None):
    used_episodes, used_origins = history
    if episode["id"] in used_episodes:
        raise RemError("REVISION_REUSES_EPISODE")
    cited = [item for item in episode["entries"] if item["entry_id"] in refs]
    order = {item["entry_id"]: index for index, item in enumerate(episode["entries"])}
    cutoff = len(order) if proposal_entry is None else order.get(proposal_entry, -1)
    fresh = {item["entry_id"] for item in episode["entries"]
             if (item["entry_id"], item["timestamp"]) not in used_origins}
    if kind in ("intention", "uncertainty") and all(item["role"] != "toolResult" for item in cited):
        if any(item["role"] == "user" and item["entry_id"] in fresh for item in cited):
            return
    # The very same observation must be paired, successful, cited and new.
    for step in episode["tool_steps"]:
        call, result = step["call"], step["result"]
        if not call or not result or result["is_error"] or step["tool_name"] in ("rem_checkpoint", "rem_propose_memory"):
            continue
        if (result["entry_id"] in refs and result["entry_id"] in fresh and call["entry_id"] in fresh
                and order[call["entry_id"]] < order[result["entry_id"]] < cutoff):
            return
    if used_episodes:
        raise RemError("REVISION_REQUIRES_NEW_SOURCE")
    raise RemError("SUCCESSFUL_TOOL_EVIDENCE_REQUIRED")


def _review_evidence(episode, body):
    refs = {source["entry_id"] for source in body["sources"]}
    order = {item["entry_id"]: index for index, item in enumerate(episode["entries"])}
    steps = []
    for step in episode["tool_steps"]:
        result = step["result"]
        if not result or step["tool_name"] in ("rem_checkpoint", "rem_propose_memory"):
            continue
        steps.append({"tool": step["tool_name"][:96], "entry": result["entry_id"],
                      "call_index": order[step["call"]["entry_id"]] if step["call"] else None,
                      "result_index": order[result["entry_id"]], "error": result["is_error"],
                      "cited": result["entry_id"] in refs})
    ordered = sorted(steps, key=lambda item: item["result_index"])
    cited_steps = [step for step in ordered if step["cited"]]
    anchors = [step["result_index"] for step in cited_steps]
    surrounding = [step for step in ordered if any(abs(step["result_index"] - index) <= 8 for index in anchors)]
    preview = sorted((cited_steps + [step for step in surrounding if not step["cited"]])[:24],
                     key=lambda item: item["result_index"])
    return {
        "evidence_order": preview,
        "evidence_steps_omitted": len(ordered) - len(preview),
    }


def _review_context(db, row, episode):
    body = json.loads(row["body"])
    fields = ("statement", "scope", "verify", "terms")
    previous = None
    if row["replaces"]:
        old = _version(db, f"gm{row['replaces']}")
        old_body = json.loads(old["body"])
        old_episode = get_episode(db, {"token": None, "id": old["episode"]})
        previous = {key: old_body[key] for key in fields}
        previous.update(episode=old_episode["id"], session_id=old_episode["session_id"],
                        **_review_evidence(old_episode, old_body))
    return {
        "previous": previous,
        "changed": [key for key in fields if previous and previous[key] != body[key]],
        **_review_evidence(episode, body),
        "review": "Check the cited result against the claim, scope and verification order in the original session.",
    }


def _reading(episode, reading):
    # Pi checks the configured tool, empty arguments and single text block.
    # Only compare a single isolated measurement before any other action.
    if not isinstance(reading, dict) or not isinstance(reading.get("text"), str):
        return None
    steps = episode["tool_steps"]
    if not steps:
        return None
    first = steps[0]
    result = first["result"]
    if (not first["call"] or not result or result["is_error"] or result["entry_id"] != reading.get("entry")
            or first["tool_name"].startswith("rem_")):
        return None
    order = {item["entry_id"]: i for i, item in enumerate(episode["entries"])}
    for other in steps[1:]:
        if (other["tool_name"] == first["tool_name"] or not other["call"]
                or order[other["call"]["entry_id"]] <= order[result["entry_id"]]):
            return None
    # Keep a fingerprint of the exact label and separator, never the full output.
    match = re.fullmatch(r"([\w][\w ./():-]{0,140}?[=:：] *)([\w][\w-]{0,31}(?:\.\d+){0,3})", reading["text"])
    if not match:
        return None
    label, value = match.groups()
    if value.casefold() in {"unknown", "unavailable", "undefined", "null", "error", "failed", "nan"}:
        return None
    return {"tool": first["tool_name"], "label_digest": digest(label), "value": value}


def _replace_reading(card, old, new):
    # A trailing literal is editable only when it has a single unambiguous location.
    statement = card["statement"]
    literal = re.compile(rf"(?<![a-zA-Z0-9_.-]){re.escape(old)}(?![a-zA-Z0-9_-]|\.\w)")
    occurrences = list(literal.finditer(statement))
    if len(occurrences) != 1 or statement[occurrences[0].end():] not in ("", ".", "。"):
        return None
    if any(literal.search(field) for field in (card["scope"], card["verify"], *card["terms"])):
        return None
    prefix = statement[:occurrences[0].start()]
    if not re.search(r"(?:[=:：]|\b(?:is|was|measured|observed|returns|selected)|为|是) *$", prefix, re.I):
        return None
    replacement = literal.sub(new, statement)
    return replacement if len(replacement) <= 280 else None


def compare_general(store, session, payload, config):
    _isolate(config)
    db = store.db
    episode = get_episode(db, {"token": payload["token"], "id": payload.get("episode")})
    if episode["session_id"] != session:
        raise RemError("RESUME_SOURCE_SESSION")
    reading = _reading(episode, payload.get("reading"))
    if not reading:
        return {}
    entry = payload["reading"]["entry"]
    usages = db.execute("SELECT version,sequence,body FROM rem_general_usage WHERE episode=?", (episode["id"],))
    matches = [row for row in usages if json.loads(row["body"]).get("withheld_after_entry") == entry]
    if len(matches) != 1:
        return {}
    version, sequence = matches[0]["version"], matches[0]["sequence"]
    ref = f"gm{version}"
    active = _active_version(db, ref)
    card = _card(active)
    previous = card.get("reading")
    if not previous or previous["tool"] != reading["tool"] or previous["label_digest"] != reading["label_digest"]:
        return {}
    # Replaying an earlier tool result must never invalidate a newer review.
    _fresh_sources(episode, _revision_history(db, active["card"]), {entry}, card["kind"])
    updated = db.execute("""INSERT INTO rem_reading_reviews(version,sequence) VALUES (?,?)
                            ON CONFLICT(version) DO UPDATE SET sequence=excluded.sequence
                            WHERE excluded.sequence>rem_reading_reviews.sequence""", (version, sequence))
    if not updated.rowcount:
        return {}
    pending = db.execute("""SELECT d.id,d.body FROM rem_reading_reviews r
                            JOIN rem_general_drafts d ON d.id=r.pending WHERE r.version=?""", (version,)).fetchone()
    if pending:
        if json.loads(pending["body"])["reading"] == reading:
            return {}
        db.execute("UPDATE rem_general_drafts SET state='superseded', reviewed_at=? WHERE id=?", (now(), pending["id"]))
        db.execute("UPDATE rem_reading_reviews SET pending=NULL WHERE version=?", (version,))
        store.audit(session, None, "reading_superseded", draft=pending["id"], episode=episode["id"])
    if previous["value"] == reading["value"]:
        return {}
    # Leave proposed or manually authored changes under the user's control.
    if db.execute("SELECT 1 FROM rem_general_drafts WHERE replaces=? AND (state='pending' OR episode=?)",
                  (version, episode["id"])).fetchone():
        return {}
    statement = _replace_reading(card, previous["value"], reading["value"])
    if not statement:
        return {}
    candidate = {key: card[key] for key in ("kind", "scope", "verify", "terms")}
    candidate.update(statement=statement, entries=[entry])
    saved = save_drafts(store, session, {
        "token": payload["token"], "episode": episode["id"], "reading": payload["reading"],
        "replaces": ref, "model": "rem-local", "candidates": [candidate],
    }, config, comparison=True)
    if not saved["drafts"]:
        return {}
    draft = saved["drafts"][0]["id"]
    db.execute("UPDATE rem_reading_reviews SET pending=? WHERE version=?", (_number("draft", draft), version))
    return {"draft": draft}


def _probe_binding(source):
    return {"id": source["probe"], "scope": source["scope"], "value": source["observed"]}


def _reviewed_head(db, probe):
    return db.execute(
        """SELECT c.head, r.pending, r.latest FROM rem_probe_reviews r
           LEFT JOIN rem_general_cards c ON c.id=r.card WHERE r.probe=?""", (probe,)
    ).fetchone()


def propose_probe(store, session, source, config):
    """Serialize competing readings through the same draft and approval transaction."""
    db = store.db
    probe = source["probe"]
    observation = _number("obs", source["id"])
    db.execute("""INSERT INTO rem_probe_reviews(probe,latest) VALUES (?,?)
                  ON CONFLICT(probe) DO UPDATE SET latest=excluded.latest""", (probe, observation))
    track = _reviewed_head(db, probe)
    binding = _probe_binding(source)
    if track["pending"]:
        draft = db.execute("SELECT body FROM rem_general_drafts WHERE id=?", (track["pending"],)).fetchone()
        if json_text(json.loads(draft["body"])["probe"]) == json_text(binding):
            return {"reason": "already_pending"}
        db.execute("UPDATE rem_general_drafts SET state='superseded', reviewed_at=? WHERE id=?",
                   (now(), track["pending"]))
        db.execute("UPDATE rem_probe_reviews SET pending=NULL WHERE probe=?", (probe,))
    replaces = None
    if track["head"]:
        replaces = f"gm{track['head']}"
        current = _card(_version(db, replaces))
        if current["status"] != "approved":
            return {"reason": "withdrawn"}
        if json_text(current["probe"]) == json_text(binding):
            return {"reason": "confirmed"}
    candidate = {
        "kind": "belief", "statement": f"{probe} baseline measured {json_text(source['observed'])}.",
        "scope": f"Project files and probe configuration {source['scope'][:12]} before overrides",
        "verify": f"Check the project and run {source['command']} before any override.",
        "terms": ["baseline"], "entries": [source["result_entry_id"]],
    }
    saved = save_drafts(store, session, {
        "token": None, "episode": source["episode"], "model": "rem-local", "replaces": replaces,
        "candidates": [candidate],
    }, config, probe_source=source)
    draft = saved["drafts"][0]["id"]
    db.execute("UPDATE rem_probe_reviews SET pending=? WHERE probe=?", (_number("draft", draft), probe))
    return {"reason": "review_required", "draft": draft}


def reviewed_probe(db, probe, scope):
    track = _reviewed_head(db, probe)
    if track and track["pending"]:
        pending = db.execute("SELECT body FROM rem_general_drafts WHERE id=?", (track["pending"],)).fetchone()
        status = "pending" if json.loads(pending["body"])["probe"]["scope"] == scope else "scope_changed"
        return {"status": status, "draft": f"draft{track['pending']}"}
    if not track or not track["head"]:
        return {"status": "unmeasured"}
    current = _card(_version(db, f"gm{track['head']}"))
    if current["status"] != "approved":
        return {"status": "withdrawn"}
    if current["probe"]["scope"] != scope:
        return {"status": "scope_changed"}
    # A reading under another checkout cannot resolve a conflict in this one.
    latest = db.execute("""SELECT body FROM rem_measurements WHERE probe=? AND scope=? AND variant IS NULL
                           AND id<=? ORDER BY id DESC LIMIT 1""", (probe, scope, track["latest"])).fetchone()
    if not latest or json_text(json.loads(latest["body"])["observed"]) != json_text(current["probe"]["value"]):
        return {"status": "conflict"}
    return {"status": "approved", "id": current["id"], "value": current["probe"]["value"],
            "observation": current["origin"]["observation"]}


def save_drafts(store, session, payload, config, *, comparison=False, probe_source=None):
    _isolate(config)
    db = store.db
    episode = get_episode(db, {"token": payload["token"], "id": payload.get("episode")})
    if episode["session_id"] != session:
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
    model = _short_text(payload.get("model"), 100)
    replaces = payload.get("replaces")
    previous = None if replaces is None else _active_version(db, replaces)
    previous_body = json.loads(previous["body"]) if previous is not None else None
    if previous_body and previous_body.get("probe") and not probe_source:
        raise RemError("PROBE_MEASUREMENT_REQUIRED")
    if previous is not None:
        if len(candidates) > 1:
            raise RemError("REVISION_TOO_MANY_CANDIDATES")
        history = _revision_history(db, previous["card"])
    drafts = []
    for candidate in candidates:
        if not isinstance(candidate, dict) or set(candidate) != {
            "kind", "statement", "scope", "verify", "terms", "entries"
        }:
            raise RemError("INVALID_CANDIDATE")
        kind, terms, refs = candidate["kind"], candidate["terms"], candidate["entries"]
        if not isinstance(kind, str) or kind not in KINDS:
            raise RemError("INVALID_CANDIDATE")
        if previous_body is not None and kind != previous_body["kind"]:
            raise RemError("REVISION_KIND_MISMATCH")
        if not isinstance(terms, list) or not 1 <= len(terms) <= 6:
            raise RemError("INVALID_CANDIDATE")
        terms = list(dict.fromkeys(_short_text(term, 40) for term in terms))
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
        _fresh_sources(episode, history if previous is not None else (set(), set()), refs, kind,
                       call_entry if proposal is not None else None)
        body = {
            "kind": kind, "statement": _short_text(candidate["statement"], 280),
            "scope": _short_text(candidate["scope"], 160),
            "verify": _short_text(candidate["verify"], 500), "terms": terms,
            "sources": [{"entry_id": ref, "role": roles[ref]} for ref in roles if ref in refs],
        }
        if previous_body is not None:
            inherited = dict.fromkeys(previous_body["terms"] + previous_body.get("previous_terms", []))
            body["previous_terms"] = [term for term in inherited if term not in terms][:MAX_INHERITED_TERMS]
        reading = _reading(episode, payload.get("reading"))
        if (reading and kind == "belief" and payload["reading"]["entry"] in refs
                and _observation_tool(db, {**body, "episode": episode["id"]}, {episode["id"]: episode}) == reading["tool"]
                and _replace_reading(body, reading["value"], reading["value"])):
            body["reading"] = reading
        if comparison:
            if "reading" not in body:
                return {"episode": episode["id"], "drafts": []}
            body["origin"] = {"actor": "rem", "method": "reading_change", "session_id": session,
                              "result_entry_id": payload["reading"]["entry"]}
        if probe_source:
            body["probe"] = _probe_binding(probe_source)
            body["origin"] = {"actor": "rem", "method": "probe_measurement", "session_id": session,
                              "observation": probe_source["id"], "result_entry_id": probe_source["result_entry_id"]}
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
    return {"episode": episode["id"], "drafts": drafts}


def review_draft(store, session, payload, config):
    _isolate(config)
    db = store.db
    decision = payload.get("decision")
    if decision == "list":
        rows = db.execute(
            """SELECT id,episode,body FROM rem_general_drafts
               WHERE state='pending' ORDER BY id DESC LIMIT 10"""
        )
        return {"pending": [{"id": f"draft{row['id']}", "episode": row["episode"],
                             "statement": json.loads(row["body"])["statement"]} for row in rows]}
    draft = identifier(payload.get("id"))
    row = db.execute("SELECT * FROM rem_general_drafts WHERE id=?", (_number("draft", draft),)).fetchone()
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
        old = _active_version(db, f"gm{row['replaces']}") if row["replaces"] else None
        episode = get_episode(db, {"token": None, "id": row["episode"]})
        if probe:
            track = _reviewed_head(db, probe["id"])
            if not track or track["pending"] != row["id"] or track["head"] != row["replaces"]:
                raise RemError("STALE_REVISION")
            scopes = payload.get("review_scopes")
            if not isinstance(scopes, dict) or scopes.get(probe["id"]) != probe["scope"]:
                raise RemError("PROBE_SCOPE_CHANGED")
            evidence = db.execute("SELECT * FROM rem_measurements WHERE id=?", (
                _number("obs", body["origin"]["observation"]),
            )).fetchone()
            if not evidence or evidence["episode"] != row["episode"] or evidence["variant"] is not None:
                raise RemError("INVALID_EVIDENCE_REFERENCE")
            reading = {**dict(evidence), **json.loads(evidence["body"])}
            if (json_text(_probe_binding(reading)) != json_text(probe)
                    or reading["result_entry_id"] != body["origin"]["result_entry_id"]
                    or body["sources"] != [{"role": "toolResult", "entry_id": reading["result_entry_id"]}]):
                raise RemError("INVALID_EVIDENCE_REFERENCE")
        refs = {item["entry_id"] for item in body["sources"]}
        history = _revision_history(db, old["card"]) if old else (set(), set())
        _fresh_sources(episode, history, refs, body["kind"], body.get("origin", {}).get("call_entry_id"))
        card = old["card"] if old else db.execute("INSERT INTO rem_general_cards DEFAULT VALUES").lastrowid
        revision = old["revision"] + 1 if old else 1
        published = _publish(db, card, revision, row["id"], row["replaces"], "approved")
        if probe:
            db.execute("UPDATE rem_probe_reviews SET card=? WHERE probe=?", (card, probe["id"]))
    if probe:
        db.execute("UPDATE rem_probe_reviews SET pending=NULL WHERE pending=?", (row["id"],))
    if body.get("origin", {}).get("method") == "reading_change":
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
    _isolate(config)
    db = store.db
    historical = _version(db, payload.get("id"))
    current = _version(db, payload.get("expected_head"))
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


def _observation_tool(db, card, episodes):
    if card["kind"] != "belief":
        return None
    ep = card["episode"]
    if ep not in episodes:
        episodes[ep] = get_episode(db, {"token": None, "id": ep})
    refs = {source["entry_id"] for source in card["sources"]}
    tools = {step["tool_name"] for step in episodes[ep]["tool_steps"]
             if step["call"] and step["result"] and not step["result"]["is_error"]
             and step["result"]["entry_id"] in refs}
    verifiers = set()
    for name in tools:
        if name.startswith("rem_"):
            continue
        mentioned = f"`{name}`" in card["verify"]
        dedicated = re.fullmatch(r"[a-z][a-z0-9]*_[a-z0-9_]+", name)
        if mentioned or (dedicated and re.search(rf"(?<![\w./-]){re.escape(name)}(?![\w/-]|\.[\w])",
                                                  card["verify"], re.ASCII)):
            verifiers.add(name)
    return next(iter(verifiers)) if len(verifiers) == 1 else None


def recall_general(store, session, payload, config):
    _isolate(config)
    query = payload.get("query")
    if not isinstance(query, str) or len(query) > 6000:
        raise RemError("BAD_REQUEST")
    cards = {card["id"]: card for card in _approved_cards(store.db)}
    scores = payload.get("semantic_scores", {})
    threshold = payload.get("threshold", SEMANTIC_THRESHOLD)
    margin = payload.get("margin", SEMANTIC_MARGIN)
    if (not isinstance(scores, dict) or len(scores) > SEMANTIC_SCAN_LIMIT
            or any(type(score) not in (int, float) or not math.isfinite(score) or not -1 <= score <= 1
                   for score in scores.values())
            or type(threshold) not in (int, float) or not 0 <= threshold <= 1
            or type(margin) not in (int, float) or not 0 <= margin <= 1):
        raise RemError("BAD_REQUEST")
    ranked = candidate_routes(query, cards, [(ref, score) for ref, score in scores.items() if ref in cards],
                              threshold, margin)
    excluded = [ref for ref, match in ranked if match["excluded"]]
    ranked = [(ref, match) for ref, match in ranked if not match["excluded"]]
    matches = {ref: {key: match[key] for key in ("matched", "routes")} for ref, match in ranked}
    eligible = [ref for ref, match in ranked if match["eligible"]]
    episode_cache = {}

    def summary(ref):
        card = cards[ref]
        result = _recall_summary(card)
        tool = _observation_tool(store.db, card, episode_cache)
        if tool:
            result["observation_tool"] = tool
        return {**result, **matches.get(ref, {"matched": []})}

    response = {"cards": [summary(ref) for ref in eligible[:RECALL_LIMIT]]}
    if payload.get("diagnostics") is True:
        response["rejected"] = (excluded + [ref for ref, match in ranked if not match["eligible"]])[:12]
    if payload.get("include_relevance_pool") is True:
        response["relevance_pool"] = [summary(ref) for ref, _ in ranked[:RELEVANCE_POOL_LIMIT]]
    if payload.get("include_pool") is True:
        order = list(dict.fromkeys([*eligible, *matches, *reversed(cards)]))
        response["pool"] = [summary(ref) for ref in [ref for ref in order if ref not in excluded][:RANKER_POOL_LIMIT]]
    # The pipe uses ASCII-escaped JSON. Keep the defaults and trim only optional tails.
    for key in ("pool", "relevance_pool"):
        while response.get(key) and len(json_text(response)) > MAX_FRAME - 1024:
            response[key].pop()
    return response


def _approved_cards(db, before=None, limit=-1):
    # Keep the original ranking tie-break order, while paging newest-first for embeddings.
    direction = "ASC" if limit == -1 else "DESC"
    rows = db.execute(
        f"""SELECT v.*, d.episode, d.body, r.pending FROM rem_general_cards c
           JOIN rem_general_versions v ON v.id=c.head
           JOIN rem_general_drafts d ON d.id=v.draft
           LEFT JOIN rem_reading_reviews r ON r.version=v.id
           WHERE v.status='approved' AND (? IS NULL OR v.id<?)
           AND NOT EXISTS (SELECT 1 FROM rem_probe_reviews p WHERE p.card=c.id)
           ORDER BY v.id {direction} LIMIT ?""", (before, before, limit),
    )
    for row in rows:
        card = _card(row)
        if row["pending"]:
            card["statement"] = "A conflicting measurement is awaiting review. Verify the current value before use."
        yield card


def _recall_summary(card):
    return {key: card[key] for key in ("id", "kind", "statement", "scope", "verify")}


def general_search_page(store, session, payload, config):
    _isolate(config)
    cursor = payload.get("after")
    before = _number("gm", cursor) if cursor is not None else None
    cards = [_recall_summary(card) for card in _approved_cards(store.db, before, SEMANTIC_PAGE_SIZE + 1)]
    page = cards[:SEMANTIC_PAGE_SIZE]
    while len(page) > 1 and len(json_text(page)) > MAX_FRAME - 1024:
        page.pop()
    return {"cards": page, "next": page[-1]["id"] if len(cards) > len(page) else None}


def deliver_general(store, session, payload, config):
    _isolate(config)
    db = store.db
    turn = identifier(payload.get("turn_id"))
    after = identifier(payload.get("after_entry"))
    refs = payload.get("refs")
    scopes = payload.get("review_scopes")
    if not isinstance(refs, list) or not 1 <= len(refs) <= (4 if scopes else 3):
        raise RemError("BAD_REQUEST")
    for ref in refs:
        row = _active_version(db, ref)
        probe = json.loads(row["body"]).get("probe")
        if probe:
            if (not isinstance(scopes, dict) or reviewed_probe(db, probe["id"], scopes.get(probe["id"])).get("id") != ref):
                raise RemError("PROBE_SCOPE_CHANGED")
        elif scopes is not None:
            raise RemError("BAD_REQUEST")
        db.execute(
            """INSERT INTO rem_general_delivery(session,turn,version,after_entry) VALUES (?,?,?,?)
               ON CONFLICT(session,turn,version) DO NOTHING""", (session, turn, row["id"], after),
        )
    return {"recorded": True}


def save_usage(store, session, episode_id, payload, config):
    _isolate(config)
    usage = payload["general_usage"]
    turn = identifier(payload.get("turn_id"))
    # At most three general notes plus four project probes per turn.
    if not isinstance(usage, list) or len(usage) > 7:
        raise RemError("BAD_REQUEST")
    if not usage:
        return
    db = store.db
    episode = get_episode(db, {"token": None, "id": episode_id})
    if episode["session_id"] != session:
        raise RemError("BAD_SCOPE")
    entries = {item["entry_id"]: item["role"] for item in episode["entries"]}
    order = {entry: index for index, entry in enumerate(entries)}
    seen = set()
    episode_cache = {episode_id: episode}
    for item in usage:
        required = {"ref", "after_entry", "report"}
        if not isinstance(item, dict) or not required <= set(item) <= required | {"withheld_after_entry"}:
            raise RemError("BAD_REQUEST")
        row = _version(db, item["ref"])
        delivery = db.execute(
            "SELECT after_entry FROM rem_general_delivery WHERE session=? AND turn=? AND version=?",
            (session, turn, row["id"]),
        ).fetchone()
        if (row["status"] != "approved" or row["id"] in seen or not delivery
                or delivery["after_entry"] != item["after_entry"]):
            raise RemError("BAD_REQUEST")
        seen.add(row["id"])
        after = identifier(item["after_entry"])
        if after not in order or not any(role == "assistant" and order[entry] > order[after]
                                         for entry, role in entries.items()):
            raise RemError("BAD_SCOPE")
        report = item["report"]
        if report is not None:
            if not isinstance(report, dict) or set(report) != {"entry_id", "note"}:
                raise RemError("BAD_REQUEST")
            entry = identifier(report["entry_id"])
            if entries.get(entry) != "assistant" or order[entry] <= order[after]:
                raise RemError("BAD_SCOPE")
            report = {"entry_id": entry, "note": _short_text(report["note"], 160)}
        body = {"after_entry": after, "report": report}
        if "withheld_after_entry" in item:
            result_entry = identifier(item["withheld_after_entry"])
            tool = _observation_tool(db, _card(row), episode_cache)
            if (not tool or entries.get(result_entry) != "toolResult"
                    or order[result_entry] <= order[after] or not any(
                        step["call"] and step["tool_name"] == tool and step["result"] and step["result"]["entry_id"] == result_entry
                        and order[step["call"]["entry_id"]] > order[after]
                        and not step["result"]["is_error"] for step in episode["tool_steps"])):
                raise RemError("BAD_SCOPE")
            body["withheld_after_entry"] = result_entry
            body["withheld_reason"] = "fresh_tool_result_needs_review"
        # One ordinal per card across all versions. Repeated context delivery and retries do not increment it.
        db.execute(
            """INSERT INTO rem_general_usage(card,sequence,version,episode,body,recorded_at)
               SELECT ?,COALESCE(MAX(sequence),0)+1,?,?,?,? FROM rem_general_usage WHERE card=?
               ON CONFLICT(version,episode) DO NOTHING""",
            (row["card"], row["id"], episode_id, json_text(body), now(), row["card"]),
        )


def inspect_general(store, session, payload, config):
    _isolate(config)
    db = store.db
    row = _version(db, payload.get("id"))
    if payload.get("withdraw"):
        if row["status"] == "withdrawn" and row["head"] == row["id"]:
            return _card(row)
        row = _active_version(db, payload["id"])
        new_id = _publish(db, row["card"], row["revision"] + 1, row["draft"], row["id"], "withdrawn")
        return _card(_version(db, f"gm{new_id}"))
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
        **_card(row), "current": f"gm{row['head']}", "session_id": source["session_id"],
        "change": change,
        "restored_from": f"gm{row['restored_from']}" if row["restored_from"] else None,
        "recent_usage": [
            {"number": item["sequence"], "version": f"gm{item['version']}", "episode": item["episode"],
             "session_id": item["session_id"], **json.loads(item["body"])} for item in usage
        ],
    }
