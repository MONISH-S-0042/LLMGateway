# Client API reference

These are the routes your applications call. They are OpenAI-compatible, so the official OpenAI SDKs
work by changing only the base URL and the API key.

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | [`/v1/chat/completions`](#post-v1chatcompletions) | gateway key | Create a chat completion (plain or streamed) |
| `GET` | [`/v1/models`](#get-v1models) | gateway key | List the models and aliases this key may use |
| `GET` | [`/health`](#get-health) | none | Liveness: the process is up |
| `GET` | [`/ready`](#get-ready) | none | Readiness: Postgres and Redis answer |

Admin routes (teams, keys, usage, cache, metrics) are in [admin-api.md](admin-api.md). Every error
shares one shape, described in [errors.md](errors.md).

---

## Basics

**Base URL.** Wherever you run the gateway, for example `http://localhost:8000`. All client routes
sit under `/v1`.

**Content type.** Send `Content-Type: application/json`. Responses are JSON, except streamed chat
completions, which are `text/event-stream`.

**Request id.** Every response, including errors, carries `X-Request-ID: req_<16 hex characters>`.
The same id is stored in the usage log, so quote it when you investigate a request.

### Authentication

Send a gateway key (a *virtual key*, created through the [admin API](admin-api.md#post-adminkeys))
as a bearer token:

```http
Authorization: Bearer gw-...
```

- Keys always start with `gw-`. The scheme word `Bearer` is case-insensitive.
- A missing header, a wrong scheme or a token that does not start with `gw-` gives
  `401 invalid_api_key` with the message `Missing or malformed API key`.
- An unknown, revoked or expired key gives `401 invalid_api_key` with the message `Invalid API key`.
- Authentication happens **before** the body is validated, so an unauthenticated caller never learns
  anything about the validation rules.
- A key is checked against a short-lived cache in Redis (default 60 s). Revoking or editing a key
  through the admin API clears that cache entry at once, so those changes are immediate.

The admin key is a different secret and does **not** open these routes.

### Using the OpenAI SDKs

```python
from openai import OpenAI

client = OpenAI(base_url="http://localhost:8000/v1", api_key="gw-...")

reply = client.chat.completions.create(
    model="fast",  # a model id or an alias, see GET /v1/models
    messages=[{"role": "user", "content": "Say hello"}],
)
print(reply.choices[0].message.content)
```

Streaming (with usage), `extra_headers` (for `Idempotency-Key` and `X-Gateway-Cache`), the models
list and typed errors (`NotFoundError`, `RateLimitError`, ...) were all checked against the official
Python SDK. Any other client that speaks the OpenAI chat API and lets you set a base URL should work
the same way.

### What is and is not supported

| Supported | Not implemented |
|---|---|
| Chat completions, plain and streamed | Embeddings, legacy `/v1/completions` |
| Text and image-URL message parts | Image generation, audio, files, batch, assistants |
| Tools / function calling, `response_format`, and every other OpenAI field (passed through to the provider unchanged) | Caching of requests with `n` above 1 (they are served, just never cached) |
| Model aliases and automatic routing | `Idempotency-Key` on streamed requests |

---

## `POST /v1/chat/completions`

Runs one chat completion on the model you name, with retries, fallbacks, rate limits, budgets,
optional caching and usage logging around it.

### Request headers

| Header | Required | Description |
|---|---|---|
| `Authorization` | yes | `Bearer gw-...` |
| `Content-Type` | yes | `application/json` |
| `Idempotency-Key` | no | 1 to 255 printable characters. A retry with the same key and the same body returns the first result instead of running again. Not allowed together with `"stream": true`. See [idempotency](how-it-works.md#idempotency-keys). |
| `X-Gateway-Cache` | no | `bypass` skips the cache lookup and the cache store for this request. Any other value is ignored. Only has an effect when the key has the cache enabled. |

### Body parameters

The gateway validates the fields below. **Every other field is accepted and forwarded to the
provider as-is** (for example `tools`, `tool_choice`, `response_format`, `stream_options`, `user`,
`logprobs`, `reasoning_effort`), so provider-specific options keep working.

| Field | Type | Required | Default | Rules and meaning |
|---|---|---|---|---|
| `model` | string | yes | | A model id from `models.toml` (for example `groq/gpt-oss-20b`) **or** an alias (for example `fast`). See [model resolution](#model-resolution). |
| `messages` | array | yes | | At least one message. |
| `messages[].role` | string | yes | | One of `system`, `user`, `assistant`, `tool`, `developer`. |
| `messages[].content` | string, array or null | no | `null` | Plain text, or an array of parts such as `{"type": "text", "text": "..."}` and `{"type": "image_url", "image_url": {"url": "..."}}`. Extra message fields (`name`, `tool_calls`, `tool_call_id`, ...) are kept. |
| `temperature` | number | no | provider default | `0` to `2`. Exactly `0` is required for the [exact cache](how-it-works.md#exact-cache). |
| `top_p` | number | no | provider default | `0` to `1`. |
| `max_tokens` | integer | no | provider default | Greater than 0. |
| `max_completion_tokens` | integer | no | provider default | Greater than 0. |
| `n` | integer | no | `1` | At least 1. Values above 1 are never cached. |
| `stop` | string or array of strings | no | none | Stop sequences. |
| `seed` | integer | no | none | Passed through. |
| `stream` | boolean | no | `false` | `true` returns server-sent events, see [streaming](#streaming). |

A body that fails validation returns `400 invalid_request_error`. The `param` field names the
offending field, for example `messages`, `temperature` or `messages.0.role`.

### Model resolution

1. If `model` is an **alias** (defined in `models.toml`), the gateway looks at the request
   (prompt size, images, tools, JSON mode) and picks the first matching routing rule, otherwise the
   alias default. Models the key may not use, and models whose provider is not configured, are
   skipped. See [configuration](configuration.md#aliases-and-routing-rules).
2. Otherwise `model` must be a catalog id. Unknown ids give `404 model_not_found`; ids the key may
   not use give `403 permission_denied`; ids whose provider has no API key configured give
   `404 model_not_found` with the message `... is not available`.
3. The chosen model's `fallbacks` (only those the key may use and whose provider is configured)
   are tried in order if it fails.

The `model` field of the **response** is always the catalog id of the model that actually answered
(for example `groq/gpt-oss-20b`), never the alias you sent.

### Example request

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" \
  -H "Content-Type: application/json" \
  -d '{
        "model": "fast",
        "messages": [
          {"role": "system", "content": "You answer in one sentence."},
          {"role": "user", "content": "What is a circuit breaker?"}
        ],
        "temperature": 0
      }'
```

### Response (`200`)

```json
{
  "id": "chatcmpl-daf2a5558f49",
  "object": "chat.completion",
  "created": 1797397667,
  "model": "groq/gpt-oss-20b",
  "choices": [
    {
      "index": 0,
      "message": { "role": "assistant", "content": "A circuit breaker stops calls to a failing service for a while." },
      "finish_reason": "stop"
    }
  ],
  "usage": { "prompt_tokens": 24, "completion_tokens": 14, "total_tokens": 38 }
}
```

The body is the provider's response with `model` rewritten. Provider extras (`system_fingerprint`,
`prompt_tokens_details`, `tool_calls`, ...) are preserved.

### Response headers

| Header | When | Meaning |
|---|---|---|
| `X-Request-ID` | always | Unique id for this request, also stored in the usage log. |
| `X-RateLimit-Limit-Requests` | key has `rpm_limit` | The key's requests-per-minute limit. |
| `X-RateLimit-Remaining-Requests` | key has `rpm_limit` | Requests left in the current 60-second window. |
| `X-RateLimit-Reset-Requests` | key has `rpm_limit` | Seconds until the oldest counted request leaves the window, for example `60s`. |
| `X-RateLimit-Limit-Tokens` | key has `token_limit` | The key's token allowance for its window. |
| `X-RateLimit-Remaining-Tokens` | key has `token_limit` | Tokens left. On a non-streamed answer this already includes the tokens that answer used. |
| `Retry-After` | `429` and `503 models_unavailable` | Seconds to wait before trying again. |
| `X-Gateway-Cache` | key has the cache on and the request is cacheable (or `bypass` was sent) | `miss`, `hit`, `coalesced` or `bypass`. See [exact cache](how-it-works.md#exact-cache). |
| `Age` | `X-Gateway-Cache` is `hit` or `coalesced` | Seconds since the cached answer was stored. |
| `X-Gateway-Served-Model` | a fallback answered | Catalog id of the model that really answered. |
| `X-Gateway-Fallback-From` | a fallback answered | Catalog id of the model that was tried first. |
| `Idempotent-Replayed` | an idempotent retry was answered from the stored result | Always `true` when present. |

Rate-limit headers are also sent on streamed responses and on the `429` itself.

### Streaming

With `"stream": true` the response is `text/event-stream` with these headers added:
`Cache-Control: no-cache` and `X-Accel-Buffering: no` (so reverse proxies do not buffer it).

```text
data: {"id":"chatcmpl-2f3b...","object":"chat.completion.chunk","created":1797397667,"model":"groq/gpt-oss-120b","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}

data: {"id":"chatcmpl-2f3b...","object":"chat.completion.chunk",...,"choices":[{"index":0,"delta":{"content":"Hello"},"finish_reason":null}]}

data: {"id":"chatcmpl-2f3b...","object":"chat.completion.chunk",...,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: {"id":"chatcmpl-2f3b...","object":"chat.completion.chunk",...,"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":20,"total_tokens":28}}

data: [DONE]
```

- **Usage is always requested.** Unless you set `stream_options` yourself, the gateway asks the
  provider to include usage, and you receive it as the last chunk before `[DONE]`. Usage is what
  makes cost, budgets, quotas and caching work for streams. If you set your own `stream_options`
  without `"include_usage": true`, the request is served but is recorded with no tokens and cost 0,
  and is not cached.
- **Fallback happens before the first chunk.** A failure before any data is sent is retried and can
  fall back to another model, exactly like a plain request, and the headers describe the model that
  answered. Once the first chunk is out the gateway cannot change model.
- **A failure in the middle of a stream** is sent as an error event (same shape as every error),
  followed by `[DONE]`. The HTTP status is already `200` by then.

  ```text
  data: {"error": {"message": "Lost connection to Groq", "type": "api_error", "param": null, "code": "provider_error"}}

  data: [DONE]
  ```
- **Client disconnects** are recorded with status `client_disconnected` and the tokens seen so far.
- A cached streamed answer is replayed chunk by chunk, with the recorded chunks and usage.

### Errors you can get here

| HTTP | `code` | Cause |
|---|---|---|
| 400 | *(none)* | Body failed validation; or the provider rejected the request (its own 400 or 422 is passed on, and is not retried or sent to a fallback); or `Idempotency-Key` is invalid, was used with a different body, or was sent with `stream: true` (`param` names the culprit). |
| 401 | `invalid_api_key` | Missing, malformed, unknown, revoked or expired key. |
| 403 | `permission_denied` | The key may not use the model (or any model behind the alias). |
| 404 | `model_not_found` | Unknown model, or its provider is not configured. |
| 409 | `conflict` | Another request with the same `Idempotency-Key` is still running. |
| 429 | `rate_limit_exceeded` | The key's requests-per-minute limit is used up. |
| 429 | `token_quota_exceeded` | The key's token quota for its window is used up. |
| 429 | `budget_exceeded` | The key's monthly budget is used up (type `insufficient_quota`). |
| 429 | `provider_rate_limited` | The provider answered 429 on every model that was tried. |
| 502 | `provider_error` | The provider failed on every model that was tried (5xx, other unexpected status, invalid response, lost connection). |
| 503 | `limits_unavailable` | Redis is down and the key is fail-closed (`fail_open: false`). |
| 503 | `models_unavailable` | Every model for this request has an open circuit. Includes `Retry-After: 30`. |
| 504 | `provider_timeout` | The provider did not answer in time on every model that was tried. |
| 500 | `internal_error` | An unexpected gateway error. |

Full details, retry advice and the shape of the error body are in [errors.md](errors.md).

---

## `GET /v1/models`

Lists what the calling key may use. The list is **filtered per key**.

```bash
curl http://localhost:8000/v1/models -H "Authorization: Bearer $GATEWAY_KEY"
```

```json
{
  "object": "list",
  "data": [
    { "id": "groq/gpt-oss-20b",  "object": "model", "created": 0, "owned_by": "groq" },
    { "id": "groq/gpt-oss-120b", "object": "model", "created": 0, "owned_by": "groq" },
    { "id": "fast",              "object": "model", "created": 0, "owned_by": "gateway" }
  ]
}
```

- Catalog models come first (in `models.toml` order), then aliases (`owned_by` is `gateway`).
- A model is listed only if its provider is configured **and** the key is allowed to use it.
- An alias is listed when the key may use the alias's **default** model.
- `created` is always `0`.

---

## `GET /health`

Liveness probe. Always `200` while the process runs. It does not touch Postgres or Redis.

```json
{ "status": "ok" }
```

## `GET /ready`

Readiness probe. Runs `select 1` against Postgres and `PING` against Redis.

```json
{ "status": "ready", "postgres": "ok", "redis": "ok" }
```

If either check fails the status code is `503` and the body names the culprit:

```json
{ "status": "not_ready", "postgres": "ok", "redis": "unavailable" }
```

Neither probe needs a key. The Docker image's `HEALTHCHECK` uses `/health`.

---

## Built-in FastAPI documentation

FastAPI's generated pages are enabled: `/docs` (Swagger UI), `/redoc` and `/openapi.json`. They
describe the request and response models. **They are public in the current build** (no key needed);
they expose only the API's shape, not data. To switch them off, create the app with
`FastAPI(docs_url=None, redoc_url=None, openapi_url=None)`.
The admin UI also has a **Docs** tab with this reference.
