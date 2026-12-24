"""State changes. Each function runs inside the caller's database transaction."""
import hashlib
import json
import uuid

import asyncpg

from . import config


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


async def emit(conn, topic: str, key: str, payload: dict) -> None:
    await conn.execute("INSERT INTO outbox(id, topic, key, payload) VALUES ($1,$2,$3,$4)",
                       uuid.uuid4(), topic, key, payload)


async def audit(conn, dispute_id, actor: str, event: str, detail: dict | None = None) -> None:
    await conn.execute("INSERT INTO audit_log(dispute_id, actor, event, detail) VALUES ($1,$2,$3,$4)",
                       dispute_id, actor, event, detail or {})


async def open_dispute(conn, customer: str, key: str, body: dict) -> tuple[uuid.UUID, bool]:
    """Create a dispute once per idempotency key. Returns (id, created)."""
    digest = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
    dispute_id = uuid.uuid4()
    # A concurrent request with the same key waits here until the first one commits.
    claimed = await conn.fetchval(
        "INSERT INTO idempotency_keys(customer_id, key, request_hash, dispute_id) VALUES ($1,$2,$3,$4) "
        "ON CONFLICT DO NOTHING RETURNING dispute_id", customer, key, digest, dispute_id)
    if claimed is None:
        row = await conn.fetchrow(
            "SELECT request_hash, dispute_id FROM idempotency_keys WHERE customer_id=$1 AND key=$2", customer, key)
        if row["request_hash"] != digest:
            raise Conflict("Idempotency-Key was already used with a different request")
        return row["dispute_id"], False

    payment = await conn.fetchrow(
        "SELECT amount_paise * captures - refunded_paise AS remaining FROM payments WHERE id=$1 AND customer_id=$2",
        body["payment_id"], customer)
    if payment is None:
        raise NotFound("payment not found")
    if body["amount_paise"] > payment["remaining"]:
        raise Conflict("amount is more than what is left on this payment")
    try:
        await conn.execute(
            "INSERT INTO disputes(id, payment_id, customer_id, reason, message, amount_paise) "
            "VALUES ($1,$2,$3,$4,$5,$6)", dispute_id, body["payment_id"], customer, body["reason"],
            body["message"], body["amount_paise"])
    except asyncpg.UniqueViolationError as exc:
        raise Conflict("this payment already has an open dispute") from exc
    await audit(conn, dispute_id, f"customer:{customer}", "opened")
    await emit(conn, config.TOPIC_OPENED, str(dispute_id), {"dispute_id": str(dispute_id)})
    return dispute_id, True


async def refund(conn, dispute_id, actor: str) -> None:
    """Move the money and close the dispute. Raises Conflict instead of ever over-refunding."""
    dispute = await conn.fetchrow(
        "UPDATE disputes SET status='refunded', resolved_at=now() WHERE id=$1 "
        "AND status IN ('investigating','pending_review') RETURNING payment_id, customer_id, amount_paise",
        dispute_id)
    if dispute is None:
        raise Conflict("dispute is already closed")
    merchant = await conn.fetchval(
        "UPDATE payments SET refunded_paise = refunded_paise + $2 WHERE id=$1 "
        "AND refunded_paise + $2 <= amount_paise * captures RETURNING merchant_id",
        dispute["payment_id"], dispute["amount_paise"])
    if merchant is None:
        raise Conflict("refund would exceed the payment")
    await conn.executemany(
        "INSERT INTO ledger_entries(txn_id, account, amount_paise) VALUES ($1,$2,$3)",
        [(dispute_id, f"merchant:{merchant}", dispute["amount_paise"]),
         (dispute_id, f"customer:{dispute['customer_id']}", -dispute["amount_paise"])])
    await audit(conn, dispute_id, actor, "refunded", {"amount_paise": dispute["amount_paise"]})
    await emit(conn, config.TOPIC_RESOLVED, str(dispute_id), {"dispute_id": str(dispute_id), "status": "refunded"})


async def reject(conn, dispute_id, actor: str, note: str) -> None:
    closed = await conn.fetchval(
        "UPDATE disputes SET status='rejected', resolved_at=now() WHERE id=$1 AND status='pending_review' "
        "RETURNING id", dispute_id)
    if closed is None:
        raise Conflict("dispute is not waiting for review")
    await audit(conn, dispute_id, actor, "rejected", {"note": note})
    await emit(conn, config.TOPIC_RESOLVED, str(dispute_id), {"dispute_id": str(dispute_id), "status": "rejected"})


async def send_to_review(conn, dispute_id, actor: str, reasons: list[str]) -> None:
    moved = await conn.fetchval(
        "UPDATE disputes SET status='pending_review' WHERE id=$1 AND status='investigating' RETURNING id", dispute_id)
    if moved:
        await audit(conn, dispute_id, actor, "sent_to_review", {"reasons": reasons})


async def record_outcome(conn, event_id: uuid.UUID, dispute_id, result: dict) -> bool:
    """Apply an investigation exactly once, even if Kafka delivers the event again."""
    fresh = await conn.fetchval(
        "INSERT INTO processed_events(event_id) VALUES ($1) ON CONFLICT DO NOTHING RETURNING event_id", event_id)
    if fresh is None:
        return False
    proposal = result["proposal"]
    await conn.execute(
        "INSERT INTO decisions(dispute_id, provider, action, confidence, rationale, clauses, guard_reasons, evidence) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8)", dispute_id, result["provider"], proposal["action"],
        proposal["confidence"], proposal["rationale"], proposal["clauses"], result["guard_reasons"], result["evidence"])
    if result["guard_reasons"]:
        await send_to_review(conn, dispute_id, "agent", result["guard_reasons"])
        return True
    try:
        async with conn.transaction():  # savepoint, so a lost race still records the decision
            await refund(conn, dispute_id, "agent")
    except Conflict as exc:
        await send_to_review(conn, dispute_id, "agent", [str(exc)])
    return True
