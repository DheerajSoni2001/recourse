import json

import asyncpg

from . import config


async def _init(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def connect_pool(size: int = 10) -> asyncpg.Pool:
    return await asyncpg.create_pool(config.DATABASE_URL, min_size=2, max_size=size, init=_init)
