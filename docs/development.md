# Development guide

How the code is laid out, how to run the gateway and its tests on your own machine, and how to extend it.

- [Requirements](#requirements)
- [Run it locally](#run-it-locally)
- [Project layout](#project-layout)
- [Tests](#tests)
- [Continuous integration](#continuous-integration)
- [The admin UI](#the-admin-ui)
- [Keeping the docs true](#keeping-the-docs-true)
- [Benchmarks](#benchmarks)
- [Adding a provider](#adding-a-provider)
- [Adding a route](#adding-a-route)

## Requirements

- Python 3.14, the version used by the Docker image and by CI.
- Docker with Compose, to run Postgres 19 and Redis 8 (the versions Compose and CI use).
- A Groq API key. `GROQ_API_KEY` is required; a Gemini key is optional.

## Run it locally

Run the two databases in Docker and the gateway itself on your machine, so code changes reload at once.

```bash
cp .env.example .env              # then fill in the five required values
docker compose up -d              # Postgres, Redis and RedisInsight (the gateway is not started)
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```

The gateway is now at <http://localhost:8000>, the admin UI at <http://localhost:8000/ui/>, and RedisInsight (a Redis browser) at <http://localhost:5540>. Compose publishes Postgres and Redis on `127.0.0.1` only. The tables are created when the gateway starts, so there is nothing to migrate on a new database.

To run the whole stack in containers instead, use `docker compose --profile app up -d --build`. The steps for a deployment are in [operations.md](operations.md).

## Project layout

```text
app/
  main.py            app setup: startup and shutdown, middleware, /health, /ready, /metrics, the /ui mount
  config.py          settings (environment variables) and the models.toml loader
  routes/
    chat.py          POST /v1/chat/completions: the whole request path, plain and streamed
    models.py        GET /v1/models
  admin/
    routes.py        teams, keys, cache purge, loaded models
    reports.py       GET /admin/usage
    auth.py          the admin key check
  auth.py            gateway key check, with the short-lived Redis auth cache
  security.py        key generation and hashing
  limits.py          requests per minute, token quota, monthly budget
  routing.py         turns a model name or alias into the list of models to try
  resilience.py      retries with backoff
  breaker.py         circuit breaker, kept in Redis
  cache.py           exact-match response cache
  coalesce.py        identical in-flight requests share one provider call
  idempotency.py     Idempotency-Key handling
  costs.py           price per request in micro-dollars
  usage.py           UsageWriter: queues usage rows and writes them to Postgres in batches
  metrics.py         Prometheus metrics
  errors.py          error classes and the one error format for every route
  schemas.py         request and response models
  middleware.py      adds X-Request-ID to every response
  redis_client.py    Redis connection settings
  db/                SQLAlchemy tables (models.py) and the engine and session factory
  providers/         one adapter per provider; Groq and Gemini share openai_compat.py
  ui/                the admin UI: index.html, app.js, docs.js, style.css (no build step)
fake_provider/       a small OpenAI-compatible server with a configurable delay and failures
benchmarks/          Locust scenarios, the runner, and the committed results
tests/
  unit/              pure logic, with small fakes
  api/               the real app against real Postgres and Redis and the fake provider
docs/                these documents
models.toml          the model catalog and aliases
Dockerfile, docker-compose.yml, .github/workflows/ci.yml
```

The request path in `routes/chat.py` is explained step by step in [how-it-works.md](how-it-works.md).

## Tests

The tests use a real Postgres and a real Redis. Only the model provider is faked.

```bash
# once: a separate database for the tests
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "create database gateway_test;"'

pytest -q
```

The suite has 587 test cases and takes about half a minute. It reads `POSTGRES_USER` and `POSTGRES_PASSWORD` from your `.env`.

What the two folders contain:

- `tests/unit` tests single pieces without a server: cost maths, the limit calculations, backoff, routing rules, key hashing, the error format, settings validation and so on.
- `tests/api` starts the real application inside the test process (through `httpx.ASGITransport`, so no port is opened) with the fake provider also in-process. Before each test the `gw` fixture runs the app's real startup, empties the tables and flushes Redis. Most features have their own file: auth, limits, budget, cache, coalescing, idempotency, retries and fallbacks, the usage report, metrics, and Redis being down.

Two safety rules are built in. `tests/conftest.py` forces the database name `gateway_test` and Redis database 15, and the run stops immediately if either is not in effect, so the tests can never wipe a development database. They also use fake secrets and a separate `tests/models.test.toml`, not your `models.toml`.

The fake provider (`fake_provider/server.py`) answers like an OpenAI-compatible API. Its settings (a delay, a failure rate or status, failing only certain models, the number of tokens returned, cutting a stream off after a number of chunks) can be changed in a test through `fake_server.state`. The same server is used by the benchmarks.

## Continuous integration

`.github/workflows/ci.yml` runs on pull requests, on pushes to `main` or `master`, and on demand. It starts Postgres 19 and Redis 8 as service containers and then:

1. installs the requirements on Python 3.14,
2. runs `ruff check .` and `ruff format --check .`,
3. runs `pytest -q`,
4. builds the Docker image, starts it against the same services, and checks that `/ready` and `/health` answer.

Run the first three yourself before pushing:

```bash
ruff check . && ruff format --check . && pytest -q
```

`ruff check --fix .` and `ruff format .` fix most complaints automatically. The ruff settings (line length 100, the E, F, I, B and UP rule sets) are in `pyproject.toml`.

## The admin UI

`app/ui` is plain HTML, CSS and JavaScript: no framework, no build step, no dependencies. FastAPI serves the folder at `/ui/`, so changing a file and reloading the page is the whole workflow. In Docker the folder is copied into the image, so rebuild it after a change.

- `index.html` is the page shell and sidebar.
- `app.js` holds the views (dashboard, teams and keys, usage, models, cache, docs), the router and the API calls.
- `docs.js` is the data for the API docs tab.
- `style.css` has the styles, with light and dark colour sets.

A few rules the page keeps, because the page's Content-Security-Policy enforces them: no inline scripts or styles (everything is a file of the same origin), no external resources, and all text is set through `textContent` (the `h()` helper), never `innerHTML`, so nothing returned by the API can become markup. The admin key is kept in `sessionStorage` for the tab only.

The API docs tab needs no admin key, so it works before you sign in.

## Keeping the docs true

`tests/unit/test_docs.py` compares the documentation with the code, so a change that is not documented fails the tests. It checks that:

- every route of the application is documented as a heading in `api-reference.md` or `admin-api.md`, and as an entry in `app/ui/docs.js`, and nothing is documented that does not exist;
- every setting appears in `configuration.md` and `docs.js`, and every required one is in `.env.example`;
- every `models.toml` field (model, alias and rule) appears in `configuration.md` and `docs.js`;
- every error code appears in `errors.md` and `docs.js`;
- every `gateway_*` metric appears in `operations.md`;
- every relative link and `#anchor` in `README.md` and `docs/` points at something that exists.

The route list comes from the generated OpenAPI schema (`tests/route_list.py`), plus `/metrics`, which is hidden from it. Another test, in `tests/api/test_admin_models.py`, calls every `/admin` route and `/metrics` without the admin key and expects 401, so a new admin route cannot be left open by accident.

## Benchmarks

The benchmarks run the real gateway in Docker against a fake provider with a fixed delay, so they measure the gateway and not Groq or Gemini. The steps and what each scenario does are in [benchmarks/README.md](../benchmarks/README.md); the committed results are in [benchmarks/results/summary.md](../benchmarks/results/summary.md), and the headline numbers are in the [README](../README.md#benchmarks).

## Adding a provider

A provider that offers an OpenAI-compatible `/chat/completions` endpoint needs very little code, because Groq and Gemini already share one adapter.

1. **Write the adapter.** Create `app/providers/<name>.py` with a subclass of `OpenAICompatibleProvider` that sets `name` (the value used in `models.toml`) and `label` (the name shown in error messages). Set `send_stream_usage = False` if the provider rejects the `stream_options` field the gateway adds to streamed requests.

    ```python
    from app.providers.openai_compat import OpenAICompatibleProvider


    class MistralProvider(OpenAICompatibleProvider):
        name = "mistral"
        label = "Mistral"
    ```

2. **Add its settings** in `app/config.py`: `mistral_api_key: str | None = None` and `mistral_base_url: str = "https://..."`.
3. **Allow the name** by adding it to the `Literal["groq", "gemini"]` of `ModelEntry.provider` in `app/config.py`.
4. **Register it** in `lifespan` in `app/main.py`, next to Gemini: create the provider when its key is set, so a missing key simply makes its models unavailable.
5. **Add models** to `models.toml` with `provider = "mistral"`, their prices, and any fallbacks.
6. **Document it.** `tests/unit/test_docs.py` will fail until the new settings are listed in `docs/configuration.md` and `app/ui/docs.js`.
7. **Tests.** The `gw` fixture in `tests/api/conftest.py` builds the providers by hand, so add the new one there and a model for it to `tests/models.test.toml`.

A provider whose API is not OpenAI compatible needs its own subclass of `Provider` (`app/providers/base.py`): two methods, one returning a full response and one yielding streamed chunks, both in the OpenAI shape.

## Adding a route

1. Write the route in `app/routes/` (client routes) or `app/admin/` (admin routes). Admin routes must depend on `require_admin`.
2. Add it to `docs/api-reference.md` or `docs/admin-api.md` as a heading in the existing form, for example ``## `GET /v1/things` ``, and as an entry in `app/ui/docs.js` with `method` and `path` on one line.
3. If it can return a new error code, add that code to `docs/errors.md` and `docs.js` too.
4. Run `pytest -q tests/unit/test_docs.py`. It names whatever is still missing.
