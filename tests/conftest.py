"""Tests use a real PostgreSQL and Redis, in a separate database that is recreated each run."""
import uuid

import asyncpg
import pytest

from app import agent, auth, config, db, llm, setup

ADMIN_URL = config.DATABASE_URL
config.DATABASE_URL = ADMIN_URL.rsplit("/", 1)[0] + "/recourse_test"
config.RATE_LIMIT_PER_MINUTE = 1000


@pytest.fixture(scope="session")
async def pool():
    admin = await asyncpg.connect(ADMIN_URL)
    await admin.execute("DROP DATABASE IF EXISTS recourse_test WITH (FORCE)")
    await admin.execute("CREATE DATABASE recourse_test")
    await admin.close()
    await setup.migrate()
    await setup.migrate()  # must be safe to run twice
    pool = await db.connect_pool(20)
    yield pool
    await pool.close()


@pytest.fixture(scope="session")
async def client(pool):
    import httpx

    from app.api import app
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            yield c


@pytest.fixture
def graph(pool):
    return agent.build(pool, llm.RulesProvider())


@pytest.fixture
def make_payment(pool):
    async def make(delivery="lost", captures=1, amount=49_900, customer=None):
        customer = customer or f"c-{uuid.uuid4()}"
        payment_id = uuid.uuid4()
        await pool.execute(
            "INSERT INTO payments(id, customer_id, merchant_id, amount_paise, delivery_status, captures) "
            "VALUES ($1,$2,'m1',$3,$4,$5)", payment_id, customer, amount, delivery, captures)
        return customer, payment_id
    return make


@pytest.fixture
def headers():
    def make(user, role="customer", key=None):
        return {"Authorization": f"Bearer {auth.issue(user, role)}", "Idempotency-Key": key or str(uuid.uuid4())}
    return make
