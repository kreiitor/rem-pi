"""Read approved cards, then link delivered versions to later tool results."""
import json
import math

from .domain import MAX_FRAME, RemError, identifier, json_text, now, ref_number, require_memory_mode
from .episodes import context_tags, get_episode
from .general_memory import RELEVANCE_POOL_LIMIT, active_version, card_record, get_version, short_text, skill_supported
from .memory_evidence import observation_tool
from .memory_review import reviewed_probe
from .support import environment, supported
from .retrieval import SEMANTIC_MARGIN, SEMANTIC_THRESHOLD, candidate_routes

RECALL_LIMIT = 3
PROBE_LIMIT = 4
RANKER_POOL_LIMIT = 16
SEMANTIC_PAGE_SIZE = 12
SEMANTIC_SCAN_LIMIT = 120


def applicability(card, current):
    recorded = card.get("context", {})
    if any(recorded[key] != current[key] for key in recorded.keys() & current.keys()):
        return "conflict"
    if recorded.keys() != current.keys():
        return "unknown"
    return "match" if recorded else "unscoped"


def recall_general(store, session, payload, config):
    require_memory_mode(config)
    query = payload.get("query")
    if not isinstance(query, str) or len(query) > 6000:
        raise RemError("BAD_REQUEST")
    current = context_tags(payload.get("context", {}))
    cards = {}
    blocked = []
    for card in _approved_cards(store.db):
        if applicability(card, current) == "conflict":
            blocked.append(card["id"])
        else:
            cards[card["id"]] = card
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
        result = _recall_summary(card, current)
        if result.get("verify_only"):
            return {**result, **matches.get(ref, {"matched": []})}
        tool = observation_tool(store.db, card, episode_cache)
        if tool:
            result["observation_tool"] = tool
        return {**result, **matches.get(ref, {"matched": []})}

    response = {"cards": [summary(ref) for ref in eligible[:RECALL_LIMIT]]}
    if payload.get("diagnostics") is True:
        response["conflicts"] = (blocked + excluded)[:RELEVANCE_POOL_LIMIT]
        response["rejected"] = [ref for ref, match in ranked if not match["eligible"]][:RELEVANCE_POOL_LIMIT]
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
           ORDER BY v.id {direction}""", (before, before),
    )
    remaining = limit
    for row in rows:
        card = card_record(row)
        if not skill_supported(db, card):
            continue
        if row["pending"]:
            if card["kind"] == "uncertainty":
                card["statement"] = "A first reading is awaiting review. The question is still open."
            else:
                card["statement"] = "A conflicting measurement is awaiting review. Verify the current value before use."
            card["pending_measurement"] = True
        yield card
        # Derived skills with stale parents must not consume a page slot or hide older valid cards.
        remaining -= 1
        if remaining == 0:
            break


def _recall_summary(card, current):
    if card.get("pending_measurement"):
        # Keep the original verifier for local tool matching. Its free text is unsafe to send.
        return {"id": card["id"], "kind": "uncertainty", "statement": card["statement"],
                "scope": "Pending measurement review", "verify": "Check the new reading and its source before use."}
    if applicability(card, current) == "unknown":
        # Free text in verify can itself contain the old answer. Expose only a bound verifier.
        tool = card.get("reading", {}).get("tool")
        check = (f"Recheck with {tool} before overrides, if permitted." if tool
                 else "Confirm the missing conditions and repeat the measurement before reusing this note.")
        return {"id": card["id"], "kind": "uncertainty", "verify_only": True,
                "statement": "Conditions are unconfirmed. Verify before relying on prior observations.",
                "scope": "Compare context labels: " + ", ".join(sorted(card.get("context", {}).keys() ^ current.keys())),
                "verify": check}
    return {key: card[key] for key in ("id", "kind", "statement", "decision", "scope", "verify", "unknown") if key in card}


def general_search_page(store, session, payload, config):
    require_memory_mode(config)
    cursor = payload.get("after")
    before = ref_number("gm", cursor) if cursor is not None else None
    current = context_tags(payload.get("context", {}))
    rows = list(_approved_cards(store.db, before, SEMANTIC_PAGE_SIZE + 1))
    cards = [_recall_summary(card, current) for card in rows if applicability(card, current) != "conflict"]
    page = cards[:SEMANTIC_PAGE_SIZE]
    while len(page) > 1 and len(json_text(page)) > MAX_FRAME - 1024:
        page.pop()
    cursor = None
    if len(cards) > len(page):
        cursor = page[-1]["id"]
    elif len(rows) > SEMANTIC_PAGE_SIZE:
        cursor = rows[-1]["id"]
    return {"cards": page, "next": cursor}


def deliver_general(store, session, payload, config):
    require_memory_mode(config)
    db = store.db
    turn = identifier(payload.get("turn_id"))
    after = identifier(payload.get("after_entry"))
    refs = payload.get("refs")
    scopes = payload.get("review_scopes")
    if not isinstance(refs, list) or not 1 <= len(refs) <= (PROBE_LIMIT if scopes else RECALL_LIMIT):
        raise RemError("BAD_REQUEST")
    for ref in refs:
        row = active_version(db, ref)
        body = json.loads(row["body"])
        if not skill_supported(db, body):
            raise RemError("STALE_REVISION")
        probe = body.get("probe")
        if probe:
            if (not isinstance(scopes, dict) or reviewed_probe(db, probe["id"], scopes.get(probe["id"])).get("id") != ref
                    or not supported(db, ref_number("obs", body["origin"]["observation"]), environment(payload))):
                raise RemError("PROBE_SCOPE_CHANGED")
        elif scopes is not None:
            raise RemError("BAD_REQUEST")
        elif applicability(body, context_tags(payload.get("context", {}))) == "conflict":
            raise RemError("DIFFERENT_CONTEXT")
        db.execute(
            """INSERT INTO rem_general_delivery(session,turn,version,after_entry) VALUES (?,?,?,?)
               ON CONFLICT(session,turn,version) DO NOTHING""", (session, turn, row["id"], after),
        )
    return {"recorded": True}


def save_usage(store, session, episode_id, payload, config):
    require_memory_mode(config)
    usage = payload["general_usage"]
    turn = identifier(payload.get("turn_id"))
    if not isinstance(usage, list) or len(usage) > RECALL_LIMIT + PROBE_LIMIT:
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
        row = get_version(db, item["ref"])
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
            report = {"entry_id": entry, "note": short_text(report["note"], 160)}
        body = {"after_entry": after, "report": report}
        if "withheld_after_entry" in item:
            result_entry = identifier(item["withheld_after_entry"])
            tool = observation_tool(db, card_record(row), episode_cache)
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
