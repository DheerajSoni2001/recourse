"""Investigation graph: gather records -> retrieve policy -> propose -> guard."""
from typing import TypedDict

import asyncpg
from langgraph.graph import END, START, StateGraph

from . import guard
from .llm import ModelUnavailable, Proposal


class State(TypedDict, total=False):
    dispute_id: str
    evidence: dict
    clauses: list[dict]
    proposal: dict
    provider: str
    guard_reasons: list[str]


CLAUSE_PREFIX = {"not_delivered": "ND", "duplicate_charge": "DC", "returned": "RT", "damaged": "DM", "other": "OT"}


async def retrieve(conn, reason: str, message: str) -> list[dict]:
    """Clauses for the stated reason always come first, then full-text matches on the message.

    Search alone is not enough: "other" is an English stop word, so it matched nothing.
    """
    rows = await conn.fetch(
        """WITH q AS (SELECT string_agg(quote_literal(w), ' | ')::tsquery AS query
                      FROM unnest(tsvector_to_array(to_tsvector('english', $1))) w)
           SELECT id, body FROM policy_clauses, q WHERE id LIKE $2 || '-%' OR search @@ query
           ORDER BY id LIKE $2 || '-%' DESC, ts_rank(search, query) DESC NULLS LAST, id LIMIT 5""",
        message, CLAUSE_PREFIX[reason])
    return [dict(r) for r in rows]


def build(pool: asyncpg.Pool, provider):
    async def gather(state: State) -> State:
        async with pool.acquire() as conn:
            dispute = await conn.fetchrow(
                "SELECT payment_id, customer_id, reason, message, amount_paise FROM disputes WHERE id=$1",
                state["dispute_id"])
            payment = await conn.fetchrow(
                "SELECT amount_paise, refunded_paise, delivery_status, captures FROM payments WHERE id=$1",
                dispute["payment_id"])
            recent = await conn.fetchval(
                "SELECT count(*) FROM disputes WHERE customer_id=$1 AND id<>$2 "
                "AND created_at > now() - interval '90 days'", dispute["customer_id"], state["dispute_id"])
        evidence = {"dispute": {k: dispute[k] for k in ("reason", "message", "amount_paise")},
                    "payment": dict(payment), "recent_disputes": recent}
        return {"evidence": evidence}

    async def policy(state: State) -> State:
        dispute = state["evidence"]["dispute"]
        async with pool.acquire() as conn:
            return {"clauses": await retrieve(conn, dispute["reason"], dispute["message"])}

    async def propose(state: State) -> State:
        try:
            proposal, name = await provider.propose(state["evidence"], state["clauses"]), provider.name
        except ModelUnavailable as exc:  # fail safe: a person decides
            proposal, name = Proposal(action="escalate", confidence=0, clauses=[],
                                      rationale=f"Model unavailable ({exc}); needs a person."), "fallback"
        return {"proposal": proposal.model_dump(), "provider": name}

    async def guarded(state: State) -> State:
        retrieved = {c["id"] for c in state["clauses"]}
        return {"guard_reasons": guard.check(state["proposal"], state["evidence"], retrieved)}

    graph = StateGraph(State)
    steps = [("gather", gather), ("policy", policy), ("propose", propose), ("guard", guarded)]
    previous = START
    for name, step in steps:
        graph.add_node(name, step)
        graph.add_edge(previous, name)
        previous = name
    graph.add_edge(previous, END)
    return graph.compile()
