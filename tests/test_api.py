import asyncio
import time
import uuid

import jwt

from app import config
from tests.test_money import body, opened


async def test_auth_and_roles(client, headers):
    assert (await client.get("/reviews")).status_code in (401, 403)
    assert (await client.get("/reviews", headers=headers("c"))).status_code == 403
    assert (await client.get("/reviews", headers=headers("r", "reviewer"))).status_code == 200
    for claims, secret in [({"sub": "r", "role": "reviewer", "exp": time.time() + 60}, "x" * 32),
                           ({"sub": "r", "role": "reviewer", "exp": time.time() - 60}, config.JWT_SECRET),
                           ({"sub": "r", "role": "reviewer"}, config.JWT_SECRET)]:
        bad = {"Authorization": "Bearer " + jwt.encode(claims, secret, "HS256")}
        assert (await client.get("/reviews", headers=bad)).status_code == 401


async def test_customers_cannot_see_or_dispute_what_is_not_theirs(client, make_payment, headers):
    customer, payment_id = await make_payment()
    assert (await client.post("/disputes", json=body(payment_id), headers=headers("thief"))).status_code == 404
    dispute_id = await opened(client, headers, customer, payment_id)
    assert (await client.get(f"/disputes/{dispute_id}", headers=headers("thief"))).status_code == 404
    mine = await client.get(f"/disputes/{dispute_id}", headers=headers(customer))
    assert mine.status_code == 200 and "decision" not in mine.json()


async def test_bad_input(client, make_payment, headers):
    customer, payment_id = await make_payment()
    for change in ({"amount_paise": 0}, {"amount_paise": -5}, {"reason": "nope"}, {"message": ""}, {"payment_id": "x"}):
        r = await client.post("/disputes", json=body(payment_id) | change, headers=headers(customer))
        assert r.status_code == 422
    too_much = await client.post("/disputes", json=body(payment_id, amount=49_901), headers=headers(customer))
    assert too_much.status_code == 409


async def test_rate_limit(client, headers, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_PER_MINUTE", 5)
    h = headers(f"spam-{uuid.uuid4()}")
    codes = [(await client.post("/disputes", json=body(uuid.uuid4()), headers=h)).status_code for _ in range(7)]
    assert codes == [404] * 5 + [429] * 2


async def test_hung_redis_does_not_block_customers(client, make_payment, headers):
    from app.api import app

    async def hang(**_):
        await asyncio.sleep(60)
    customer, payment_id = await make_payment()
    real, app.state.bucket = app.state.bucket, hang
    try:
        started = time.monotonic()
        await opened(client, headers, customer, payment_id)
        assert time.monotonic() - started < 2
    finally:
        app.state.bucket = real
