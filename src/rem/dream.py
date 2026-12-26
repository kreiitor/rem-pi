"""Local cross-episode review. Previews do not publish or retire knowledge."""
from itertools import combinations

from .domain import RemError, digest, require_memory_mode
from .episodes import get_episode
from .general_memory import active_version, card_record, inspect_general, save_drafts, skill_supported
from .memory_recall import _approved_cards


def relationship(left, right):
    if left['episode'] == right['episode'] or left['kind'] != right['kind']:
        return None
    same_claim = left['statement'] == right['statement']
    same_check = left['verify'] == right['verify']
    common_terms = set(left['terms']).intersection(right['terms'])
    a, b = left.get('reading'), right.get('reading')
    measured = a and b and a['tool'] == b['tool'] and a['label_digest'] == b['label_digest']
    if not (same_claim or measured or (same_check and common_terms)):
        return None
    if left.get('context', {}) != right.get('context', {}) or left['scope'] != right['scope']:
        return 'keep_separate'
    if measured and a['value'] != b['value']:
        return 'conflicting_readings'
    if not same_claim:
        return 'verify_both'
    if left.get('failure_entries') or right.get('failure_entries'):
        return 'compare_evidence'
    if same_check and all(left.get(key) == right.get(key) for key in ('decision', 'terms', 'unknown', 'reading', 'previous_terms')):
        return 'duplicate'
    return 'compare_evidence'


def _lineage(db, card):
    episode = get_episode(db, {"token": None, "id": card["episode"]})
    references = {item["entry_id"] for item in card["sources"] if item["role"] == "toolResult"}
    times = {entry["entry_id"]: entry["timestamp"] for entry in episode["entries"]}
    origins, tools = set(), set()
    for step in episode["tool_steps"]:
        result = step["result"]
        if not step["call"] or not result or result["is_error"] or result["entry_id"] not in references:
            continue
        origins.add(digest([result["entry_id"], times[result["entry_id"]]]))
        tools.add(step["tool_name"])
    return episode["session_id"], origins, tools


def _procedure(first, second, lineages):
    if first["kind"] not in ("belief", "skill") or first["kind"] != second["kind"]:
        return None
    if any(card.get("probe") or card.get("origin", {}).get("method") == "dream_skill" for card in (first, second)):
        return None
    if any(first.get(key) != second.get(key) for key in ("context", "decision", "scope", "verify", "statement", "reading")):
        return None
    session_a, evidence_a, tools_a = lineages[first["id"]]
    session_b, evidence_b, tools_b = lineages[second["id"]]
    if (session_a == session_b or not evidence_a or not evidence_b or evidence_a & evidence_b
            or len(tools_a) != 1 or tools_a != tools_b):
        return None
    exceptions = [{"episode": card["episode"], "entry_id": entry}
                  for card in (first, second) for entry in card.get("failure_entries", [])]
    versions = sorted([first["id"], second["id"]])
    return {"versions": versions, "independent_sessions": 2, "tool": next(iter(tools_a)), "exceptions": exceptions,
            "propose": "/rem dream propose " + " ".join(versions)}


def _propose(store, session, config, first, second):
    db = store.db
    lineages = {card["id"]: _lineage(db, card) for card in (first, second)}
    procedure = _procedure(first, second, lineages)
    if not procedure:
        raise RemError("INSUFFICIENT_INDEPENDENT_EVIDENCE")
    origin = {"method": "dream_skill", "actor": "rem", "versions": procedure["versions"],
              "exceptions": procedure["exceptions"], "independent_sessions": 2}
    if not skill_supported(db, {"origin": origin}):
        raise RemError("PENDING_REVISION")
    candidate = {"kind": "skill", "statement": "Repeat the validated check with " + procedure["tool"][:80] +
                 " under the recorded conditions. Review the original evidence before generalizing.",
                 "scope": first["scope"], "verify": first["verify"], "terms": first["terms"],
                 "entries": [item["entry_id"] for item in first["sources"]],
                 "failure_entries": first.get("failure_entries", [])}
    if "decision" in first:
        candidate["decision"] = first["decision"]
    if procedure["exceptions"] or first.get("unknown") or second.get("unknown"):
        candidate["unknown"] = "Inspect exceptions and untested conditions on " + ", ".join(procedure["versions"]) + "."
    saved = save_drafts(store, session, {"token": None, "model": "rem-local", "episode": first["episode"],
                        "candidates": [candidate]}, config, consolidation=origin)
    draft = saved["drafts"][0]
    store.audit(session, None, "dream_skill_proposed", versions=origin["versions"], draft=draft["id"])
    return {"draft": draft["id"], "state": draft["state"], "evidence": origin, "applied": 0}


def _pending_checks(db, eligible):
    agenda = []
    for row in db.execute("""SELECT id,replaces FROM rem_general_drafts WHERE state='pending'
                             AND replaces IS NOT NULL ORDER BY id DESC LIMIT 12"""):
        agenda.append({"priority": 5, "reason": "revision_pending", "draft": f"draft{row['id']}",
                       "version": f"gm{row['replaces']}"})
    for row in db.execute("""SELECT v.id, v.probe, v.status FROM rem_memory_current c
                             JOIN rem_memory_versions v ON c.id=v.id WHERE v.status IN ('conflicted','open','review')
                             ORDER BY v.status='conflicted' DESC, v.id DESC LIMIT 24"""):
        agenda.append({"priority": 4 if row["status"] == "conflicted" else 2,
                       "reason": row["status"], "probe": row["probe"], "version": f"mem{row['id']}"})
    for card in eligible:
        if card.get("unknown") or card["kind"] == "uncertainty" or card.get("failure_entries"):
            uses = db.execute("SELECT count(*) FROM rem_general_usage WHERE version=?", (int(card["id"][2:]),)).fetchone()[0]
            agenda.append({"priority": 2 + int(uses > 0) + int(bool(card.get("failure_entries"))),
                           "reason": "counterexample" if card.get("failure_entries")
                           else "untested_boundary", "version": card["id"], "prior_deliveries": uses})
    return sorted(agenda, key=lambda item: (-item["priority"], -item.get("prior_deliveries", 0)))


def dream(store, session, payload, config):
    require_memory_mode(config)
    db = store.db
    action = payload.get('action', 'preview')
    enhanced = payload.get('consolidate', True) is True
    if action == 'propose' and enhanced:
        versions = (payload.get('keep'), payload.get('retire'))
        cards = [card_record(active_version(db, ref)) for ref in versions]
        return _propose(store, session, config, *sorted(cards, key=lambda card: card['id']))
    if action == 'merge':
        keep, retire = payload.get('keep'), payload.get('retire')
        first, second = (card_record(active_version(db, ref)) for ref in (keep, retire))
        if 'probe' in first or 'probe' in second or relationship(first, second) != 'duplicate':
            raise RemError('NOT_A_DUPLICATE')
        if db.execute("SELECT 1 FROM rem_general_drafts WHERE state='pending' AND replaces IN (?,?)",
                      (int(keep[2:]), int(retire[2:]))).fetchone():
            raise RemError('PENDING_REVISION')
        withdrawn = inspect_general(store, session, {'id': retire, 'withdraw': True}, config)
        store.audit(session, None, 'dream_merge', keep=keep, retired=retire, withdrawn=withdrawn['id'],
                    reason='matching_claim_scope_method', episodes=[first['episode'], second['episode']])
        return {'kept': keep, 'retired': retire, 'undo': f"/rem restore {retire} {withdrawn['id']}"}
    if action != 'preview':
        raise RemError('BAD_REQUEST')
    cards = list(_approved_cards(db, limit=65))
    pending = {f"gm{row['replaces']}" for row in db.execute(
        "SELECT replaces FROM rem_general_drafts WHERE state='pending' AND replaces IS NOT NULL")}
    eligible = [card for card in cards[:64] if card['id'] not in pending]
    lineages = {card['id']: _lineage(db, card) for card in eligible} if enhanced else {}
    procedures = []
    proposals = []
    for first, second in combinations(eligible, 2):
        relation = relationship(first, second)
        if not relation:
            continue
        metadata = {}
        if enhanced:
            procedure = _procedure(first, second, lineages)
            if procedure:
                procedures.append(procedure)
            shared = bool(lineages[first['id']][1] & lineages[second['id']][1])
            metadata = {'shared_observation': shared, 'priority': 3 if relation == 'conflicting_readings' else 2 if shared else 1}
        proposals.append({'relation': relation, 'versions': [first['id'], second['id']], **metadata,
                          'episodes': [first['episode'], second['episode']],
                          'inspect': [f"/rem why {card['id']}" for card in (first, second)]})
    proposals.sort(key=lambda item: -item.get('priority', int(item['relation'] == 'conflicting_readings')))
    extra = {}
    if enhanced:
        agenda = _pending_checks(db, eligible)
        extra = {'skills': procedures[:8], 'attention': agenda[:12]}
        store.audit(session, None, 'dream_preview', ranked=agenda[:12], pairs=len(proposals), skills=len(procedures))
    return {'reviewed': len(eligible), 'more_cards': len(cards) > 64, 'total_pairs': len(proposals),
            'proposals': proposals[:20], 'applied': 0, **extra}
