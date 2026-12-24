"""python -m load.scale [ROWS]: fill a separate database, then time the two hot queries with and without their index."""
import asyncio
import statistics
import sys
import time

import asyncpg

from app import config, db, setup

QUERIES = {
    "review queue (GET /reviews)": ("disputes_review", """
        SELECT d.id, d.reason, d.message, d.amount_paise, x.action, x.guard_reasons
        FROM disputes d LEFT JOIN decisions x ON x.dispute_id = d.id
        WHERE d.status='pending_review' ORDER BY d.created_at LIMIT 50""", False),
    "recent disputes by customer (every investigation)": ("disputes_customer", """
        SELECT count(*) FROM disputes WHERE customer_id=$1 AND created_at > now() - interval '90 days'""", True),
}


def bench_url() -> str:
    base, _, query = config.DATABASE_URL.partition("?")
    return base.rsplit("/", 1)[0] + "/recourse_scale" + (f"?{query}" if query else "")


async def fill(rows: int) -> None:
    admin = await asyncpg.connect(config.DATABASE_URL)
    await admin.execute("DROP DATABASE IF EXISTS recourse_scale WITH (FORCE)")
    await admin.execute("CREATE DATABASE recourse_scale")
    await admin.close()
    config.DATABASE_URL = bench_url()
    await setup.migrate()
    conn = await asyncpg.connect(config.DATABASE_URL)
    await conn.execute("SET synchronous_commit = off")
    # One dispute in 100 is waiting for review; customers have about 5 disputes each over a year.
    await conn.execute(f"""
        INSERT INTO payments(id, customer_id, merchant_id, amount_paise, delivery_status)
        SELECT md5('p' || i)::uuid, 'c' || i % {rows // 5}, 'm' || i % 500, 49900, 'lost' FROM generate_series(1, {rows}) i""")
    await conn.execute(f"""
        INSERT INTO disputes(id, payment_id, customer_id, reason, message, amount_paise, status, created_at)
        SELECT md5('d' || i)::uuid, md5('p' || i)::uuid, 'c' || i % {rows // 5}, 'not_delivered', 'My parcel never arrived', 49900,
               CASE WHEN i % 100 = 0 THEN 'pending_review' ELSE 'refunded' END, now() - random() * interval '365 days'
        FROM generate_series(1, {rows}) i""")
    await conn.execute(f"""
        INSERT INTO decisions(dispute_id, provider, action, confidence, rationale, clauses, guard_reasons, evidence)
        SELECT md5('d' || i)::uuid, 'rules', 'refund', 0.95, 'ok', '{{ND-1}}', '{{}}', '{{}}' FROM generate_series(1, {rows}) i""")
    await conn.execute("VACUUM ANALYZE")
    await conn.close()


async def timed(pool, sql: str, by_customer: bool, runs: int) -> tuple[float, float]:
    times = []
    for i in range(runs + 5):
        args = [f"c{(i * 7919) % 1000}"] if by_customer else []
        started = time.perf_counter()
        await pool.fetch(sql, *args)
        times.append((time.perf_counter() - started) * 1000)
    times = sorted(times[5:])  # the first five warm the cache for both variants
    return statistics.median(times), times[int(len(times) * 0.95)]


async def main(rows: int) -> None:
    started = time.monotonic()
    await fill(rows)
    print(f"filled {rows:,} disputes in {time.monotonic() - started:.0f} s", flush=True)
    pool = await db.connect_pool(2)
    for name, (index, sql, by_customer) in QUERIES.items():
        with_index = await timed(pool, sql, by_customer, 300)
        definition = await pool.fetchval("SELECT indexdef FROM pg_indexes WHERE indexname=$1", index)
        await pool.execute(f"DROP INDEX {index}")
        without = await timed(pool, sql, by_customer, 40)
        await pool.execute(definition)
        print(f"{name}\n  without index: median {without[0]:.1f} ms, p95 {without[1]:.1f} ms"
              f"\n  with index:    median {with_index[0]:.2f} ms, p95 {with_index[1]:.2f} ms", flush=True)
    await pool.close()

asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 1_000_000))
