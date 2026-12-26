"""Validate evidence provenance and match a single, unambiguous measurement."""
import json
import re

from .domain import RemError, digest
from .episodes import get_episode


def revision_history(db, card):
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


def require_fresh_sources(episode, history, refs, kind, proposal_entry=None):
    """Return only tools whose cited call and result are both new to this card."""
    used_episodes, used_origins = history
    if episode["id"] in used_episodes:
        raise RemError("REVISION_REUSES_EPISODE")
    cited = [item for item in episode["entries"] if item["entry_id"] in refs]
    order = {item["entry_id"]: index for index, item in enumerate(episode["entries"])}
    cutoff = len(order) if proposal_entry is None else order.get(proposal_entry, -1)
    fresh = {item["entry_id"] for item in episode["entries"]
             if (item["entry_id"], item["timestamp"]) not in used_origins}
    user_cited = any(item["role"] == "user" and item["entry_id"] in fresh for item in cited)
    if user_cited and kind in ("intention", "uncertainty") and all(item["role"] != "toolResult" for item in cited):
        return set()
    # The very same observation must be paired, successful, cited and new.
    tools = set()
    for step in episode["tool_steps"]:
        call, result = step["call"], step["result"]
        if not call or not result or result["is_error"] or step["tool_name"] in ("rem_checkpoint", "rem_propose_memory"):
            continue
        if (result["entry_id"] in refs and result["entry_id"] in fresh and call["entry_id"] in fresh
                and order[call["entry_id"]] < order[result["entry_id"]] < cutoff):
            tools.add(step["tool_name"])
    if tools:
        return tools
    if used_episodes:
        raise RemError("REVISION_REQUIRES_NEW_SOURCE")
    raise RemError("SUCCESSFUL_TOOL_EVIDENCE_REQUIRED")


def review_evidence(episode, body):
    refs = {source["entry_id"] for source in body["sources"]}
    refs.update(body.get("failure_entries", []))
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


def parse_reading(episode, reading):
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


def replace_reading(card, old, new):
    # A trailing literal is editable only when it has a single unambiguous location.
    statement = card["statement"]
    literal = re.compile(rf"(?<![a-zA-Z0-9_.-]){re.escape(old)}(?![a-zA-Z0-9_-]|\.\w)")
    occurrences = list(literal.finditer(statement))
    if len(occurrences) != 1 or statement[occurrences[0].end():] not in ("", ".", "。"):
        return None
    if any(literal.search(field) for field in (card["scope"], card["verify"], card.get("decision", ""),
                                             card.get("unknown", ""), *card["terms"])):
        return None
    prefix = statement[:occurrences[0].start()]
    if not re.search(r"(?:[=:：]|\b(?:is|was|measured|observed|returns|selected)|为|是) *$", prefix, re.I):
        return None
    replacement = literal.sub(new, statement)
    return replacement if len(replacement) <= 280 else None


def observation_tool(db, card, episodes):
    if card["kind"] == "uncertainty" and card.get("origin", {}).get("method") == "question":
        return card["origin"].get("tool")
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
