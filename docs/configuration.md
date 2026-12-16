# Configuration

The gateway is configured in two places:

- **Environment variables** (or a `.env` file in the project root) for secrets, connections and
  tuning. Read once at startup.
- **`models.toml`** for the model catalog, prices, fallbacks and aliases. Read once at startup.

Both are read at startup only: **restart the gateway after changing either**. Teams, keys and their
limits live in Postgres and are changed live through the [admin API](admin-api.md).

The gateway refuses to start if a required variable is missing or a value is out of range, and the
error names the variable.

---

## Environment variables

Names are case-insensitive (`GROQ_API_KEY` or `groq_api_key`). Unknown variables are ignored.
Copy [`.env.example`](../.env.example) to `.env` to get started.

### Required

| Variable | Description |
|---|---|
| `GROQ_API_KEY` | API key for Groq. |
| `ADMIN_API_KEY` | The admin secret. **At least 24 characters.** Generate one with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. |
| `POSTGRES_USER` | Postgres user. |
| `POSTGRES_PASSWORD` | Postgres password. |
| `POSTGRES_DB` | Postgres database name. The tables are created automatically on startup. |

### Providers

| Variable | Default | Description |
|---|---|---|
| `GEMINI_API_KEY` | *(unset)* | API key for Gemini. **Optional.** Without it the Gemini provider is not started: its models are hidden from `/v1/models`, requests to them return `404 model_not_found`, and fallback chains and aliases skip them. |
| `GROQ_BASE_URL` | `https://api.groq.com/openai/v1` | Groq's OpenAI-compatible endpoint. Change it to point at a mock or proxy. |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai` | Gemini's OpenAI-compatible endpoint. |
| `REQUEST_TIMEOUT_SECONDS` | `60` | Default time to wait for a provider. A model's own `timeout_seconds` in `models.toml` overrides it. |
| `MODELS_FILE` | `<project root>/models.toml` | Path to the model catalog. |

### Database and Redis

| Variable | Default | Description |
|---|---|---|
| `POSTGRES_HOST` | `localhost` | Postgres host. (The Compose file sets it to `postgres` for the container.) |
| `POSTGRES_PORT` | `5432` | Postgres port. |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis connection URL. Connect and read timeouts are 2 seconds. |

### Limits and keys

| Variable | Default | Range | Description |
|---|---|---|---|
| `DEFAULT_TOKEN_WINDOW_MINUTES` | `360` | 1 to 43200 | Token-quota window for keys that do not set `token_window_minutes`. |
| `AUTH_CACHE_TTL_SECONDS` | `60` | 0 to 3600 | How long a validated key is remembered in Redis. `0` disables the cache (every request reads Postgres). Editing or revoking a key clears its entry at once, so this only matters for changes made directly in the database. |

### Retries and circuit breaker

| Variable | Default | Range | Description |
|---|---|---|---|
| `RETRY_MAX_ATTEMPTS` | `3` | 1 to 10 | Total attempts per model, **including the first**. `1` means no retries. |
| `RETRY_BASE_DELAY_SECONDS` | `0.5` | 0 or more | Backoff base. Each wait is a random time between 0 and `min(max_delay, base × 2^k)`, where *k* is 0 for the first retry, 1 for the second, and so on ("full jitter"). With the defaults the first wait is up to 0.5 s, the second up to 1 s. |
| `RETRY_MAX_DELAY_SECONDS` | `4.0` | 0 or more | Upper bound for a single wait. |
| `BREAKER_FAILURE_THRESHOLD` | `5` | 0 to 100 | Failed model calls inside the window that open that model's circuit. **`0` turns the circuit breaker off.** |
| `BREAKER_WINDOW_SECONDS` | `60` | 1 or more | The window in which failures are counted. |
| `BREAKER_COOLDOWN_SECONDS` | `30` | 1 or more | How long an open circuit skips the model before one trial request is allowed. |

### Cache, coalescing and idempotency

| Variable | Default | Range | Description |
|---|---|---|---|
| `CACHE_TTL_SECONDS` | `3600` | 1 to 604800 | How long a cached answer lives. |
| `CACHE_MAX_ENTRY_BYTES` | `262144` | 1024 or more | Largest answer (JSON size) that is stored, for both the cache and idempotency records. Bigger answers are served but not kept. |
| `COALESCE_WAIT_SECONDS` | `60` | 1 to 600 | How long an identical in-flight request waits for the first one before going to the provider on its own. |
| `IDEMPOTENCY_TTL_SECONDS` | `86400` | 60 to 604800 | How long a finished idempotent result is kept (24 hours by default). |

---

## `models.toml`

Each `[[models]]` block is one model the gateway can serve. Each `[[aliases]]` block is a friendly
name that picks a model for you.

```toml
[[models]]
id = "groq/gpt-oss-20b"
provider = "groq"
upstream_model = "openai/gpt-oss-20b"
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

[[aliases.rules]]
prompt_tokens_over = 20000
use = "gemini/3.8-flash"
```

### Model fields

| Field | Type | Required | Default | Description |
|---|---|---|---|---|
| `id` | string | yes | | The name clients send as `model`. Must be unique, and must not equal an alias name. |
| `provider` | `"groq"` or `"gemini"` | yes | | Which adapter handles it. |
| `upstream_model` | string | yes | | The exact model name sent to that provider. |
| `input_usd_per_million` | number, 0 or more | no | `0` | Price of 1 million prompt tokens, in USD. |
| `output_usd_per_million` | number, 0 or more | no | `0` | Price of 1 million completion tokens, in USD. |
| `cached_input_usd_per_million` | number, 0 or more | no | the input price | Price of prompt tokens that the provider reports as served from its own prompt cache. |
| `timeout_seconds` | number, above 0 and up to 600 | no | `REQUEST_TIMEOUT_SECONDS` | Per-model timeout for slow models. |
| `fallbacks` | array of model ids | no | `[]` | Models to try, in order, if this one fails. Each must exist and must not be the model itself. |

**Prices and cost.** A price in USD per million tokens is numerically the same as micro-dollars per
token, which is how the gateway counts money. Cost for one request:

```text
cost (micro-USD) = ceil( (prompt - cached) × input_price
                       +  cached × cached_input_price
                       +  completion × output_price )
```

Worked example for `groq/gpt-oss-20b` (0.17 / 0.085 / 0.36): 1,000 prompt tokens, of which 400 were
served from the provider's cache, and 200 completion tokens:
`600 × 0.17 + 400 × 0.085 + 200 × 0.36 = 102 + 34 + 72 = 208` micro-USD (`$0.000208`).

- `completion` is `max(completion_tokens, total_tokens − prompt_tokens)`, so a model's hidden
  "thinking" tokens are billed as output.
- The total is rounded **up** once, to a whole micro-dollar.
- A model with both prices at `0` is allowed, but the gateway logs a warning at startup and records
  its cost as 0.
- **The prices are yours to keep correct.** The gateway does not look them up.

### Alias fields

| Field | Type | Required | Description |
|---|---|---|---|
| `name` | string | yes | The alias clients send as `model`. Unique, and not equal to any model id. |
| `default` | string | yes | The model used when no rule matches. |
| `rules` | array of rules | no | Checked in the order written. |

### Aliases and routing rules

A rule is a block under `[[aliases.rules]]` with the model to `use` and **at least one condition**
(a rule with only `use` is rejected at startup). When a condition is given, it must be true; when
several are given, **all** must be true.

| Condition | Type | True when |
|---|---|---|
| `prompt_tokens_over` | integer above 0 | The estimated prompt size is **greater than** this. |
| `has_images` | boolean | The request has an `image_url` part (`true`) or does not (`false`). |
| `has_tools` | boolean | The request includes a non-empty `tools` list (`true`) or not (`false`). |
| `wants_json` | boolean | `response_format.type` is `json_object` or `json_schema` (`true`) or not (`false`). |

**Prompt size is an estimate**: the number of characters in the text parts of all messages divided by
4 (rounded down). It is not a tokenizer count.

**How an alias is resolved.** The gateway builds the list *every matching rule's `use`, in order,
then the `default`*, and takes the first model that (a) has a configured provider and (b) the calling
key may use. If none is allowed the request gets `403 permission_denied`; if none is available
because providers are missing, `404 model_not_found`. This is why a key restricted to one model can
still use an alias that would normally route elsewhere: it falls through to a model it may use.

### Startup checks

The gateway refuses to start, with a clear message, when:

- two models share an `id`, or two aliases share a `name`;
- a model lists itself, or an unknown model, in `fallbacks`;
- an alias has the same name as a model;
- an alias `default` or a rule's `use` is not a known model;
- a rule has no condition;
- a number is out of range (a negative price, a `timeout_seconds` above 600, ...).

### Adding a model

1. Add a `[[models]]` block with the provider's exact `upstream_model` and current prices.
2. Optionally add it to other models' `fallbacks`, or use it in an alias.
3. Restart the gateway. It appears in `/v1/models` and the admin UI's Models page.
4. To let an existing restricted key use it, add its id to that key's `allowed_models`
   (`PATCH /admin/keys/{id}`).

Adding a **new provider** (not just a model) needs a code change, see
[development.md](development.md#adding-a-provider).
