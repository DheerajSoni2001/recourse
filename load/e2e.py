"""python -m load.e2e [COUNT]: drive the whole running system over HTTP, through Kafka, then audit the money.

Every request is sent twice with the same Idempotency-Key. CI kills the workers while this runs.
"""
import asyncio
import os
import sys
import time
import uuid

import httpx

from app import auth, db

API = os.getenv("API_URL", "http://api:8000")


async def main(count: int) -> None:
    pool, run = await db.connect_pool(4), uuid.uuid4().hex[:8]
    payments = [(uuid.uuid4(), f"e2e-{run}-{i}", ("lost", "delivered", "returned")[i % 3]) for i in range(count)]
    await pool.executemany("INSERT INTO payments(id, customer_id, merchant_id, amount_paise, delivery_status) "
                           "VALUES ($1,$2,'e2e',49900,$3)", payments)
    gate, started = asyncio.Semaphore(20), time.monotonic()
    async with httpx.AsyncClient(base_url=API, timeout=30) as client:
        async def open_twice(payment, customer):
            headers = {"Authorization": f"Bearer {auth.issue(customer, 'customer')}", "Idempotency-Key": f"e2e-{payment}"}
            body = {"payment_id": str(payment), "reason": "not_delivered", "message": "never arrived", "amount_paise": 49900}
            async with gate:
                first, second = [await client.post("/disputes", json=body, headers=headers) for _ in range(2)]
            assert first.status_code == second.status_code == 202, (first.text, second.text)
            assert first.json() == second.json()
        await asyncio.gather(*(open_twice(p, c) for p, c, _ in payments))
    print(f"opened {count} disputes ({2 * count} requests) in {time.monotonic() - started:.1f} s", flush=True)
    like = f"e2e-{run}-%"
    while waiting := await pool.fetchval(
            "SELECT count(*) FROM disputes WHERE customer_id LIKE $1 AND status='investigating'", like):
        if time.monotonic() - started > 180:
            sys.exit(f"FAIL {waiting} disputes were never decided")
        await asyncio.sleep(0.5)
    print(f"all decided after {time.monotonic() - started:.1f} s")
    checks = {
        "lost parcels not refunded exactly once": """SELECT count(*) FROM payments WHERE customer_id LIKE $1
            AND delivery_status='lost' AND refunded_paise <> 49900""",
        "refunds the records do not support": """SELECT count(*) FROM payments WHERE customer_id LIKE $1
            AND delivery_status<>'lost' AND refunded_paise <> 0""",
        "refunds without exactly two ledger lines": """SELECT count(*) FROM disputes d WHERE customer_id LIKE $1
            AND status='refunded' AND (SELECT count(*) FROM ledger_entries WHERE txn_id=d.id) <> 2""",
        "extra disputes": f"SELECT count(*) - {count} FROM disputes WHERE customer_id LIKE $1",
    }
    wrong = {name: await pool.fetchval(sql, like) for name, sql in checks.items()}
    wrong["ledger total"] = await pool.fetchval("SELECT coalesce(sum(amount_paise), 0) FROM ledger_entries")
    for name, value in wrong.items():
        print(f"{'FAIL' if value else 'ok  '} {name}: {value}")
    await pool.close()
    sys.exit(any(wrong.values()))

asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 300))
