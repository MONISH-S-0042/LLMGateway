# How it works

This page explains what happens to a request, how each protection works, and where the state lives.
The numbers in the examples are real (they come from running the gateway), and each rule below is
covered by a test.

- [The life of a request](#the-life-of-a-request)
- [Authentication](#authentication)
- [Limits: requests, tokens, money](#limits-requests-tokens-money)
- [Retries, fallbacks and the circuit breaker](#retries-fallbacks-and-the-circuit-breaker)
- [Exact cache](#exact-cache)
- [Request coalescing](#request-coalescing)
- [Idempotency keys](#idempotency-keys)
- [Cost and usage records](#cost-and-usage-records)
- [Where the state lives](#where-the-state-lives)
- [When something is down](#when-something-is-down)

---

## The life of a request

```mermaid
flowchart TD
    A["Client request<br/>POST /v1/chat/completions"] --> B["1. Authenticate the gw- key<br/>Redis cache, then Postgres"]
    B -->|bad key| E1["401"]
    B --> C["2. Validate the body"]
    C -->|invalid| E2["400"]
    C --> D["3. Requests per minute check"]
    D -->|over limit| E3["429 rate_limit_exceeded"]
    D --> F["4. Resolve the model<br/>alias rules, allowed models"]
    F -->|unknown or not allowed| E4["404 or 403"]
    F --> G["5. Token quota check"]
    G -->|used up| E5["429 token_quota_exceeded"]
    G --> H["6. Monthly budget check"]
    H -->|used up| E6["429 budget_exceeded"]
    H --> I["7. Idempotency-Key?<br/>replay, 409 or claim"]
    I -->|replay| R1["Stored answer<br/>Idempotent-Replayed: true"]
    I --> J["8. Exact cache lookup<br/>then coalescing"]
    J -->|hit or coalesced| R2["Cached answer<br/>no provider call"]
    J -->|miss| K["9. Call the model<br/>retries, fallbacks, circuit breaker"]
    K -->|all failed| E7["502, 504, 429 or 503"]
    K --> L["10. Answer the client"]
    L --> M["Background: usage record, token and<br/>budget counters, cache store"]
```

The order matters and is deliberate:

- **Authentication runs before validation**, so an anonymous caller learns nothing about the body rules.
- **The requests-per-minute check runs before the model is resolved**, so even requests for unknown
  models count against the limit and cannot be used to probe for free.
- **The token and budget checks run after the model is resolved** and before any money is spent.
- Cache hits and replays still count as requests, because the limit protects the gateway as well as
  the provider.

Every request, whatever its outcome, ends with one usage record (see
[Cost and usage records](#cost-and-usage-records)).

---

## Authentication

A client key looks like `gw-` plus 43 random URL-safe characters. Creating a key stores only the
**SHA-256 hash** and an 8-character display prefix. The secret is returned once. Because the key is
random and long, a fast hash is safe here (there is nothing to brute-force like a password).

On each request:

1. The hash is looked up in Redis (`auth:<hash>`). A hit returns the key's settings, with no
   database query, unless its `expires_at` has passed.
2. On a miss, Postgres is read; revoked, expired and unknown keys are refused with `401`.
3. A valid key's settings are cached for `AUTH_CACHE_TTL_SECONDS` (default 60). Refused keys are
   **never** cached.

`PATCH` and `revoke` delete the cache entry in the same call, so admin changes are visible
immediately. If Redis is down, authentication reads Postgres every time and still works.

The admin key is separate: one secret from the environment, compared in constant time.

---

## Limits: requests, tokens, money

Three independent limits can be set on a key. Each is optional, and a key without any limit
never touches Redis for limiting.

### Requests per minute (`rpm_limit`)

A **sliding window** of 60 seconds, kept as a sorted set in Redis and updated by one Lua script, so
concurrent requests cannot slip past the limit. The script uses the Redis server's clock, so
several gateway processes agree.

Example, `rpm_limit = 3`:

| Time | Request | Result | `Remaining` | `Reset` |
|---|---|---|---|---|
| 0 s | 1 | allowed | 2 | 60s |
| 10 s | 2 | allowed | 1 | 50s |
| 20 s | 3 | allowed | 0 | 40s |
| 30 s | 4 | **429**, `Retry-After: 30` | 0 | 30s |
| 61 s | 5 | allowed (request 1 left the window) | 0 | 9s |

Refused requests are **not** added to the window, so hammering a blocked key does not extend the
block. Requests that later fail (bad model, provider error) still count.

### Token quota (`token_limit` per `token_window_minutes`)

"No more than N tokens in the last W minutes", default window 360 minutes (6 hours).

The window is split into at most 60 buckets so it can be stored cheaply. A bucket is
`ceil(W / 60)` minutes long: a 360-minute window uses sixty 6-minute buckets, a 60-minute window uses
sixty 1-minute buckets.

- **After** an answer, its `total_tokens` are added to the current bucket (an atomic Redis counter
  that expires on its own).
- **Before** a request, the gateway adds up the buckets in the window. If the sum is already at or
  above the limit, the request gets `429 token_quota_exceeded`, and `Retry-After` says when the
  oldest used bucket drops out.

Because tokens are only known after the answer, the request that crosses the line is still served,
and the next one is refused. Real output with `token_limit = 10`: the first request used 21 tokens
and succeeded with `X-RateLimit-Remaining-Tokens: 0`; the second got `429` with
`Retry-After: 3554`.

### Monthly budget (`monthly_budget_usd`)

A spending cap in USD for the current **UTC calendar month**, kept in micro-dollars.

- A Redis counter `budget:<key id>:<YYYY-MM>` holds the month's spend. Each answer's cost is added
  to it.
- If the counter does not exist (first request of the month, or Redis was wiped), it is **rebuilt
  from the usage log in Postgres** (`sum(cost_micro_usd)` since the first of the month), so a Redis
  restart never gives a key a free month.
- Before a request: if `spent >= budget`, the request gets `429 budget_exceeded` (error type
  `insufficient_quota`) with the message `Monthly budget of $X is used up; it resets at the start of
  next month (UTC)`.
- Like the token quota, it is checked *before* the call, so one request can overshoot the cap.
- Failed requests, cache hits and replays cost 0.

### When Redis is unavailable (`fail_open`)

| `fail_open` | A limited request during a Redis outage |
|---|---|
| `false` (default) | Rejected with `503 limits_unavailable`: no limit can be enforced, so no money is risked. |
| `true` | Served without limits, with a warning in the log. |

A key with **no** limits is served normally either way.

---

## Retries, fallbacks and the circuit breaker

### Which errors do what

| What the provider does | Gateway error | Retried? | Falls back to the next model? | Counts toward the breaker? |
|---|---|---|---|---|
| Connection failed or lost | `provider_error` (502) | yes | yes | yes |
| HTTP 500, 502, 503, 504 | `provider_error` (502) | yes | yes | yes |
| Other unexpected status (401, 403, 404, ...) or unreadable response | `provider_error` (502) | no | yes | yes |
| HTTP 429 | `provider_rate_limited` (429) | no | yes | yes |
| Timeout | `provider_timeout` (504) | no | yes | yes |
| HTTP 400 or 422 | `invalid_request_error` (400) | no | **no**, the request itself is bad | no |

### Retries

A failed call is repeated up to `RETRY_MAX_ATTEMPTS` times in total (default 3), waiting a random
time between 0 and `min(4 s, 0.5 s × 2^k)` before each retry. This applies per model. For streams,
only **opening** the stream is retried: once the first chunk has been sent, the gateway cannot take
it back.

### Fallbacks

The model you asked for is the first candidate. Its `fallbacks` (from `models.toml`) follow, but
**only those the key is allowed to use and whose provider is configured**. Each candidate gets its
own retries. The first one to succeed answers; the response then carries
`X-Gateway-Served-Model` and `X-Gateway-Fallback-From`.

- If every candidate fails, the **first** error is returned.
- A restricted key is never moved to a model outside its `allowed_models`.
- An answer produced by a fallback is **not** cached under the requested model.

### Circuit breaker

A breaker per model, stored in Redis so every gateway process shares it. It stops the gateway from
sending traffic (and waiting through retries) to a model that is clearly down.

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: failures reach the threshold
    Open --> HalfOpen: cooldown ends
    HalfOpen --> Closed: trial request succeeds
    HalfOpen --> Open: trial request fails
```

- **Closed** (gauge `0`): normal. Each failed model call (after its retries) adds 1 to a failure
  counter that resets after `BREAKER_WINDOW_SECONDS` (60) without a new failure.
- **Open** (gauge `1`): when the counter reaches `BREAKER_FAILURE_THRESHOLD` (5), the model is
  skipped for `BREAKER_COOLDOWN_SECONDS` (30). Requests go straight to the next fallback.
- **Half-open** (gauge `2`): after the cooldown, one request at a time (a 10-second claim) is let
  through as a trial. Success closes the circuit and clears the counter; failure opens it again.
- Setting the threshold to `0` disables the breaker. If Redis is unreachable the breaker lets calls
  through.
- If every candidate is skipped because its circuit is open, the client gets
  `503 models_unavailable` with `Retry-After: 30`.

In the committed benchmark, the primary model was failing for 60 of 120 seconds. Clients with
fallbacks saw 100% success throughout, and clients without fallbacks saw errors only while the
model was down (see the [README](../README.md#benchmarks)).

---

## Exact cache

An **opt-in**, **exact-match** cache. It returns a stored answer only for a request that is
byte-for-byte equivalent to an earlier one. There is no semantic ("similar question") matching, on
purpose: a wrong answer served to the wrong question is worse than a cache miss.

### When a request is cacheable

All of these must hold:

1. The key has `cache_enabled: true`.
2. `temperature` is exactly `0`. (An omitted temperature is **not** cacheable: the provider's
   default is not deterministic.)
3. `n` is omitted or `1`.
4. The request does not send `X-Gateway-Cache: bypass`.

`bypass` still marks the response `X-Gateway-Cache: bypass` but skips both the lookup and the store.

### What identifies "the same request"

The cache key is `cache:<team id>:<sha256 of the request>`, where the request is the normalised JSON
body with:

- **null fields removed**, keys sorted, so formatting and field order do not matter;
- **`user` and `metadata` ignored** (they never change the answer);
- **`model` replaced by the resolved catalog id**, so an alias and the model it points to share
  entries, and two different aliases that resolve to the same model do too;
- **`stream` normalised**, so a streamed and a plain request have separate entries;
- everything else (messages, `temperature`, `max_tokens`, `tools`, ...) taken as is. Any difference,
  even one character, is a different entry.

The key includes the **team id**: teams never see each other's answers.

### What gets stored

Only complete, healthy answers:

- exactly one choice with `finish_reason: "stop"` (a truncated or tool-calling answer is not stored);
- no larger than `CACHE_MAX_ENTRY_BYTES` (256 KiB);
- produced by the requested model itself, not a fallback;
- for streams, additionally: the stream ended normally and included the usage chunk.

The entry holds the answer, the model names and the original cost. **It does not hold the prompt.**
It lives for `CACHE_TTL_SECONDS` (1 hour by default).

### What a hit does

- The provider is not called. Latency drops to a Redis read (about 23 ms median in the benchmark).
- The response has `X-Gateway-Cache: hit` and `Age: <seconds>`.
- No tokens count against the quota and no money against the budget.
- The usage record has cost 0 and `saved_micro_usd` set to what the original call cost, which is
  what the Usage page and `gateway_saved_micro_usd_total` report.
- A cached stream is replayed chunk by chunk, including the final usage chunk.
- It still counts as a request for `rpm_limit`.

The cache never makes a request fail: a Redis error on lookup or store is treated as a miss, and a
damaged entry is ignored and overwritten.

**Purge:** `DELETE /admin/cache` (everything) or `DELETE /admin/cache?team_id=N`.

Cache results are reported through the `X-Gateway-Cache` header values `miss`, `hit`, `coalesced`
and `bypass`; a request that is not cacheable has no such header.

---

## Request coalescing

When several **identical cacheable** requests arrive at the same moment, only the first (the
*leader*) calls the provider. The others (the *followers*) wait for its answer and get it as
`X-Gateway-Cache: coalesced`. This protects a model from a burst of duplicate questions before the
first answer has even reached the cache.

- Followers wait at most `COALESCE_WAIT_SECONDS` (60). If the leader fails, times out or produces
  nothing storable, each follower makes its own call (reported as `miss`).
- Coalescing works for streamed requests too: followers get the leader's stream replayed.
- Different teams, models or bodies never share a slot, because the slot key is the cache key.
- It is **in memory, per process**. With several gateway processes, only requests that reach the
  same process coalesce; once the first answer is stored, the cache itself is shared by all.
- Non-cacheable requests are never coalesced.

In the benchmark, 15,512 requests for 20 distinct prompts caused 20 provider calls.

---

## Idempotency keys

For clients that retry (after a timeout, a dropped connection, a crash), an `Idempotency-Key`
header makes the retry return the **first** result instead of running, and paying, again.

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-42" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "hello"}]}'
```

How a request with the header is decided (the record is stored in Redis, scoped to **your gateway
key**, with the header value hashed):

| The record for `(your key, Idempotency-Key)` is... | Result |
|---|---|
| absent | The request is claimed and runs normally. |
| done, and the request body is identical | The stored answer is returned with `Idempotent-Replayed: true`. The provider is not called. |
| done or running, but the body is **different** | `400`, `param: Idempotency-Key` |
| still running (first attempt in progress) | `409 conflict`; retry shortly |
| unreadable (Redis error) | The header is ignored and the request just runs. |

- "Identical body" means the whole normalised request body (not just the messages).
- A successful run replaces the claim with the result, kept for `IDEMPOTENCY_TTL_SECONDS` (24 hours).
  A **failed** run deletes the claim, so a retry really runs. A claim that is never finished
  expires after 5 minutes.
- The stored answer keeps the fallback headers of the original. The replay carries the **current**
  rate-limit headers.
- A replay counts as a request for `rpm_limit`, uses no tokens, and is logged with cost 0,
  `cache_status = idempotent-replay` and `saved_micro_usd` = the original cost.
- Streamed requests cannot use the header (`400`, `param: stream`).
- A result larger than `CACHE_MAX_ENTRY_BYTES` is not kept, so a retry of it runs again.

---

## Cost and usage records

Each request ends with one `UsageRecord`, written to Postgres by a background batch writer so the
client never waits for the database.

1. The handler puts the record on an in-memory queue (up to 100,000 waiting records).
2. One background task takes up to 500 records at a time. It first **updates the Redis counters**
   (token buckets and the month's budget), then **inserts the rows** with one bulk statement. This
   order means a budget rebuilt from Postgres never double-counts a batch that is in flight.
3. If a bulk insert fails, the rows are retried one by one so a single bad row cannot take the others
   down. After 3 consecutive failures the remaining rows of the batch are given up on.
4. Anything that could not be written is counted in `gateway_usage_records_lost_total`, and the queue
   depth is `gateway_usage_queue_size`. On shutdown the writer flushes the queue (up to 15 seconds).

The fields recorded include the key and team, the model that answered and the model that was
requested, the provider, status (`success`, `error` or `client_disconnected`), HTTP status, error
code, token counts, cost, latency, time to first chunk for streams, the cache status
(`hit`, `miss`, `coalesced`, `bypass`, `idempotent-replay`, or none), the money saved and the
provider-cached prompt tokens. **Prompts and answers are not stored in Postgres.**

### Cost

See [the formula and a worked example](configuration.md#model-fields). In short, the gateway reads
`usage` from the provider's response (or the final stream chunk), prices it with the numbers in
`models.toml`, and rounds up to a whole micro-dollar. Tokens the provider reports as served from its
prompt cache (`prompt_tokens_details.cached_tokens`) use the cheaper `cached_input_usd_per_million`
when the model has one.

---

## Where the state lives

### Postgres: durable data

| Table | Holds |
|---|---|
| `teams` | `id`, `name` (unique), `created_at` |
| `virtual_keys` | `id`, `team_id`, `name`, `key_prefix`, `key_hash` (unique), `allowed_models`, `rpm_limit`, `token_limit`, `token_window_minutes`, `monthly_budget_micro_usd`, `fail_open`, `cache_enabled`, `expires_at`, `revoked_at`, `created_at` |
| `usage_logs` | One row per request: ids, request id, model, requested model, provider, upstream model, stream, status, HTTP status, error code, tokens, `cost_micro_usd`, `latency_ms`, `time_to_first_chunk_ms`, `cache_status`, `saved_micro_usd`, `cached_prompt_tokens`, `created_at`. Indexed by `(key_id, created_at)` and `(team_id, created_at)`. |

Tables are created on startup (`create_all`). There are no migrations yet; see
[operations.md](operations.md#known-limitations).

### Redis: fast, disposable state

| Key pattern | Purpose | Lifetime |
|---|---|---|
| `auth:<key hash>` | Cached key settings | `AUTH_CACHE_TTL_SECONDS` |
| `rl:<key id>:rpm` | Sliding-window request log (sorted set) | 60 s |
| `rl:<key id>:tok:<bucket>` | Token usage per time bucket | window plus one bucket |
| `budget:<key id>:<YYYY-MM>` | Month's spend in micro-USD | 35 days |
| `cb:<model>:fails`, `:open`, `:probe` | Circuit breaker state | window / cooldown / 10 s |
| `cache:<team id>:<sha256>` | Cached answers | `CACHE_TTL_SECONDS` |
| `idem:<key id>:<sha256>` | Idempotency claim or stored result | 5 minutes while running, then `IDEMPOTENCY_TTL_SECONDS` |

**Losing Redis** is survivable. Budgets are rebuilt from Postgres. Request and token windows start
empty (so a key may briefly get a fresh allowance), and the cache, idempotency records and breaker
state start empty.

---

## When something is down

| Failure | What happens |
|---|---|
| **A provider** is failing | Retries, then fallbacks, then the circuit opens and the model is skipped. See above. |
| **Every model** for a request is failing | The first error is returned: `502`, `504` or `429`. If all circuits are open, `503 models_unavailable`. |
| **Redis** is down | `/ready` returns `503`. Keys without limits keep working (authentication falls back to Postgres; the cache and idempotency are skipped). Keys with limits get `503 limits_unavailable`, or are served unlimited if `fail_open` is true. Admin routes still work. The breaker lets calls through. |
| **Postgres** is down | `/ready` returns `503`; `/health` stays `200`. Keys whose settings are in the Redis auth cache are still served, but their usage rows cannot be written and are counted as lost (`gateway_usage_records_lost_total`), so spend is unrecorded for that time. Admin routes and keys that are not cached get `500 internal_error`. The gateway reconnects by itself when Postgres returns. |
| **The gateway restarts** | The usage queue is flushed (up to 15 s) and in-flight background writes finish before exit. Requests still being answered are cut off. |
