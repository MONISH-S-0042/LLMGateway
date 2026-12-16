# Operations

Running the gateway: deployment, health checks, metrics, and what to know before you rely on it.

- [Deploying with Docker Compose](#deploying-with-docker-compose)
- [Health checks](#health-checks)
- [Metrics](#metrics)
- [Scaling](#scaling)
- [Security notes](#security-notes)
- [Backups and recovery](#backups-and-recovery)
- [Troubleshooting](#troubleshooting)
- [Known limitations](#known-limitations)

---

## Deploying with Docker Compose

`docker-compose.yml` defines four services:

| Service | Image | Port (host, localhost only) | Notes |
|---|---|---|---|
| `postgres` | `postgres:19` | `127.0.0.1:5432` | Data in the `postgres-data` volume. Has a healthcheck. |
| `redis` | `redis:8` | `127.0.0.1:6379` | `--save 60 1`: snapshot to the `redis-data` volume when at least 1 key changed in 60 s. |
| `redisinsight` | `redis/redisinsight` | `127.0.0.1:5540` | Optional Redis browser, for development. |
| `gateway` | built from `Dockerfile` | `127.0.0.1:8000` | **Only started with `--profile app`.** Waits for healthy Postgres and Redis. |

```bash
cp .env.example .env            # fill in the keys and passwords
docker compose up -d            # just Postgres, Redis and RedisInsight (for local development)
docker compose --profile app up -d --build    # the whole stack, including the gateway
```

The `gateway` service reads `.env` and overrides `POSTGRES_HOST=postgres` and
`REDIS_URL=redis://redis:6379/0` for the container network.

**The image.** Two stages: dependencies are installed into a virtualenv in a builder stage, then
only the virtualenv, `app/` (including the admin UI) and `models.toml` are copied into a slim
Python 3.14 image. It runs as the non-root user `gateway` (uid 10001), listens on port 8000
(`uvicorn app.main:app`), and has a `HEALTHCHECK` on `/health`.
`.dockerignore` is a whitelist, so a stray `.env` or test file can never end up in the image.

**Changing `models.toml`.** It is baked into the image. Rebuild (`up -d --build`) or mount your own
file and set `MODELS_FILE`.

**Production.** Ports are bound to `127.0.0.1` on purpose. Put a reverse proxy (Caddy, nginx,
Traefik) in front for TLS; streaming needs response buffering off (the gateway already sends
`X-Accel-Buffering: no`). Use strong values for `POSTGRES_PASSWORD` and `ADMIN_API_KEY`.

## Health checks

| Endpoint | Use it for | Healthy |
|---|---|---|
| `GET /health` | Liveness (restart the container if it fails) | `200 {"status": "ok"}` |
| `GET /ready` | Readiness (send traffic only when it passes) | `200 {"status": "ready", "postgres": "ok", "redis": "ok"}` |

`/ready` returns `503` with `"postgres": "unavailable"` or `"redis": "unavailable"` naming the
culprit. Neither needs a key.

## Metrics

`GET /metrics` returns Prometheus text and needs the admin key. Labels use only values from a
fixed set (model ids from `models.toml`, status names), never client-supplied text, so the number of
series stays bounded; a request for a model that is not in the catalog is counted under `unknown`.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `gateway_requests_total` | counter | `model`, `outcome`, `cache` | Requests handled. `outcome` is `success`, `client_disconnected`, or the error code (`rate_limit_exceeded`, `provider_error`, ...). `cache` is `hit`, `miss`, `coalesced`, `bypass`, `idempotent-replay` or `none`. |
| `gateway_request_duration_seconds` | histogram | `model`, `stream`, `status` | End-to-end latency. Buckets: 0.05 to 120 s. |
| `gateway_time_to_first_chunk_seconds` | histogram | `model` | Time to the first chunk of a streamed answer. |
| `gateway_tokens_total` | counter | `model`, `kind` | Tokens used, `kind` is `prompt` or `completion` (thinking tokens count as completion). |
| `gateway_cached_prompt_tokens_total` | counter | `model` | Prompt tokens the provider served from its own cache. |
| `gateway_cost_micro_usd_total` | counter | `model` | Money spent, in micro-dollars. |
| `gateway_saved_micro_usd_total` | counter | `model` | Money saved by the gateway cache and idempotent replays. |
| `gateway_fallbacks_total` | counter | `from_model`, `to_model` | Requests answered by a fallback. |
| `gateway_provider_failures_total` | counter | `model` | Model calls that failed after all retries. |
| `gateway_circuit_opened_total` | counter | `model` | Times a model's circuit opened. |
| `gateway_circuit_state` | gauge | `model` | `0` closed, `1` open, `2` half-open (a trial request is allowed). Read when Prometheus scrapes. |
| `gateway_inflight_slots` | gauge | none | Cacheable requests currently being answered (coalescing slots). |
| `gateway_background_tasks` | gauge | none | Cache writes still pending. |
| `gateway_usage_queue_size` | gauge | none | Usage records waiting to be written to Postgres. |
| `gateway_usage_records_lost_total` | counter | none | Usage records that could not be written. **Should stay at 0.** |

The standard `python_*` and `process_*` collectors are included as well, and prometheus_client adds
`*_created` timestamp series.

**Scrape config** (Prometheus 2.26+):

```yaml
scrape_configs:
  - job_name: llm-gateway
    metrics_path: /metrics
    authorization:
      type: Bearer
      credentials: "<ADMIN_API_KEY>"      # or credentials_file: /etc/prometheus/gateway-admin-key
    static_configs:
      - targets: ["localhost:8000"]
```

**Useful queries**

```promql
# error ratio over 5 minutes
sum(rate(gateway_requests_total{outcome!~"success|client_disconnected"}[5m]))
  / sum(rate(gateway_requests_total[5m]))

# p95 latency per model
histogram_quantile(0.95, sum by (le, model) (rate(gateway_request_duration_seconds_bucket[5m])))

# cache hit ratio among cacheable requests
sum(rate(gateway_requests_total{cache=~"hit|coalesced"}[5m]))
  / sum(rate(gateway_requests_total{cache!="none"}[5m]))

# money spent per hour, in USD
sum(increase(gateway_cost_micro_usd_total[1h])) / 1e6

# a model is currently skipped
max by (model) (gateway_circuit_state) == 1
```

**Worth alerting on:** `gateway_usage_records_lost_total` increasing, `gateway_circuit_state` at `1`
for several minutes, `gateway_usage_queue_size` that keeps growing, and `/ready` failing.

## Scaling

- The gateway is **stateless apart from Redis and Postgres**: run more uvicorn workers
  (`--workers N`) or more containers behind a load balancer. Rate limits, quotas, budgets, the
  cache, the circuit breaker and idempotency are all shared through Redis, so they stay correct
  across processes.
- The one exception is [request coalescing](how-it-works.md#request-coalescing), which is in memory
  and per process.
- The default image runs **one** worker. In the committed benchmark one worker handled about
  116 requests per second on a developer machine (with the load generator and databases sharing the
  same CPUs); see the [benchmarks](../README.md#benchmarks).
- Postgres connections: each process keeps a pool of 10 with up to 20 more on demand.
- The usage writer takes database writes off the request path and groups them (up to 500 rows per
  insert statement when the queue has built up), so a busy gateway does not do one insert per request.

## Security notes

- **Gateway keys** are random 256-bit secrets, shown once, stored only as SHA-256 hashes, and can be
  restricted to models, limited, expired and revoked at any time.
- **The admin key** is a single secret from the environment, compared in constant time. Anyone with
  it can create keys and read usage: treat it like a root password, and rotate it by changing
  `ADMIN_API_KEY` and restarting.
- **Provider keys** live only in the environment. They are never returned by any route.
- **Prompts and answers are not stored in Postgres.** Cached *answers* (not prompts) are held in
  Redis for the cache TTL, separated per team.
- **The admin UI** keeps the admin key in `sessionStorage` (cleared when the tab closes), sends it
  only to this origin, renders all server text with `textContent`, and ships a strict
  Content-Security-Policy (no inline scripts, no inline styles, no third-party hosts).
- The container runs as a non-root user and the published ports are bound to localhost.
- There is no TLS in the gateway itself: terminate TLS at a reverse proxy.
- `/docs`, `/redoc` and `/openapi.json`, and the UI's static files under `/ui/`, are served without
  a key. They contain no secrets or data. Disable the FastAPI pages with
  `FastAPI(docs_url=None, redoc_url=None, openapi_url=None)` if you prefer.

## Backups and recovery

| Data | Where | Back up? | If lost |
|---|---|---|---|
| Teams, keys, usage history | Postgres (`postgres-data` volume) | **Yes** (`pg_dump`) | Keys stop working; history is gone. |
| Budget counters, windows, cache, breaker state, idempotency records | Redis | No | Budgets are rebuilt from Postgres. Request and token windows, the cache and idempotency records start empty. |
| `models.toml`, `.env` | your repository / secret store | Yes | The gateway does not start. |

## Troubleshooting

| Symptom | Likely cause and fix |
|---|---|
| The gateway exits at startup with a validation error naming a variable | A required variable is missing or out of range. See [configuration](configuration.md#environment-variables). `ADMIN_API_KEY` must be at least 24 characters. |
| Startup error mentioning `models.toml` | A duplicate id, an unknown fallback or alias target, or a rule without a condition. See [startup checks](configuration.md#startup-checks). |
| `404 model_not_found ... is not available` | The model's provider has no API key. Set `GEMINI_API_KEY` for Gemini models. |
| `502 provider_error` with message `Groq error 401` | The provider rejected your provider API key. Check `GROQ_API_KEY`. |
| `503 limits_unavailable` | Redis is unreachable and the key has limits with `fail_open: false`. Fix Redis, or set `fail_open: true` for that key. |
| `503 models_unavailable` | Every candidate has an open circuit. Wait for the cooldown (30 s by default) or fix the provider. Check `gateway_circuit_state`. |
| `ready` says `postgres: unavailable` | Postgres is down or the credentials are wrong. Check `docker compose ps`. |
| Port 8000 already in use | Stop the other process (for example a local `uvicorn --reload`) or the Docker service. |
| A new column is missing after you pulled new code | The tables are created but never altered. See [known limitations](#known-limitations). |
| A revoked or edited key still seems to work | Edits through the admin API are immediate. Changes made directly in the database are visible after `AUTH_CACHE_TTL_SECONDS`. |
| The UI says it cannot reach the gateway | It must be opened from the gateway itself (`http://<host>:8000/ui/`), because it calls the API on the same origin. |

## Known limitations

These are real, current properties of the project, listed so you can decide what matters for you.

- **No database migrations.** Tables are created on first start with `create_all`, which never
  alters an existing table. After pulling a version that adds columns, apply the change by hand
  (for example `ALTER TABLE ... ADD COLUMN ...`) or recreate the database.
- **Two providers.** Groq and Gemini, both through their OpenAI-compatible endpoints. Adding another
  OpenAI-compatible provider is a small code change
  ([how](development.md#adding-a-provider)); a non-OpenAI-compatible one needs a new adapter.
- **Chat completions only.** No embeddings, image, audio or legacy completions routes.
- **Limits are checked before the call.** Token quotas and budgets are enforced on what has already
  been used, because cost is known only after the answer. One request can overshoot by its own size.
- **Token and budget accounting is asynchronous.** Counters are updated by the background writer
  within moments of the answer, not before the response is sent.
- **Coalescing is per process** (see [Scaling](#scaling)).
- **Idempotency does not support streaming.**
- **Prices are maintained by hand** in `models.toml`; the gateway does not know when a provider
  changes them.
- **One admin key.** No per-admin accounts or audit log.
- **The built-in API pages and UI static files are unauthenticated** (see
  [Security notes](#security-notes)).
- **Invalid JSON bodies** report the character position in `param` instead of a field name.
- **Benchmarks use a fake provider** on a single machine. They measure the gateway's own overhead,
  not Groq or Gemini, and should be read as a floor, not a production figure.
