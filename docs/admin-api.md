# Admin API reference

The admin API manages teams, keys, the cache and reporting. It is what the [admin UI](../README.md#admin-ui)
calls, and you can call it with `curl` or any HTTP client.

| Method | Path | Purpose |
|---|---|---|
| `POST` | [`/admin/teams`](#post-adminteams) | Create a team |
| `GET` | [`/admin/teams`](#get-adminteams) | List teams with their key counts |
| `POST` | [`/admin/keys`](#post-adminkeys) | Create a gateway key (the secret is shown **once**) |
| `GET` | [`/admin/keys`](#get-adminkeys) | List keys, optionally for one team |
| `PATCH` | [`/admin/keys/{key_id}`](#patch-adminkeyskey_id) | Change a key's limits, models or flags |
| `POST` | [`/admin/keys/{key_id}/revoke`](#post-adminkeyskey_idrevoke) | Revoke a key |
| `GET` | [`/admin/usage`](#get-adminusage) | Usage, cost and cache report |
| `DELETE` | [`/admin/cache`](#delete-admincache) | Purge cached answers |
| `GET` | [`/admin/models`](#get-adminmodels) | The loaded model catalog and aliases |
| `GET` | [`/metrics`](#get-metrics) | Prometheus metrics |

## Authentication

Every route on this page needs the **admin key**, the value of the `ADMIN_API_KEY` environment
variable:

```http
Authorization: Bearer <ADMIN_API_KEY>
```

- A missing or wrong key gives `401` with `code: invalid_api_key` and the message
  `Invalid or missing admin key`. The comparison is constant-time.
- A gateway key (`gw-...`) does **not** work here.
- The admin key is checked **before** the body or parameters are validated.
- There is exactly one admin key and no login or session. Rotate it by changing the environment
  variable and restarting.

All examples below use:

```bash
export ADMIN="Authorization: Bearer $ADMIN_API_KEY"
```

Errors use the shape in [errors.md](errors.md). Validation errors give `400`, with `param` set to
the field (`name`, `rpm_limit`) or, for URL and query values, `path.key_id` / `query.group_by`.

---

## Teams

A team groups keys. Usage reports and cache entries are separated per team.

### `POST /admin/teams`

Creates a team. Status `201`.

**Body**

| Field | Type | Required | Rules |
|---|---|---|---|
| `name` | string | yes | 1 to 100 characters, unique |

```bash
curl -X POST http://localhost:8000/admin/teams -H "$ADMIN" -H "Content-Type: application/json" \
  -d '{"name": "platform"}'
```

```json
{ "id": 1, "name": "platform", "created_at": "2026-12-16T05:07:40.843999Z", "key_count": 0 }
```

**Errors:** `409 conflict` (`param: name`) when the name already exists; `400` for an empty or
over-long name.

### `GET /admin/teams`

Lists all teams ordered by id. Returns an array of the same objects, with `key_count` counting all of the team's keys (revoked ones included).

```bash
curl http://localhost:8000/admin/teams -H "$ADMIN"
```

---

## Keys

A key is what applications use to call the gateway. The secret looks like `gw-` followed by 43
URL-safe characters. Only its SHA-256 hash is stored, so it **cannot be shown again**.

### `POST /admin/keys`

Creates a key. Status `201`. The response contains the full secret in `key`: copy it now.

**Body**

| Field | Type | Required | Default | Rules and meaning |
|---|---|---|---|---|
| `team_id` | integer | yes | | An existing team. |
| `name` | string | yes | | 1 to 100 characters. A label for you. |
| `allowed_models` | array of strings | no | `null` (all models) | At least one entry when given. Each must be a **catalog model id** from `models.toml`. **Aliases are not accepted here** (`"fast"` returns `Unknown model 'fast'`). An alias works for a key when the key may use one of the models behind it. |
| `expires_in_days` | integer | no | `null` (never) | Greater than 0. The key stops working this many days from now. |
| `rpm_limit` | integer | no | `null` (none) | Greater than 0. Requests per minute (sliding 60-second window). |
| `token_limit` | integer | no | `null` (none) | Greater than 0. Tokens allowed per window. |
| `token_window_minutes` | integer | no | `null` (server default, 360) | 1 to 43200 (30 days). The length of the token window. |
| `monthly_budget_usd` | number | no | `null` (none) | Greater than 0. Stored in micro-dollars (`round(usd × 1,000,000)`, at least 1). Resets at the start of each UTC month. |
| `fail_open` | boolean | no | `false` | What to do when Redis is down. `false` rejects limited requests with `503`; `true` lets them through unlimited. |
| `cache_enabled` | boolean | no | `false` | Opt this key in to the [exact cache](how-it-works.md#exact-cache). |

```bash
curl -X POST http://localhost:8000/admin/keys -H "$ADMIN" -H "Content-Type: application/json" -d '{
  "team_id": 1,
  "name": "ci-bot",
  "allowed_models": ["groq/gpt-oss-20b", "groq/gpt-oss-120b"],
  "expires_in_days": 30,
  "rpm_limit": 60,
  "token_limit": 100000,
  "token_window_minutes": 60,
  "monthly_budget_usd": 5,
  "cache_enabled": true
}'
```

```json
{
  "id": 1,
  "team_id": 1,
  "name": "ci-bot",
  "key_prefix": "gw-UJZJz",
  "allowed_models": ["groq/gpt-oss-20b", "groq/gpt-oss-120b"],
  "rpm_limit": 60,
  "token_limit": 100000,
  "token_window_minutes": 60,
  "monthly_budget_micro_usd": 5000000,
  "monthly_budget_usd": 5.0,
  "fail_open": false,
  "cache_enabled": true,
  "status": "active",
  "expires_at": "2027-01-15T05:07:40.906935Z",
  "revoked_at": null,
  "created_at": "2026-12-16T05:07:40.908010Z",
  "key": "gw-UJZJzbw-BKRVyfsbLnK98NR1aZKXmYmDDN_SbuKvaKQ"
}
```

**Errors:** `404 not_found` (`param: team_id`) for an unknown team; `400` (`param: allowed_models`)
for an unknown model id; `400` for any value outside the rules above.

### The key object

Every key route returns this object (`GET /admin/keys` returns an array of them). Only
`POST /admin/keys` adds the `key` secret.

| Field | Type | Meaning |
|---|---|---|
| `id` | integer | Key id, used in URLs and usage reports. |
| `team_id` | integer | Owning team. |
| `name` | string | Label. |
| `key_prefix` | string | First 8 characters of the secret (`gw-` plus 5), enough to recognise a key. |
| `allowed_models` | array or null | `null` means every model. |
| `rpm_limit` | integer or null | Requests per minute. |
| `token_limit` | integer or null | Tokens per window. |
| `token_window_minutes` | integer or null | `null` means the server default (`DEFAULT_TOKEN_WINDOW_MINUTES`). |
| `monthly_budget_micro_usd` | integer or null | Budget in micro-dollars. |
| `monthly_budget_usd` | number or null | The same budget in dollars. |
| `fail_open` | boolean | Behaviour when Redis is unavailable. |
| `cache_enabled` | boolean | Whether the exact cache is on for this key. |
| `status` | string | `active`, `expired` (past `expires_at`) or `revoked`. Revoked wins over expired. |
| `expires_at` | datetime or null | When the key stops working. |
| `revoked_at` | datetime or null | When it was revoked. |
| `created_at` | datetime | Creation time (UTC). |

### `GET /admin/keys`

Lists keys ordered by id, including revoked and expired ones.

| Query parameter | Type | Meaning |
|---|---|---|
| `team_id` | integer | Only this team's keys. |

```bash
curl "http://localhost:8000/admin/keys?team_id=1" -H "$ADMIN"
```

### `PATCH /admin/keys/{key_id}`

Changes a key. Only the fields you send change. Sending `null` for a limit removes it. The change
takes effect immediately (the key's cached login entry is cleared).

| Path parameter | Type | Meaning |
|---|---|---|
| `key_id` | integer | The key to change. |

**Body** (all optional)

| Field | Type | Rules |
|---|---|---|
| `allowed_models` | array or null | At least one model id; `null` allows every model. |
| `rpm_limit` | integer or null | Greater than 0, or `null` to remove. |
| `token_limit` | integer or null | Greater than 0, or `null` to remove. |
| `token_window_minutes` | integer or null | 1 to 43200, or `null` for the server default. |
| `monthly_budget_usd` | number or null | Greater than 0, or `null` to remove. |
| `fail_open` | boolean | **Cannot be `null`.** |
| `cache_enabled` | boolean | **Cannot be `null`.** |

What you cannot change: `name`, `team_id` and the expiry. Unknown fields are ignored. An empty
body `{}` changes nothing and returns the key.

```bash
curl -X PATCH http://localhost:8000/admin/keys/2 -H "$ADMIN" -H "Content-Type: application/json" \
  -d '{"rpm_limit": 120, "monthly_budget_usd": 0.5, "cache_enabled": true}'
```

**Errors:** `404 not_found` (`param: key_id`); `400` (`param: key_id`, `Key N is expired or
revoked`) because dead keys cannot be edited; `400` (`param: fail_open` or `cache_enabled`) for a
`null` flag; `400` (`param: allowed_models`) for an unknown model id.

### `POST /admin/keys/{key_id}/revoke`

Revokes a key. The key stops working at once. Revoking is idempotent: a second call returns the key
unchanged and keeps the original `revoked_at`. The key's usage history stays.

```bash
curl -X POST http://localhost:8000/admin/keys/3/revoke -H "$ADMIN"
```

Returns the key object with `"status": "revoked"`. **Errors:** `404 not_found`.

---

## `GET /admin/usage`

A usage, cost and cache report built from the usage log. Every request that gets past
authentication and body validation is a row, including provider errors, rate-limited requests,
cache hits and replays. Requests rejected for a bad key, or for a malformed body, never reach the
route and are not logged.

**Query parameters**

| Parameter | Type | Default | Meaning |
|---|---|---|---|
| `group_by` | `model`, `key`, `team` or `day` | `model` | How `groups` is split. |
| `team_id` | integer | all | Only this team. |
| `key_id` | integer | all | Only this key. |
| `since` | ISO 8601 datetime | first moment of the current UTC month | Start, inclusive. |
| `until` | ISO 8601 datetime | now | End, exclusive. |

A date or datetime **without a time zone is read as UTC** (`2026-12-01` means `2026-12-01T00:00:00Z`).
`since` must be earlier than `until`, otherwise `400` (`param: since`). A `group_by` outside the
four values gives `400` (`param: query.group_by`).

**How groups are named and ordered**

| `group_by` | `group` value | Order |
|---|---|---|
| `model` | the model id that answered (for example `groq/gpt-oss-20b`) | most expensive first |
| `key` | the key id as a string | most expensive first |
| `team` | the team id as a string | most expensive first |
| `day` | `YYYY-MM-DD` (UTC) | oldest first; days with no traffic are absent |

```bash
curl "http://localhost:8000/admin/usage?group_by=model&since=2026-12-01&until=2026-12-31" -H "$ADMIN"
```

```json
{
  "since": "2026-12-01T00:00:00Z",
  "until": "2026-12-31T00:00:00Z",
  "group_by": "model",
  "totals": {
    "requests": 24, "errors": 8,
    "prompt_tokens": 15, "completion_tokens": 260, "total_tokens": 275,
    "cost_micro_usd": 160, "cost_usd": 0.00016,
    "avg_latency_ms": 179,
    "cache_hits": 1, "cache_misses": 1, "idempotent_replays": 1,
    "saved_micro_usd": 16, "saved_usd": 0.000016,
    "cached_prompt_tokens": 0
  },
  "groups": [
    { "group": "groq/gpt-oss-120b", "requests": 9, "errors": 0, "...": "same fields as totals" }
  ]
}
```

**Fields** (the same in `totals` and in every group)

| Field | Meaning |
|---|---|
| `requests` | Number of logged requests. |
| `errors` | Requests that ended with an error. |
| `prompt_tokens`, `completion_tokens`, `total_tokens` | Sums of what the provider reported. Cache hits and replays add none. |
| `cost_micro_usd`, `cost_usd` | Money spent, from your `models.toml` prices. 1 USD = 1,000,000 micro-USD. |
| `avg_latency_ms` | Average end-to-end latency, rounded; `null` if no rows. |
| `cache_hits` | Answers from the cache (`hit`) or shared with an identical request in flight (`coalesced`). |
| `cache_misses` | Cacheable requests that had to go to the provider. |
| `idempotent_replays` | Retries answered from a stored idempotent result. |
| `saved_micro_usd`, `saved_usd` | What the cache and replays avoided spending (the original cost of each reused answer). |
| `cached_prompt_tokens` | Prompt tokens the **provider** served from its own prompt cache (billed at the cheaper cached price). |

The groups always add up to the totals.

---

## `DELETE /admin/cache`

Deletes cached answers from Redis. Idempotency records and login entries are not touched.

| Query parameter | Type | Meaning |
|---|---|---|
| `team_id` | integer | Only this team's entries. Without it, every entry is deleted. |

```bash
curl -X DELETE "http://localhost:8000/admin/cache?team_id=1" -H "$ADMIN"
```

```json
{ "deleted": 1 }
```

`deleted` is the number of entries removed. Entries also expire on their own after `CACHE_TTL_SECONDS`.

---

## `GET /admin/models`

Returns the catalog and aliases the gateway loaded at startup (from `models.toml`) and which
providers are active. The admin UI's **Models** page is built from this.

```bash
curl http://localhost:8000/admin/models -H "$ADMIN"
```

```json
{
  "providers": ["gemini", "groq"],
  "models": [
    {
      "id": "groq/gpt-oss-20b",
      "provider": "groq",
      "upstream_model": "openai/gpt-oss-20b",
      "input_usd_per_million": 0.17,
      "output_usd_per_million": 0.36,
      "cached_input_usd_per_million": 0.085,
      "timeout_seconds": null,
      "fallbacks": ["groq/gpt-oss-120b", "gemini/3.5-flash-lite"]
    }
  ],
  "aliases": [
    {
      "name": "auto",
      "default": "groq/gpt-oss-20b",
      "rules": [
        { "use": "gemini/3.8-flash", "prompt_tokens_over": null, "has_images": true, "has_tools": null, "wants_json": null }
      ]
    }
  ]
}
```

`providers` lists only providers that have an API key (a missing `GEMINI_API_KEY` means `gemini`
is absent, and its models cannot be used). The prices are the ones in `models.toml`, in USD per
million tokens.

---

## `GET /metrics`

Prometheus text format (`text/plain; version=1.0.0; charset=utf-8`). It needs the admin key, like everything else
here, and it is hidden from the generated OpenAPI schema. The gateway's own metrics are described in
[operations.md](operations.md#metrics); the standard Python and process collectors are included too.

```bash
curl http://localhost:8000/metrics -H "$ADMIN"
```
