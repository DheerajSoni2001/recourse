"""Apply migrations, load the refund policy and create Kafka topics. Safe to run repeatedly."""
import asyncio
from pathlib import Path

import asyncpg
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import TopicAlreadyExistsError

from . import config

ROOT = Path(__file__).parent.parent


async def migrate() -> None:
    conn = await asyncpg.connect(config.DATABASE_URL)
    try:
        await conn.execute("SELECT pg_advisory_lock(7201)")
        await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY)")
        for path in sorted((ROOT / "migrations").glob("*.sql")):
            async with conn.transaction():
                if not await conn.fetchval("SELECT 1 FROM schema_migrations WHERE name=$1", path.name):
                    await conn.execute(path.read_text())
                    await conn.execute("INSERT INTO schema_migrations VALUES ($1)", path.name)
        for line in (ROOT / "policies/refund_policy.md").read_text().splitlines():
            if ":" in line:
                clause, body = line.split(":", 1)
                await conn.execute(
                    "INSERT INTO policy_clauses(id, body) VALUES ($1,$2) "
                    "ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body", clause.strip(), body.strip())
    finally:
        await conn.close()


async def topics() -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=config.KAFKA_BOOTSTRAP)
    await admin.start()
    try:
        for name in (config.TOPIC_OPENED, config.TOPIC_RESOLVED, config.TOPIC_DEAD):
            try:
                await admin.create_topics([NewTopic(name, config.PARTITIONS, 1)])
            except TopicAlreadyExistsError:
                pass
    finally:
        await admin.close()


async def main() -> None:
    await migrate()
    await topics()


if __name__ == "__main__":
    asyncio.run(main())
