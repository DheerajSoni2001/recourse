"""Money must stay correct under retries, races and crashes."""
import asyncio
import json
import uuid
from types import SimpleNamespace

import asyncpg
import pytest

from app import service, worker


def body(payment_id, reason="not_delivered", amount=49_900, message="It never arrived"):
    return {"payment_id": str(payment_id), "reason": reason, "amount_paise": amount, "message": message}


async def opened(client, headers, customer, payment_id, **kw):
    r = await client.post("/disputes", json=body(payment_id, **kw), headers=headers(customer))
    assert r.status_code == 202, r.text
    return r.json()["id"]


async def event_for(pool, dispute_id):
    return await pool.fetchval("SELECT id FROM outbox WHERE key=$1 AND topic='dispute.opened'", dispute_id)


async def test_same_key_50_times_at_once_opens_one_dispute(client, pool, make_payment, headers):
    customer, payment_id = await make_payment()
    h = headers(customer)
    replies = await asyncio.gather(*(client.post("/disputes", json=body(payment_id), headers=h) for _ in range(50)))
    assert {r.status_code for r in replies} == {202}
    assert len({r.json()["id"] for r in replies}) == 1
    assert sum("Idempotent-Replay" not in r.headers for r in replies) == 1
    assert await pool.fetchval("SELECT count(*) FROM disputes WHERE payment_id=$1", payment_id) == 1


async def test_same_key_with_different_body_is_refused(client, make_payment, headers):
    customer, payment_id = await make_payment()
    h = headers(customer)
    assert (await client.post("/disputes", json=body(payment_id), headers=h)).status_code == 202
    assert (await client.post("/disputes", json=body(payment_id, amount=100), headers=h)).status_code == 409


async def test_different_keys_at_once_still_open_one_dispute(client, make_payment, headers):
    customer, payment_id = await make_payment()
    replies = await asyncio.gather(*(client.post("/disputes", json=body(payment_id), headers=headers(customer))
                                     for _ in range(20)))
    assert sorted(r.status_code for r in replies) == [202] + [409] * 19


async def test_event_delivered_10_times_refunds_once(client, pool, graph, make_payment, headers):
    customer, payment_id = await make_payment()
    dispute_id = await opened(client, headers, customer, payment_id)
    event = await event_for(pool, dispute_id)
    await asyncio.gather(*(worker.handle(pool, graph, event, dispute_id) for _ in range(10)))
    assert await pool.fetchval("SELECT refunded_paise FROM payments WHERE id=$1", payment_id) == 49_900
    rows = await pool.fetch("SELECT amount_paise FROM ledger_entries WHERE txn_id=$1", uuid.UUID(dispute_id))
    assert sorted(r["amount_paise"] for r in rows) == [-49_900, 49_900]


async def test_crash_before_commit_leaves_nothing_and_retry_succeeds(client, pool, graph, make_payment, headers):
    customer, payment_id = await make_payment()
    dispute_id = await opened(client, headers, customer, payment_id)
    event = await event_for(pool, dispute_id)
    result = await graph.ainvoke({"dispute_id": dispute_id})
    with pytest.raises(RuntimeError):
        async with pool.acquire() as conn, conn.transaction():
            await service.record_outcome(conn, event, dispute_id, result)
            raise RuntimeError("crash")
    assert await pool.fetchval("SELECT refunded_paise FROM payments WHERE id=$1", payment_id) == 0
    await worker.handle(pool, graph, event, dispute_id)
    assert await pool.fetchval("SELECT refunded_paise FROM payments WHERE id=$1", payment_id) == 49_900


async def test_duplicate_charge_refunds_only_the_extra_capture(client, pool, graph, make_payment, headers):
    customer, payment_id = await make_payment(delivery="delivered", captures=2)
    first = await opened(client, headers, customer, payment_id, reason="duplicate_charge")
    await worker.handle(pool, graph, await event_for(pool, first), first)
    second = await opened(client, headers, customer, payment_id, reason="duplicate_charge")
    await worker.handle(pool, graph, await event_for(pool, second), second)
    states = [await pool.fetchval("SELECT status FROM disputes WHERE id=$1", uuid.UUID(d)) for d in (first, second)]
    assert states == ["refunded", "pending_review"]
    assert await pool.fetchval("SELECT refunded_paise FROM payments WHERE id=$1", payment_id) == 49_900


async def test_two_reviewers_at_once_refund_once(client, pool, graph, make_payment, headers):
    customer, payment_id = await make_payment(delivery="delivered")
    dispute_id = await opened(client, headers, customer, payment_id)
    await worker.handle(pool, graph, await event_for(pool, dispute_id), dispute_id)
    vote = {"action": "refund", "note": "Courier confirmed the mistake"}
    replies = await asyncio.gather(*(client.post(f"/reviews/{dispute_id}", json=vote, headers=headers(f"r{i}", "reviewer"))
                                     for i in range(5)))
    assert sorted(r.status_code for r in replies) == [200, 409, 409, 409, 409]
    assert await pool.fetchval("SELECT refunded_paise FROM payments WHERE id=$1", payment_id) == 49_900


async def test_database_refuses_bad_money(pool, make_payment):
    _, payment_id = await make_payment()
    with pytest.raises(asyncpg.CheckViolationError):
        await pool.execute("UPDATE payments SET refunded_paise = amount_paise + 1 WHERE id=$1", payment_id)
    with pytest.raises(asyncpg.RaiseError, match="not balanced"):
        await pool.execute("INSERT INTO ledger_entries(txn_id, account, amount_paise) VALUES ($1,'x',5)", uuid.uuid4())
    async with pool.acquire() as conn, conn.transaction():
        await conn.executemany("INSERT INTO ledger_entries(txn_id, account, amount_paise) VALUES ($1,$2,$3)",
                               [(payment_id, "a", 5), (payment_id, "b", -5)])
    with pytest.raises(asyncpg.RaiseError, match="append-only"):
        await pool.execute("DELETE FROM ledger_entries WHERE txn_id=$1", payment_id)


async def test_reviewer_can_reject_and_no_money_moves(client, pool, graph, make_payment, headers):
    customer, payment_id = await make_payment(delivery="delivered")
    dispute_id = await opened(client, headers, customer, payment_id)
    await worker.handle(pool, graph, await event_for(pool, dispute_id), dispute_id)
    desk = headers("r1", "reviewer")
    vote = {"action": "reject", "note": "Courier photo shows delivery"}
    assert (await client.post(f"/reviews/{dispute_id}", json=vote, headers=desk)).status_code == 200
    assert (await client.post(f"/reviews/{dispute_id}", json=vote, headers=desk)).status_code == 409
    seen = (await client.get(f"/disputes/{dispute_id}", headers=desk)).json()
    assert seen["status"] == "rejected"
    assert [h["event"] for h in seen["history"]] == ["opened", "sent_to_review", "rejected"]
    assert await pool.fetchval("SELECT refunded_paise FROM payments WHERE id=$1", payment_id) == 0


async def test_event_that_keeps_failing_goes_to_a_person(client, pool, make_payment, headers, monkeypatch):
    class BrokenGraph:
        calls = 0

        async def ainvoke(self, _):
            self.calls += 1
            raise ValueError("bug")

    class Producer:
        sent = []

        async def send_and_wait(self, topic, value, key, headers):
            self.sent.append(topic)

    async def no_wait(_):
        return None
    customer, payment_id = await make_payment()
    dispute_id = await opened(client, headers, customer, payment_id)
    event = await event_for(pool, dispute_id)
    message = SimpleNamespace(headers=[("event_id", str(event).encode())], key=b"k",
                              value=json.dumps({"dispute_id": dispute_id}).encode())
    monkeypatch.setattr(worker.asyncio, "sleep", no_wait)
    broken, producer = BrokenGraph(), Producer()
    await worker.process(pool, broken, producer, message)
    assert broken.calls == worker.ATTEMPTS and producer.sent == ["dispute.dead"]
    assert await pool.fetchval("SELECT status FROM disputes WHERE id=$1", uuid.UUID(dispute_id)) == "pending_review"
