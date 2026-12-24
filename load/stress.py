"""python -m load.stress [DISPUTES]: deliver every event 5 times at once with random crashes, then audit the money.

Runs the real investigation and refund code on a real PostgreSQL in its own database. Kafka is not involved:
this script plays the part of a broker that redelivers events and a worker that dies before committing.
"""
import asyncio
import random
import sys
import time
import uuid

import asyncpg

from app import agent, config, db, llm, service, setup

DELIVERIES, CRASH_RATE = 5, 0.2


async def main(count: int) -> None:
    admin_url = config.DATABASE_URL
    base, _, query = admin_url.partition("?")
    config.DATABASE_URL = base.rsplit("/", 1)[0] + "/recourse_stress" + (f"?{query}" if query else "")
    admin = await asyncpg.connect(admin_url)
    await admin.execute("DROP DATABASE IF EXISTS recourse_stress WITH (FORCE)")
    await admin.execute("CREATE DATABASE recourse_stress")
    await admin.close()
    await setup.migrate()
    pool = await db.connect_pool(20)
    graph, rng, crashes = agent.build(pool, llm.RulesProvider()), random.Random(7), 0
    events = []
    for i in range(count):
        payment = uuid.uuid4()
        await pool.execute("INSERT INTO payments(id, customer_id, merchant_id, amount_paise, delivery_status) "
                           "VALUES ($1,$2,'m',49900,'lost')", payment, f"s{i}")
        async with pool.acquire() as conn, conn.transaction():
            dispute, _ = await service.open_dispute(conn, f"s{i}", f"stress-{i}", {
                "payment_id": payment, "reason": "not_delivered", "message": "never arrived", "amount_paise": 49900})
        events.append((await pool.fetchval("SELECT id FROM outbox WHERE key=$1", str(dispute)), str(dispute)))
    deliveries = events * DELIVERIES
    rng.shuffle(deliveries)
    gate = asyncio.Semaphore(40)

    async def deliver(event, dispute):
        nonlocal crashes
        async with gate:
            while True:
                result = await graph.ainvoke({"dispute_id": dispute})
                try:
                    async with pool.acquire() as conn, conn.transaction():
                        await service.record_outcome(conn, event, dispute, result)
                        if rng.random() < CRASH_RATE:
                            raise RuntimeError("simulated crash before commit")
                    return
                except RuntimeError:
                    crashes += 1

    started = time.monotonic()
    await asyncio.gather(*(deliver(*d) for d in deliveries))
    seconds = time.monotonic() - started
    refunded = await pool.fetchval("SELECT count(*) FROM disputes WHERE status='refunded'")
    wrong = await pool.fetchval("SELECT count(*) FROM payments WHERE refunded_paise <> 49900")
    entries, total = await pool.fetchrow("SELECT count(*), sum(amount_paise) FROM ledger_entries")
    print(f"{count} disputes, {len(deliveries)} deliveries, {crashes} simulated crashes, {seconds:.1f} s")
    print(f"refunded once: {refunded}, wrong amounts: {wrong}, ledger entries: {entries}, ledger sum: {total}")
    await pool.close()
    sys.exit(not (refunded == count and wrong == 0 and entries == 2 * count and total == 0))

asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1000))
