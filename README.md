# Recourse

[![ci](https://github.com/DheerajSoni2001/recourse/actions/workflows/ci.yml/badge.svg)](https://github.com/DheerajSoni2001/recourse/actions/workflows/ci.yml)

**A payment dispute backend where AI suggests and rules decide who gets paid.**

An agent checks the payment records and refund policy, then proposes a decision. A guard written in plain Python checks every proposal. Refunds the records clearly support happen automatically, and everything else goes to a person.

**[Try to beat the guard in your browser](https://dheerajsoni2001.github.io/recourse/)**

![The review desk: a queue of waiting disputes, the selected claim with its records, and buttons to approve or reject](docs/review-desk.png)

## How it works

```mermaid
flowchart LR
  C[Customer] --> A[FastAPI]
  A -->|dispute + event<br>in one transaction| P[(PostgreSQL)]
  P --> R[Outbox relay] --> K[[Kafka]] --> W[Worker]
  W --> G["LangGraph agent<br>records, policy, proposal"] --> U{Policy guard}
  U -->|every check passes| M[Refund + ledger]
  U -->|any check fails| H[Person decides]
```

## Results

Measured on one laptop with a real PostgreSQL, except the Kafka run, which happens in [CI](https://github.com/DheerajSoni2001/recourse/actions) on every push. The scripts are in [`load/`](load) and [`evals/`](evals).

| Result | Conditions |
|---|---|
| **1,000 of 1,000 disputes refunded exactly once** | 5,000 deliveries, up to 40 at a time, with 1,246 simulated crashes just before commit |
| **2,000 disputes correct after killing every worker** | Whole system in CI with real Kafka and Redis. Each request sent twice, both workers force-killed midway and restarted |
| **4,734 reads/sec, p99 16 ms** | 1M stored disputes, 4 API processes, 32 connections, 7 s run |
| **2,886 writes/sec, p99 25 ms** | Same setup, 6 s run, rate limiter off. About 1% were correctly refused as already open |
| **54.5 ms to 0.17 ms** | Customer history lookup on 1M rows, without and with its index |
| **24 of 36 wrong refunds stopped** | 54 labelled synthetic disputes and a simulated model that approves everything |

The 12 that got through are cases where the records support a refund but the message says otherwise, such as "it arrived this morning". Rules cannot read meaning, so that is the language model's job.

## How a refund happens only once

| Problem | Protection |
|---|---|
| The client retries a request | Idempotency key stored with the dispute |
| Two disputes for one payment | Partial unique index allows one open dispute |
| Crash between saving and publishing | Transactional outbox |
| Kafka delivers an event twice | Event id is saved in the same transaction as the refund |
| Two workers race | One conditional `UPDATE`, backed by a `CHECK` constraint |
| A bug writes half a ledger entry | A deferred trigger rejects any transaction that does not sum to zero |

Delivery is at least once. The effect on the database happens once.

## Why the model cannot move money

The model returns a validated proposal, never an action. [`app/guard.py`](app/guard.py) then checks the amount limit, the customer's recent disputes, the cited policy, signs of prompt injection and, most importantly, whether our own records support the refund. If the model is slow, down or returns something malformed, a person decides.

## Run it

You need Docker.

```bash
git clone https://github.com/DheerajSoni2001/recourse.git
cd recourse
docker compose up --build
```

Open <http://localhost:8080> for the review desk, or <http://localhost:8080/docs> for the API.

```bash
docker compose run --rm test                                # tests
docker compose run --rm test python -m evals.run            # safety evaluation
docker compose run --rm test python -m load.stress 1000     # crashes and redelivery
docker compose run --rm test python -m load.e2e 300         # whole system through Kafka
```

By default a rules-based agent makes the proposals, so no API key is needed. To use a model, copy `.env.example` to `.env`, set `LLM_PROVIDER=openai`, and add the URL, model name and key of any OpenAI-compatible service.

## Where to look

| Path | What is there |
|---|---|
| [`app/service.py`](app/service.py) | Disputes, refunds and the exactly-once logic |
| [`app/guard.py`](app/guard.py) | The rules that decide whether money may move |
| [`app/agent.py`](app/agent.py) | The four-step LangGraph workflow |
| [`migrations/001_init.sql`](migrations/001_init.sql) | Tables, constraints and triggers |
| [`tests/`](tests) | Races, crashes, hostile models and access control |

## Limits

- **No live model has been scored yet.** The client is tested against simulated replies only, so there is no accuracy figure.
- The evaluation set is small and synthetic.
- Refunds are ledger entries. No payment provider is connected.
- Demo routes under `/dev` create tokens and test payments. They exist only when `APP_ENV=dev`, and the defaults in `docker-compose.yml` are for local use only.
