# LLM Gateway

[![CI](https://github.com/MONISH-S-0042/LLMGateway/actions/workflows/ci.yml/badge.svg)](https://github.com/MONISH-S-0042/LLMGateway/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.14](https://img.shields.io/badge/python-3.14-blue.svg)

A self-hosted, OpenAI-compatible gateway that sits between your applications and the model providers (Groq and Gemini). Applications get one endpoint and their own keys. The gateway adds what every team ends up building around an LLM API: per-key limits and budgets, automatic fallbacks when a model fails, caching, and an exact record of what every request cost.

Point the official OpenAI SDK at it by changing the base URL and the key. Nothing else in your code changes.

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="gw-...")
reply = client.chat.completions.create(
    model="fast",  # an alias; "groq/gpt-oss-20b" works too
    messages=[{"role": "user", "content": "Say hello"}],
)
print(reply.choices[0].message.content)
```

## Contents

- [Features](#features)
- [How it fits together](#how-it-fits-together)
- [Quick start](#quick-start)
- [Admin UI](#admin-ui)
- [Configuration](#configuration)
- [API at a glance](#api-at-a-glance)
- [Benchmarks](#benchmarks)
- [Tests and CI](#tests-and-ci)
- [Documentation](#documentation)
- [Known limitations](#known-limitations)
- [How this was built](#how-this-was-built)
- [License](#license)

## Features

**OpenAI compatible**
- `POST /v1/chat/completions`, plain and streamed (server-sent events), and `GET /v1/models`.
- Errors use the OpenAI shape, with stable machine-readable codes.

**Keys, teams and limits**
- Teams own virtual keys (`gw-...`). Only a SHA-256 hash is stored, and the secret is shown once.
- Per key: allowed models, expiry, requests per minute (sliding window), a token quota over a window of your choice, and a monthly budget in dollars. Changes and revocation apply immediately.
- If Redis is down, each key chooses to fail closed (reject) or fail open (serve without limits).

**Routing and reliability**
- A model catalog in `models.toml`, plus aliases with rules: send long prompts, images, tool calls or JSON mode to a different model.
- Retries with jittered exponential backoff, a fallback chain per model, and a Redis-backed circuit breaker so a failing model is skipped instead of retried on every request.
- A failure in the middle of a stream is reported inside the stream.

**Saving money**
- An exact-match cache (opt-in per key, for `temperature: 0`), identical in-flight requests share one provider call, and `Idempotency-Key` makes retries safe: a replayed answer is not billed again.
- Prices include the cheaper rate for tokens a provider served from its own cache.

**Seeing what happens**
- Every request is recorded with its model, tokens, cost, latency, cache result and the savings. Usage reports group by model, key, team or day.
- Fifteen Prometheus metrics, a request ID on every response, and `/health` and `/ready` probes.
- An admin UI with a dashboard, key management and built-in API docs.

## How it fits together

```mermaid
flowchart LR
    App["Your application<br/>OpenAI SDK"] -->|"gw- key"| GW
    subgraph GW["LLM Gateway (FastAPI)"]
        direction TB
        A["Auth, limits, budget"] --> B["Cache, idempotency"] --> C["Retries, fallbacks,<br/>circuit breaker"]
    end
    C --> Groq["Groq"]
    C --> Gemini["Gemini"]
    GW <--> Redis[("Redis<br/>limits, cache, breaker")]
    GW --> PG[("Postgres<br/>teams, keys, usage")]
    Admin["Admin UI and admin API"] -->|"admin key"| GW
    Prom["Prometheus"] -->|"/metrics"| GW
```

Redis holds the fast, short-lived state (rate-limit windows, counters, cached answers, circuit state). Postgres holds the records that must last (teams, keys and the usage log). Usage rows are queued in memory and written in batches, so writing the log does not hold up a response. [docs/how-it-works.md](docs/how-it-works.md) follows one request through every step.

## Quick start

You need Docker with Compose and a [Groq API key](https://console.groq.com).

```bash
git clone https://github.com/MONISH-S-0042/LLMGateway.git
cd LLMGateway
cp .env.example .env
```

Edit `.env` and set `GROQ_API_KEY`, `ADMIN_API_KEY` (at least 24 characters, and `.env.example` shows how to generate one) and a real `POSTGRES_PASSWORD`. Then start everything:

```bash
docker compose --profile app up -d --build
curl localhost:8000/ready
# {"status":"ready","postgres":"ok","redis":"ok"}
```

Create a team and a key with the admin key, then call a model with the new key:

```bash
export ADMIN_API_KEY=...   # the value from .env

curl -s localhost:8000/admin/teams \
  -H "Authorization: Bearer $ADMIN_API_KEY" -H "Content-Type: application/json" \
  -d '{"name": "platform"}'

curl -s localhost:8000/admin/keys \
  -H "Authorization: Bearer $ADMIN_API_KEY" -H "Content-Type: application/json" \
  -d '{"team_id": 1, "name": "my-app", "rpm_limit": 60, "monthly_budget_usd": 5, "cache_enabled": true}'
# the response contains "key": "gw-..."  (shown only once)

curl -s localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer gw-..." -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "Say hello"}]}'
```

Open <http://localhost:8000/ui/> for the admin UI. To work on the code instead of just running it, see the [development guide](docs/development.md#run-it-locally).

## Admin UI

The gateway serves a small admin UI at `/ui/`. Paste the admin key to unlock it; the key stays in that browser tab and is gone when the tab closes.

- **Dashboard**: spend, requests, errors, latency and cache savings, with spend over time and by team and key.
- **Teams and keys**: create teams and keys, edit limits, revoke. Active keys are listed apart from revoked and expired ones.
- **Usage**: the usage report with filters, grouped by model, key, team or day.
- **Models**: the loaded catalog, prices, fallbacks and alias rules.
- **Cache**: purge cached answers for a team or for everyone.
- **API docs**: every route, parameter, header and error, with copyable examples. It works without the admin key.

![The API docs tab of the admin UI](docs/images/api-docs-tab.png)

It is plain HTML, CSS and JavaScript with no build step, served by the gateway itself.

## Configuration

Settings are environment variables, read from `.env`. Five are required:

| Variable | Purpose |
|---|---|
| `GROQ_API_KEY` | Groq API key |
| `ADMIN_API_KEY` | The admin secret, at least 24 characters |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | The database Compose creates and the gateway uses |

`GEMINI_API_KEY` is optional: without it, Gemini models are simply unavailable and fallbacks skip them. The retry, circuit breaker, cache and timeout settings all have defaults. The full list is in [docs/configuration.md](docs/configuration.md).

Models, prices, fallbacks and aliases live in [`models.toml`](models.toml):

```toml
[[models]]
id = "groq/gpt-oss-20b"                  # the name clients send
provider = "groq"
upstream_model = "openai/gpt-oss-20b"    # the name the provider knows
input_usd_per_million = 0.17
cached_input_usd_per_million = 0.085
output_usd_per_million = 0.36
fallbacks = ["groq/gpt-oss-120b", "gemini/3.5-flash-lite"]

[[aliases]]
name = "auto"
default = "groq/gpt-oss-20b"

[[aliases.rules]]
has_images = true
use = "gemini/3.8-flash"
```

## API at a glance

| Method | Path | Key | Purpose |
|---|---|---|---|
| POST | `/v1/chat/completions` | gateway | Chat completion, plain or streamed |
| GET | `/v1/models` | gateway | Models this key may use |
| POST, GET | `/admin/teams` | admin | Create or list teams |
| POST, GET | `/admin/keys` | admin | Create or list keys |
| PATCH | `/admin/keys/{key_id}` | admin | Change a key's limits and options |
| POST | `/admin/keys/{key_id}/revoke` | admin | Revoke a key |
| GET | `/admin/usage` | admin | Usage, cost and savings report |
| DELETE | `/admin/cache` | admin | Purge cached answers |
| GET | `/admin/models` | admin | Loaded models and aliases |
| GET | `/metrics` | admin | Prometheus metrics |
| GET | `/health`, `/ready` | none | Liveness and readiness |

Every parameter, header and error is in [docs/api-reference.md](docs/api-reference.md) (for applications) and [docs/admin-api.md](docs/admin-api.md) (for administrators). Because the gateway is a FastAPI app, it also serves generated `/docs` and `/redoc` pages.

## Benchmarks

The benchmarks run the real gateway in Docker against a **fake provider** that answers after a fixed delay, so they measure what the gateway itself adds, not the speed of Groq or Gemini. They ran on one machine (Linux under WSL2, 16 CPUs, Python 3.14.4) with one gateway worker, and Locust, Postgres and Redis on the same machine, on 2026-12-15. Read them as a floor, not as a production figure. The scenarios, how to rerun them and the complete results are in [benchmarks/](benchmarks/README.md) and [benchmarks/results/summary.md](benchmarks/results/summary.md).

**What the gateway adds** (10 concurrent users, provider delay 100 ms)

| Setup | req/s | p50 ms | p95 ms | p99 ms | failures |
|---|---|---|---|---|---|
| Direct to the provider | 93.1 | 104.4 | 115.0 | 136.1 | 0 |
| Through the gateway | 73.8 | 127.9 | 192.7 | 246.6 | 0 |
| Gateway with limits and budget on | 66.9 | 143.0 | 209.9 | 263.2 | 0 |

The gateway adds 23.5 ms at p50 and 77.7 ms at p95. Turning on the rate limit, token quota and budget checks adds a further 15.1 ms at p50.

**Streaming** (provider: 100 ms to the first chunk, then a chunk every 10 ms)

| Setup | first chunk p50 ms | whole answer p50 ms |
|---|---|---|
| Direct to the provider | 104.2 | 316.2 |
| Through the gateway | 162.0 | 381.5 |

**One worker under load.** With 100 concurrent users, one worker served 115.8 requests per second with no failures (p50 563 ms, p95 2,634 ms). The users never pause, so a 100 ms provider could in principle be driven at about 1,000 requests per second; the limit here was the single Python worker, on a machine that was also running the load generator. To serve more, run more workers or instances ([scaling](docs/operations.md#scaling)).

**Exact cache** (20 distinct prompts at `temperature: 0`, 10 users): 15,512 requests caused only 20 provider calls, so 99.9% never reached the provider. A cache hit took 23.4 ms at p50 against 205.1 ms for a miss. The run cost 160 micro-dollars and saved 123,968.

**A model goes down.** The primary model failed for the middle half of a 2-minute run. Two kinds of key sent the same traffic.

| Phase | Key with fallbacks | Key restricted to the failing model |
|---|---|---|
| Healthy | 100% success | 100% |
| Primary down (60 s) | 100% success, p50 about 115 ms | 0% |
| Primary restored | 100% success | 61.6% in the first 10 s, then 100% |

In total 23 provider calls failed after retries, the circuit breaker opened twice, and fallback models answered 1,936 requests. The keys with fallbacks never returned an error.

## Tests and CI

The suite's 587 test cases run against a real Postgres and a real Redis; only the model provider is faked. They cover authentication, every limit, the cache, coalescing, idempotency, retries and fallbacks, the circuit breaker, streaming, cost arithmetic, the usage report, the metrics, and what happens when Redis or Postgres is down. Other tests check that every admin route rejects a missing admin key and that this documentation matches the code.

```bash
docker compose up -d
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "create database gateway_test;"'   # once
pip install -r requirements.txt
pytest -q
```

GitHub Actions runs the linter, the format check and the tests on every pull request and on pushes to the main branch, then builds the Docker image and checks that it starts. See [docs/development.md](docs/development.md#tests).

## Documentation

| | |
|---|---|
| [docs/api-reference.md](docs/api-reference.md) | The client API: parameters, headers, streaming |
| [docs/admin-api.md](docs/admin-api.md) | Teams, keys, usage reports, cache, metrics |
| [docs/errors.md](docs/errors.md) | Every error code and whether to retry it |
| [docs/configuration.md](docs/configuration.md) | Environment variables, `models.toml`, how cost is calculated |
| [docs/how-it-works.md](docs/how-it-works.md) | The request lifecycle and each protection in detail |
| [docs/operations.md](docs/operations.md) | Deployment, monitoring, scaling, backups, troubleshooting |
| [docs/development.md](docs/development.md) | Code layout, tests, adding a provider |

The same reference is in the admin UI, on the API docs tab.

## Known limitations

- Chat completions only (no embeddings, images or audio), and two providers: Groq and Gemini.
- There are no database migrations. Tables are created on first start, so a new column needs a manual `ALTER TABLE`.
- Token quotas and budgets are checked against what has already been used, so one request can overshoot by its own size.
- Model prices are entered by hand in `models.toml`.
- One admin key, no per-admin accounts.
- The benchmarks use a fake provider on a single machine.

The complete list, with the reasoning, is in [docs/operations.md](docs/operations.md#known-limitations).

## How this was built

Built with AI assistance (Claude): the architecture and the decisions were mine, and I reviewed and ran every part of the application code. The test suite was mostly AI-generated and then checked by deliberately breaking the code and watching the right tests fail.

## License

[MIT](LICENSE). Copyright (c) 2026 Monish S.
