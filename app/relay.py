"""Transactional outbox relay: publishes committed events to Kafka at least once, in order."""
import asyncio
import logging

from aiokafka import AIOKafkaProducer

from . import config, db

log = logging.getLogger("relay")


async def publish_batch(pool, producer, limit: int = 500) -> int:
    async with pool.acquire() as conn, conn.transaction():
        # One active relay at a time keeps ordering; a second replica is a hot standby.
        if not await conn.fetchval("SELECT pg_try_advisory_xact_lock(7202)"):
            return 0
        rows = await conn.fetch(
            "SELECT id, topic, key, payload::text AS body FROM outbox WHERE published_at IS NULL "
            "ORDER BY seq LIMIT $1", limit)
        if rows:
            # If we crash after sending but before commit, events are sent again and the worker dedupes them.
            sent = [await producer.send(r["topic"], r["body"].encode(), key=r["key"].encode(),
                                        headers=[("event_id", str(r["id"]).encode())]) for r in rows]
            await asyncio.gather(*sent)
            await conn.execute("UPDATE outbox SET published_at=now() WHERE id = ANY($1)", [r["id"] for r in rows])
        return len(rows)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    pool = await db.connect_pool(2)
    producer = AIOKafkaProducer(bootstrap_servers=config.KAFKA_BOOTSTRAP, acks="all", enable_idempotence=True)
    await producer.start()
    log.info("relay started")
    try:
        while True:
            if not await publish_batch(pool, producer):
                await asyncio.sleep(0.05)
    finally:
        await producer.stop()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
