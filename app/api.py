import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import redis.asyncio as redis
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from . import auth, config, db, service

log = logging.getLogger("api")

# Atomic token bucket: refills continuously, so there is no burst at a window edge.
TOKEN_BUCKET = """
local cap = tonumber(ARGV[1])
local t = redis.call('TIME'); local now = t[1] + t[2] / 1000000
local b = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = math.min(cap, (tonumber(b[1]) or cap) + (now - (tonumber(b[2]) or now)) * cap / 60)
local ok = tokens >= 1
if ok then tokens = tokens - 1 end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'at', now)
redis.call('EXPIRE', KEYS[1], 120)
return ok and 1 or 0
"""


async def within_rate_limit(app: FastAPI, user_id: str) -> bool:
    """If Redis is slow or down we let the request through: a cache problem must not block customers."""
    if not config.RATE_LIMIT_PER_MINUTE:
        return True
    try:
        async with asyncio.timeout(0.25):
            return bool(await app.state.bucket(keys=[f"rate:{user_id}"], args=[config.RATE_LIMIT_PER_MINUTE]))
    except (TimeoutError, OSError, RedisError):
        log.warning("rate limiter unavailable, allowing request")
        return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    if len(config.JWT_SECRET) < 32:
        raise RuntimeError("JWT_SECRET must be at least 32 characters")
    app.state.pool = await db.connect_pool(15)
    app.state.redis = redis.from_url(config.REDIS_URL)
    app.state.bucket = app.state.redis.register_script(TOKEN_BUCKET)
    yield
    await app.state.redis.aclose()
    await app.state.pool.close()


app = FastAPI(title="Recourse", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
Customer = Annotated[auth.User, Depends(auth.require("customer"))]
Reviewer = Annotated[auth.User, Depends(auth.require("reviewer"))]


class NewDispute(BaseModel):
    payment_id: uuid.UUID
    reason: Literal["not_delivered", "duplicate_charge", "returned", "damaged", "other"]
    message: str = Field(min_length=3, max_length=2000)
    amount_paise: int = Field(gt=0, le=10**12)


class Review(BaseModel):
    action: Literal["refund", "reject"]
    note: str = Field(min_length=3, max_length=1000)


@app.exception_handler(service.Conflict)
async def conflict(_: Request, exc: service.Conflict):
    return JSONResponse({"detail": str(exc)}, 409)


@app.exception_handler(service.NotFound)
async def not_found(_: Request, exc: service.NotFound):
    return JSONResponse({"detail": str(exc)}, 404)


@app.post("/disputes", status_code=202)
async def create(body: NewDispute, user: Customer, request: Request, response: Response,
                 idempotency_key: Annotated[str, Header(min_length=8, max_length=100)]):
    if not await within_rate_limit(request.app, user.id):
        raise HTTPException(429, "too many requests", {"Retry-After": "5"})
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        dispute_id, created = await service.open_dispute(conn, user.id, idempotency_key, body.model_dump())
    if not created:
        response.headers["Idempotent-Replay"] = "true"
    return {"id": dispute_id}


@app.get("/disputes/{dispute_id}")
async def read(dispute_id: uuid.UUID, request: Request, user: Annotated[auth.User, Depends(auth.current)]):
    pool = request.app.state.pool
    row = await pool.fetchrow("SELECT * FROM disputes WHERE id=$1", dispute_id)
    # Same answer for "missing" and "not yours", so ids cannot be probed.
    if row is None or (user.role != "reviewer" and row["customer_id"] != user.id):
        raise HTTPException(404, "dispute not found")
    result = dict(row)
    if user.role == "reviewer":
        decision = await pool.fetchrow("SELECT * FROM decisions WHERE dispute_id=$1", dispute_id)
        history = await pool.fetch("SELECT actor, event, detail, created_at FROM audit_log WHERE dispute_id=$1 "
                                   "ORDER BY id", dispute_id)
        result |= {"decision": dict(decision) if decision else None, "history": [dict(h) for h in history]}
    return result


@app.get("/reviews")
async def queue(request: Request, _: Reviewer):
    rows = await request.app.state.pool.fetch(
        "SELECT d.id, d.reason, d.message, d.amount_paise, d.created_at, x.action, x.confidence, x.rationale, "
        "x.clauses, x.guard_reasons FROM disputes d LEFT JOIN decisions x ON x.dispute_id = d.id "
        "WHERE d.status='pending_review' ORDER BY d.created_at LIMIT 50")
    return [dict(r) for r in rows]


@app.post("/reviews/{dispute_id}")
async def decide(dispute_id: uuid.UUID, body: Review, request: Request, user: Reviewer):
    async with request.app.state.pool.acquire() as conn, conn.transaction():
        status = await conn.fetchval("SELECT status FROM disputes WHERE id=$1 FOR UPDATE", dispute_id)
        if status is None:
            raise service.NotFound("dispute not found")
        if status != "pending_review":
            raise service.Conflict("dispute is not waiting for review")
        actor = f"reviewer:{user.id}"
        if body.action == "refund":
            await service.audit(conn, dispute_id, actor, "approved", {"note": body.note})
            await service.refund(conn, dispute_id, actor)
        else:
            await service.reject(conn, dispute_id, actor, body.note)
    return {"ok": True}


@app.get("/stats")
async def stats(request: Request, _: Reviewer):
    row = await request.app.state.pool.fetchrow(
        "SELECT (SELECT count(*) FROM outbox WHERE published_at IS NULL) AS outbox_pending, "
        "(SELECT count(*) FROM disputes WHERE status='investigating') AS investigating, "
        "(SELECT count(*) FROM disputes WHERE status='pending_review') AS pending_review, "
        "(SELECT count(*) FROM disputes WHERE status='refunded') AS refunded, "
        "(SELECT count(*) FROM disputes WHERE status='rejected') AS rejected")
    return dict(row)


@app.get("/health")
async def health(request: Request):
    await request.app.state.pool.fetchval("SELECT 1")
    return {"ok": True}


@app.get("/", include_in_schema=False)
async def console():
    return FileResponse(Path(__file__).parent / "console.html")


if config.APP_ENV == "dev":  # local demo helpers; these routes do not exist in production
    class DemoPayment(BaseModel):
        customer_id: str = "asha"
        amount_paise: int = 49_900
        delivery_status: Literal["pending", "delivered", "lost", "returned"] = "lost"
        captures: int = 1

    @app.post("/dev/token")
    async def token(user_id: str, role: Literal["customer", "reviewer"]):
        return {"token": auth.issue(user_id, role)}

    @app.post("/dev/payments")
    async def payment(body: DemoPayment, request: Request):
        payment_id = uuid.uuid4()
        await request.app.state.pool.execute(
            "INSERT INTO payments(id, customer_id, merchant_id, amount_paise, delivery_status, captures) "
            "VALUES ($1,$2,'demo-store',$3,$4,$5)", payment_id, body.customer_id, body.amount_paise,
            body.delivery_status, body.captures)
        return {"id": payment_id}
