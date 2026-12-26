import math
import re
from collections import Counter

SEMANTIC_THRESHOLD = 0.78
SEMANTIC_MARGIN = 0.08
ROUTE_LIMIT = 12
RRF_CONSTANT = 60
BM25_K1 = 1.2
BM25_B = 0.75

STOP_WORDS = set("""
    and are can could did does for from has have how into may our please should
    still than that the their them then there these this use was were what when
    where which who will with would you your check confirm inspect read rerun
    current result results tool version before after again project
    an as at be by if in is it of on or so to up via using instead
""".split())
LEGACY_STOP_WORDS = {"the", "and", "for", "can", "how", "with", "this", "that", "please", "what", "when"}
IDENTIFIER = re.compile(
    r"(?<![\w./-])(?:--[a-z][a-z0-9-]*|[a-z_][a-z0-9_-]*(?:[./][a-z0-9_-]+)+"
    r"|[a-z][a-z0-9]*_[a-z0-9_]+|[a-z]{2,}-?\d{2,})(?![\w/-]|\.[\w])", re.ASCII
)
EDITORIAL = re.compile(
    r"\b(?:edit|fix|rename|update|rewrite|change|correct)\b.*\b(?:heading|title|spelling|capitalization|credits?|acknowledgments?)\b"
    r"|(?:改|更新|修正|修改|调整).*(?:标题|拼写|大小写|致谢)", re.I | re.S
)
OBSERVATION = re.compile(r"\b(?:default|defaults|measured?|observed?|verify|verifying|check|test)\b|默认|测量|核验|检查", re.I)
TASK_SEPARATOR = re.compile(r"[;；。？！!?\n]|\.(?=\s|$)|\s+(?:and|then|also)\s+(?=\w)|[，,]|并(?:且|同时)?(?=测量|核验|检查)", re.I)
TECHNICAL_ACTION = re.compile(r"\b(?:measure|verify|check|test|inspect|run|build|implement|diagnose|explain|what|how)\b|测量|核验|检查|运行|构建|怎么|什么", re.I)
IMPLICIT_SETTING = re.compile(r"\bwithout (?:any )?explicit (?:settings?|configuration|overrides?)\b|未显式(?:设置|配置)|没有显式(?:设置|配置)", re.I)
COMPONENT_VERSION = re.compile(
    r"(?<![\w./-])([a-z][\w.-]*)[ \t]+(?:version[ \t:]+)?v?(\d+(?:\.\d+){1,3})(?![\w-]|\.\w)", re.I
)


def component_versions(text):
    versions = {}
    for name, number in COMPONENT_VERSION.findall(text.casefold()):
        if name not in STOP_WORDS:
            versions.setdefault(name, set()).add(tuple(number.split(".")))
    return versions


def scope_conflicts(requested, scope):
    if not requested:
        return False
    recorded = component_versions(scope)
    for name in requested.keys() & recorded.keys():
        if len(requested[name]) != 1 or len(recorded[name]) != 1:
            continue  # Comparisons and migrations can legitimately need both versions.
        current, prior = next(iter(requested[name])), next(iter(recorded[name]))
        if any(left != right for left, right in zip(current, prior)):
            return True
    return False


def tokens(text, stop_words):
    words = re.findall(r"[a-z0-9_][a-z0-9_./-]*|[\u3400-\u9fff]+", text.casefold())
    for word in words:
        if "\u3400" <= word[0] <= "\u9fff":
            yield from (word[index:index + 2] for index in range(len(word) - 1))
        else:
            word = word.rstrip("./-")
            if len(word) >= 2 and word not in stop_words:
                yield word


def terms(text, stop_words=LEGACY_STOP_WORDS):
    return set(tokens(text, stop_words))


def candidate_routes(query, cards, semantic=(), threshold=SEMANTIC_THRESHOLD, margin=SEMANTIC_MARGIN):
    """Fuse independent rankings and mark which candidates can be used without a relevance model."""
    if not cards or not query.strip():
        return []
    query_terms = terms(query, STOP_WORDS)
    query_ids = set(IDENTIFIER.findall(query.casefold()))
    requested = component_versions(query)
    clauses = TASK_SEPARATOR.split(query)
    editorial_only = any(EDITORIAL.search(clause) for clause in clauses) and not any(
        TECHNICAL_ACTION.search(clause) for clause in clauses if not EDITORIAL.search(clause)
    )
    excluded = {ref for ref, card in cards.items() if scope_conflicts(requested, card.get("scope", ""))
                or (editorial_only and not EDITORIAL.search(card["statement"]))}
    identifiers, documents, cue_sets, statements, procedures = {}, {}, {}, {}, {}
    for ref, card in cards.items():
        if ref in excluded:
            continue
        cues = card["terms"] + card.get("previous_terms", [])
        cue_sets[ref] = terms(" ".join(cues), STOP_WORDS)
        statement = card["statement"]
        scope = card.get("scope", "")
        aliases = ("default", "默认") if IMPLICIT_SETTING.search(statement + " " + scope) else ()
        decision = card.get("decision", "")
        statements[ref] = terms(statement, STOP_WORDS) | terms(decision, STOP_WORDS) | set(aliases)
        procedures[ref] = terms(card.get("verify", ""), STOP_WORDS)
        document = " ".join([statement, decision, scope, card.get("verify", ""), *cues, *aliases])
        documents[ref] = Counter(tokens(document, STOP_WORDS))
        card_ids = set(IDENTIFIER.findall(document.casefold()))
        if query_ids & card_ids:
            identifiers[ref] = sorted(query_ids & card_ids)

    lengths = {ref: counts.total() for ref, counts in documents.items()}
    average_length = sum(lengths.values()) / max(len(documents), 1) or 1
    frequency = Counter(term for counts in documents.values() for term in query_terms & counts.keys())
    idf = {term: math.log1p((len(documents) - df + 0.5) / (df + 0.5)) for term, df in frequency.items()}
    bm25 = {}
    for ref, counts in documents.items():
        denominator = BM25_K1 * (1 - BM25_B + BM25_B * lengths[ref] / average_length)
        hits = sorted(query_terms & counts.keys())
        if hits:
            bm25[ref] = sum(idf[term] * counts[term] * (BM25_K1 + 1) / (counts[term] + denominator)
                            for term in hits)
    dense = sorted(((ref, score) for ref, score in semantic if ref in documents), key=lambda item: -item[1])
    ordered = {
        "identifier": sorted(identifiers, key=lambda ref: -len(identifiers[ref]))[:ROUTE_LIMIT],
        "bm25": sorted(bm25, key=bm25.__getitem__, reverse=True)[:ROUTE_LIMIT],
        "semantic": [ref for ref, _ in dense[:ROUTE_LIMIT]],
    }
    routes = {name: {ref: index for index, ref in enumerate(order, 1)} for name, order in ordered.items()}
    ranks = Counter()
    for route in routes.values():
        for ref, index in route.items():
            ranks[ref] += 1 / (RRF_CONSTANT + index)

    # Without a relevance model, a well-separated semantic group can fill
    # multiple slots. Near ties in a weak group should leave the context empty.
    semantic_cutoff = 0
    for index, (_, score) in enumerate(dense[:ROUTE_LIMIT]):
        if score < threshold:
            break
        if len(dense) == 1 or (index + 1 < len(dense) and score - dense[index + 1][1] >= margin):
            semantic_cutoff = index + 1
    confident = {ref for ref, _ in dense[:semantic_cutoff]}

    output = []
    for ref in sorted(ranks, key=lambda ref: (-ranks[ref], ref not in identifiers)):
        cue_hits = query_terms & cue_sets[ref]
        claim_hits = query_terms & statements[ref]
        matched = cue_hits | claim_hits | set(identifiers.get(ref, []))
        lookup = bool(matched) and query_terms <= matched
        short_lookup = len(query_terms) <= 2 and any(frequency[term] <= 2 for term in cue_hits)
        procedural = bool(cue_hits and OBSERVATION.search(query) and (query_terms & procedures[ref]) - cue_hits)
        text_relevant = bool(ref in identifiers or lookup or short_lookup or procedural or len(cue_hits | claim_hits) >= 2)
        # Long reports accumulate incidental matches across unrelated sentences.
        # Require a concrete cue phrase or broad cue coverage for lexical fallback.
        if text_relevant and len(query_terms) >= 8 and ref not in identifiers and cue_sets[ref]:
            cues = cards[ref]["terms"] + cards[ref].get("previous_terms", [])
            phrase = any(len(terms(cue, STOP_WORDS)) >= 2 and re.search(
                rf"(?<![a-z0-9_]){re.escape(cue.casefold())}(?![a-z0-9_])", query.casefold()
            ) for cue in cues)
            coverage = len(cue_hits) / len(cue_sets[ref])
            default_lookup = bool(cue_hits - {"default", "默认"}) and bool(claim_hits & {"default", "默认"})
            text_relevant = phrase or default_lookup or (coverage >= 0.5 and bool(claim_hits))
        output.append((ref, {
            "matched": sorted(matched),
            "routes": [name for name, route in routes.items() if ref in route],
            "route_ranks": {name: route[ref] for name, route in routes.items() if ref in route},
            "eligible": text_relevant or ref in confident,
            "excluded": False,
        }))
    # The custom ranker can also receive recent notes outside the ranked routes.
    output.extend((ref, {"eligible": False, "excluded": True}) for ref in cards if ref in excluded)
    return output
