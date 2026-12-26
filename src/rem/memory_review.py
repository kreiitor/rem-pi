"""Turn fresh readings and configured probes into reviewable drafts."""
import json

from .domain import RemError, json_text, now, ref_number, require_memory_mode
from .episodes import get_episode
from .general_memory import active_version, card_record, get_version, probe_binding, reviewed_head, save_drafts
from .memory_evidence import parse_reading, replace_reading, require_fresh_sources, revision_history


def compare_general(store, session, payload, config):
    require_memory_mode(config)
    db = store.db
    episode = get_episode(db, {"token": payload["token"], "id": payload.get("episode")})
    if episode["session_id"] != session:
        raise RemError("RESUME_SOURCE_SESSION")
    reading = parse_reading(episode, payload.get("reading"))
    if not reading:
        return {}
    entry = payload["reading"]["entry"]
    usages = db.execute("SELECT version,sequence,body FROM rem_general_usage WHERE episode=?", (episode["id"],))
    matches = [row for row in usages if json.loads(row["body"]).get("withheld_after_entry") == entry]
    if len(matches) != 1:
        return {}
    version, sequence = matches[0]["version"], matches[0]["sequence"]
    ref = f"gm{version}"
    active = active_version(db, ref)
    card = card_record(active)
    if card.get("context", {}) != episode.get("context", {}):
        return {}
    previous = card.get("reading")
    if previous:
        if previous["tool"] != reading["tool"] or previous["label_digest"] != reading["label_digest"]:
            return {}
    elif card["kind"] != "uncertainty" or card.get("origin", {}).get("tool") != reading["tool"]:
        return {}
    # Replaying an earlier tool result must never invalidate a newer review.
    require_fresh_sources(episode, revision_history(db, active["card"]), {entry}, card["kind"])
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
    if previous and previous["value"] == reading["value"]:
        return {}
    # Leave proposed or manually authored changes under the user's control.
    if db.execute("SELECT 1 FROM rem_general_drafts WHERE replaces=? AND (state='pending' OR episode=?)",
                  (version, episode["id"])).fetchone():
        return {}
    candidate = {key: card[key] for key in ("kind", "scope", "verify", "terms", "unknown", "decision") if key in card}
    if previous:
        statement = replace_reading(card, previous["value"], reading["value"])
        if not statement:
            return {}
    else:
        # A first reading establishes what the tool returned, not the cause or the default.
        candidate.update(kind="belief", scope="First tool result in this request. Check for pre-existing overrides.")
        statement = f"Observed {reading['tool']} = {reading['value']}."
    candidate.update(statement=statement, entries=[entry])
    saved = save_drafts(store, session, {
        "token": payload["token"], "episode": episode["id"], "reading": payload["reading"],
        "replaces": ref, "model": "rem-local", "candidates": [candidate],
    }, config, comparison=True)
    if not saved["drafts"]:
        return {}
    draft = saved["drafts"][0]["id"]
    db.execute("UPDATE rem_reading_reviews SET pending=? WHERE version=?", (ref_number("draft", draft), version))
    return {"draft": draft}


def propose_probe(store, session, source, config):
    """Serialize competing readings through the same draft and approval transaction."""
    from .support import supported

    db = store.db
    probe = source["probe"]
    observation = ref_number("obs", source["id"])
    db.execute("""INSERT INTO rem_probe_reviews(probe,latest) VALUES (?,?)
                  ON CONFLICT(probe) DO UPDATE SET latest=excluded.latest""", (probe, observation))
    track = reviewed_head(db, probe)
    binding = probe_binding(source)

    def confirmed(card):
        observation = ref_number("obs", card["origin"]["observation"])
        return (json_text(card["probe"]) == json_text(binding)
                and supported(db, observation, source.get("conditions", {})))

    if track["pending"]:
        draft = db.execute("SELECT body FROM rem_general_drafts WHERE id=?", (track["pending"],)).fetchone()
        if confirmed(json.loads(draft["body"])):
            return {"reason": "already_pending"}
        db.execute("UPDATE rem_general_drafts SET state='superseded', reviewed_at=? WHERE id=?",
                   (now(), track["pending"]))
        db.execute("UPDATE rem_probe_reviews SET pending=NULL WHERE probe=?", (probe,))
    replaces = None
    if track["head"]:
        replaces = f"gm{track['head']}"
        current = card_record(get_version(db, replaces))
        if current["status"] != "approved":
            return {"reason": "withdrawn"}
        if confirmed(current):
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
    db.execute("UPDATE rem_probe_reviews SET pending=? WHERE probe=?", (ref_number("draft", draft), probe))
    return {"reason": "review_required", "draft": draft}


def reviewed_probe(db, probe, scope):
    track = reviewed_head(db, probe)
    if track and track["pending"]:
        pending = db.execute("SELECT body FROM rem_general_drafts WHERE id=?", (track["pending"],)).fetchone()
        status = "pending" if json.loads(pending["body"])["probe"]["scope"] == scope else "scope_changed"
        return {"status": status, "draft": f"draft{track['pending']}"}
    if not track or not track["head"]:
        return {"status": "unmeasured"}
    current = card_record(get_version(db, f"gm{track['head']}"))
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
