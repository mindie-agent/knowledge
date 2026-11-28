"""[Role] Graded query navigation and related reference summaries.

[Invariants] Reference candidates are ranked by text and never mounted as rules.
[Timeouts & Locks] In-memory ranking on the loaded index; no I/O or locks.
[Side-Effect Policy] Build response dictionaries without mutating the index.
"""
from __future__ import annotations

import heapq

from .units import canonical


def card_for(index, applicability, explore_disabled, ident, *, score, route, ready, missing):
    unit = index.units[ident]
    card = {"id": ident, "revision": unit.revision,
            "title": unit.metadata["title"], "tier": unit.metadata["tier"],
            "category": unit.metadata["category"],
            "evidence_strength": unit.metadata["evidence_strength"],
            "status": unit.status, "superseded_by": unit.superseded_by,
            "domain_path": unit.metadata["domain_path"],
            "match_status": {"matched": "matched", "mismatch": "mismatched",
                             "unknown": "condition_unknown"}[applicability[ident].status],
            "ready_to_apply": ready,
            "conditions_matched": applicability[ident].status == "matched",
            "missing_conditions": missing,
            "inherits_from": [
                parent for parent in unit.metadata["inherits_from"]
                if not (explore_disabled and index.units[parent].metadata["tier"] == "L4")
            ],
            "body_token_estimate": token_estimate(unit.body),
            "closure_token_estimate": token_estimate(unit.body) + sum(
                token_estimate(index.units[parent].body) for parent in index.closure[ident]),
            "route": route, "score": score}
    if missing:
        unit_conds = unit.metadata["conditions"]
        card["required_conditions"] = {k: unit_conds[k] for k in missing if k in unit_conds}
    return card


def token_estimate(body: str) -> int:
    """Conservative UTF-8/4 estimate, explicitly not a model tokenizer count."""
    return (len(body.encode("utf-8")) + 3) // 4


def reference_cards(index, applicability, score_for, domain_path, mode, limit,
                    explore_disabled, make_card, payload, token_budget):
    """Select bounded, relevant summaries outside the applicable result stream."""
    def ranked():
        for ident, status in applicability.items():
            unit = index.units[ident]
            if status.status != "mismatch" or unit.status != "active":
                continue
            tier = unit.metadata["tier"]
            if ((tier == "L4" and (explore_disabled or mode != "explore"))
                    or (tier == "L3" and mode == "explore")):
                continue
            score = score_for(ident)
            if score > 0:
                path = unit.metadata["domain_path"]
                preferred = domain_path and (path == domain_path or path.startswith(domain_path + "/"))
                yield (-score * (1.1 if preferred else 1), ident,
                       "preferred_domain" if preferred else "cross_directory")

    cards = []
    for score, ident, route in heapq.nsmallest(min(limit, 5), ranked()):
        card = make_card(ident, score=-score, route=route, ready=False, missing=[])
        card["conditions"] = index.units[ident].metadata["conditions"]
        card["applicability"] = applicability[ident].to_dict()
        trial = cards + [card]
        if token_estimate(canonical({**payload, "reference_cards": trial})) <= token_budget:
            cards = trial
    return cards
