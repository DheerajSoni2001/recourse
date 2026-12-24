"""Consumes dispute.opened, runs the investigation and applies the result exactly once."""
import asyncio
import json
import logging
import signal
import uuid

import asyncpg
from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from prometheus_client import Counter, Histogram, start_http_server

from . import agent, config, db, service
from .llm import make_provider

log = logging.getLogger("worker")
OUTCOMES = Counter("recourse_outcomes_total", "Investigations by outcome", ["outcome"])
SECONDS = Histogram("recourse_investigation_seconds", "Time to investigate and apply")
ATTEMPTS = 4


async def handle(pool, graph, event_id: uuid.UUID, dispute_id: str) -> None:
    if await pool.fetchval("SELECT 1 FROM processed_events WHERE event_id=$1", event_id):
        OUTCOMES.labels("duplicate").inc()
        return
    with SECONDS.time():
        result = await graph.ainvoke({"dispute_id": dispute_id})  # no transaction held during the model call
        async with pool.acquire() as conn, conn.transaction():
            applied = await service.record_outcome(conn, event_id, dispute_id, result)
    OUTCOMES.labels("duplicate" if not applied else "review" if result["guard_reasons"] else "auto_refund").inc()


async def process(pool, graph, producer, message) -> None:
    event_id = dispute_id = None
    for attempt in range(1, ATTEMPTS + 1):
        try:
            event_id = uuid.UUID(dict(message.headers)["event_id"].decode())
            dispute_id = json.loads(message.value)["dispute_id"]
            return await handle(pool, graph, event_id, dispute_id)
        except (asyncpg.PostgresConnectionError, asyncpg.CannotConnectNowError, OSError):
            raise  # infrastructure is down: do not commit the offset, let the restart retry
        except Exception:
            log.exception("attempt %s failed for dispute %s", attempt, dispute_id)
            if event_id is None or attempt == ATTEMPTS:
                break
            await asyncio.sleep(0.2 * 2 ** attempt)
    await producer.send_and_wait(config.TOPIC_DEAD, message.value, key=message.key, headers=message.headers)
    if dispute_id:
        async with pool.acquire() as conn, conn.transaction():
            await service.send_to_review(conn, dispute_id, "worker", ["automatic investigation failed"])
    OUTCOMES.labels("dead_letter").inc()


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    start_http_server(9100)
    pool = await db.connect_pool(20)
    graph = agent.build(pool, make_provider())
    consumer = AIOKafkaConsumer(config.TOPIC_OPENED, bootstrap_servers=config.KAFKA_BOOTSTRAP, group_id="investigators",
                                enable_auto_commit=False, auto_offset_reset="earliest")
    producer = AIOKafkaProducer(bootstrap_servers=config.KAFKA_BOOTSTRAP, acks="all")
    await producer.start()
    await consumer.start()
    stop = asyncio.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    log.info("worker started")
    try:
        while not stop.is_set():
            batches = await consumer.getmany(timeout_ms=500, max_records=16)
            messages = [m for batch in batches.values() for m in batch]
            if messages:
                await asyncio.gather(*(process(pool, graph, producer, m) for m in messages))
                await consumer.commit()  # only after the whole batch is durable
    finally:
        await consumer.stop()
        await producer.stop()
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
