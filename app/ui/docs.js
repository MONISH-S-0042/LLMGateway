"use strict";

/* The API reference shown on the Docs tab. It is plain data: app.js draws it (as text, never as HTML).
   The same reference is written out in docs/*.md for GitHub. tests/unit/test_docs.py compares both
   with the real routes, settings, error codes and metrics, so they cannot silently drift apart.

   Row formats
     body / params:  [name, type, required, description]
     headers:        [name, required, description]
     errors:         [http status, code, when]
   `like this` in a description is drawn as code. {{origin}} in an example becomes this page's address. */

const DOCS = {
  intro: [
    "The gateway speaks the OpenAI chat API, so the official OpenAI SDKs work by changing only the base URL and the key. Everything below is also available as Markdown in the docs folder of the repository.",
    "Gateway keys start with `gw-` and call the client routes. The admin key (the ADMIN_API_KEY environment variable) calls the admin routes and this page's data. They are different secrets and never open each other's routes.",
  ],

  start: `# 1. Create a team and a key with the admin key
curl -X POST {{origin}}/admin/teams -H "Authorization: Bearer $ADMIN_API_KEY" \\
  -H "Content-Type: application/json" -d '{"name": "platform"}'

curl -X POST {{origin}}/admin/keys -H "Authorization: Bearer $ADMIN_API_KEY" \\
  -H "Content-Type: application/json" -d '{"team_id": 1, "name": "my-app"}'
# the response contains "key": "gw-..." (shown only once)

# 2. Call a model with the gateway key
curl {{origin}}/v1/chat/completions -H "Authorization: Bearer $GATEWAY_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "fast", "messages": [{"role": "user", "content": "Say hello"}]}'`,

  python: `from openai import OpenAI

client = OpenAI(base_url="{{origin}}/v1", api_key="gw-...")
reply = client.chat.completions.create(
    model="fast",
    messages=[{"role": "user", "content": "Say hello"}],
)
print(reply.choices[0].message.content)`,

  groups: [
    {
      id: "client",
      title: "Client API",
      blurb: "Called by your applications with a gateway key (gw-...). OpenAI compatible.",
      endpoints: [
        {
          id: "chat-completions", method: "POST", path: "/v1/chat/completions", auth: "gateway",
          title: "Create a chat completion",
          summary: "Runs one chat completion with retries, fallbacks, rate limits, budgets, optional caching and usage logging around it. Plain or streamed.",
          notes: [
            "Fields not listed under Body are accepted and forwarded to the provider unchanged (`tools`, `tool_choice`, `response_format`, `stream_options`, `user`, ...).",
            "`model` is a model id from models.toml or an alias. The `model` in the response is always the id of the model that really answered.",
            "With `stream: true` the answer is server-sent events ending in `data: [DONE]`. Usage is requested automatically and arrives as the last chunk before it. A failure after the first chunk arrives as an error event.",
            "Checks run in this order: key, body, requests per minute, model, token quota, monthly budget, idempotency, cache, then the provider.",
          ],
          headers: [
            ["Authorization", "yes", "`Bearer gw-...`"],
            ["Content-Type", "yes", "`application/json`"],
            ["Idempotency-Key", "no", "1 to 255 printable characters. A retry with the same key and body returns the first result. Not allowed with `stream: true`."],
            ["X-Gateway-Cache", "no", "`bypass` skips the cache lookup and store for this request. Only matters when the key has the cache on."],
          ],
          body: [
            ["model", "string", "yes", "A model id (for example `groq/gpt-oss-20b`) or an alias (for example `fast`)."],
            ["messages", "array", "yes", "At least one message."],
            ["messages[].role", "string", "yes", "`system`, `user`, `assistant`, `tool` or `developer`."],
            ["messages[].content", "string, array or null", "no", "Text, or parts such as `{\"type\": \"text\", \"text\": \"...\"}` and `{\"type\": \"image_url\", \"image_url\": {\"url\": \"...\"}}`."],
            ["temperature", "number", "no", "0 to 2. Exactly `0` is needed for the exact cache."],
            ["top_p", "number", "no", "0 to 1."],
            ["max_tokens", "integer", "no", "Greater than 0."],
            ["max_completion_tokens", "integer", "no", "Greater than 0."],
            ["n", "integer", "no", "At least 1. Above 1 is never cached."],
            ["stop", "string or array", "no", "Stop sequence(s)."],
            ["seed", "integer", "no", "Passed through."],
            ["stream", "boolean", "no", "Default `false`. `true` returns server-sent events."],
          ],
          responses: [
            {
              status: "200", text: "The provider's response with `model` set to the model that answered.",
              example: `{
  "id": "chatcmpl-daf2a5558f49",
  "object": "chat.completion",
  "created": 1797397667,
  "model": "groq/gpt-oss-20b",
  "choices": [
    {
      "index": 0,
      "message": { "role": "assistant", "content": "Hello! How can I help?" },
      "finish_reason": "stop"
    }
  ],
  "usage": { "prompt_tokens": 9, "completion_tokens": 7, "total_tokens": 16 }
}`,
            },
          ],
          errors: [
            ["400", "—", "Body failed validation (`param` names the field), the provider rejected the request, or the Idempotency-Key was invalid, reused with a different body, or sent with stream."],
            ["401", "invalid_api_key", "Missing, malformed, unknown, revoked or expired key."],
            ["403", "permission_denied", "The key may not use this model, or any model behind the alias."],
            ["404", "model_not_found", "Unknown model, or its provider has no API key."],
            ["409", "conflict", "Another request with the same Idempotency-Key is still running."],
            ["429", "rate_limit_exceeded", "Requests per minute used up. `Retry-After` is set."],
            ["429", "token_quota_exceeded", "Token quota for the window used up. `Retry-After` is set."],
            ["429", "budget_exceeded", "Monthly budget used up (error type `insufficient_quota`)."],
            ["429", "provider_rate_limited", "The provider returned 429 on every model tried."],
            ["502", "provider_error", "The provider failed on every model tried."],
            ["503", "limits_unavailable", "Redis is down and the key is fail-closed."],
            ["503", "models_unavailable", "Every candidate has an open circuit. `Retry-After: 30`."],
            ["504", "provider_timeout", "The provider timed out on every model tried."],
            ["500", "internal_error", "An unexpected gateway error."],
          ],
          example: `curl {{origin}}/v1/chat/completions \\
  -H "Authorization: Bearer $GATEWAY_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "fast", "messages": [{"role": "user", "content": "Say hello"}], "temperature": 0}'`,
        },
        {
          id: "list-models", method: "GET", path: "/v1/models", auth: "gateway",
          title: "List the models this key can use",
          summary: "Catalog models first (in models.toml order), then aliases. Filtered per key: a model is listed only if its provider is configured and the key may use it. An alias is listed when the key may use its default model.",
          responses: [
            {
              status: "200", text: "An OpenAI-style list. `owned_by` is the provider, or `gateway` for aliases. `created` is always 0.",
              example: `{
  "object": "list",
  "data": [
    { "id": "groq/gpt-oss-20b", "object": "model", "created": 0, "owned_by": "groq" },
    { "id": "fast", "object": "model", "created": 0, "owned_by": "gateway" }
  ]
}`,
            },
          ],
          errors: [["401", "invalid_api_key", "Missing, malformed, unknown, revoked or expired key."]],
          example: `curl {{origin}}/v1/models -H "Authorization: Bearer $GATEWAY_KEY"`,
        },
      ],
    },

    {
      id: "admin",
      title: "Admin API",
      blurb: "Called with the admin key: Authorization: Bearer <ADMIN_API_KEY>. A gateway key does not work here.",
      endpoints: [
        {
          id: "create-team", method: "POST", path: "/admin/teams", auth: "admin",
          title: "Create a team",
          summary: "A team groups keys. Usage reports and cache entries are separated per team. Returns 201.",
          body: [["name", "string", "yes", "1 to 100 characters, unique."]],
          responses: [
            {
              status: "201", text: "The new team.",
              example: `{ "id": 1, "name": "platform", "created_at": "2026-12-16T05:07:40.843999Z", "key_count": 0 }`,
            },
          ],
          errors: [
            ["409", "conflict", "A team with this name exists (`param: name`)."],
            ["400", "—", "Empty or over-long name."],
            ["401", "invalid_api_key", "Missing or wrong admin key."],
          ],
          example: `curl -X POST {{origin}}/admin/teams -H "Authorization: Bearer $ADMIN_API_KEY" \\
  -H "Content-Type: application/json" -d '{"name": "platform"}'`,
        },
        {
          id: "list-teams", method: "GET", path: "/admin/teams", auth: "admin",
          title: "List teams",
          summary: "All teams ordered by id. `key_count` counts every key of the team, revoked ones included.",
          responses: [{ status: "200", text: "An array of team objects (same shape as the one returned on creation)." }],
          errors: [["401", "invalid_api_key", "Missing or wrong admin key."]],
          example: `curl {{origin}}/admin/teams -H "Authorization: Bearer $ADMIN_API_KEY"`,
        },
        {
          id: "create-key", method: "POST", path: "/admin/keys", auth: "admin",
          title: "Create a gateway key",
          summary: "Returns 201 with the full secret in `key`. Only its SHA-256 hash is stored, so the secret cannot be shown again.",
          notes: ["`allowed_models` takes catalog model ids only. Aliases are rejected (`Unknown model 'fast'`); an alias works for a key when the key may use one of the models behind it."],
          body: [
            ["team_id", "integer", "yes", "An existing team."],
            ["name", "string", "yes", "1 to 100 characters. A label for you."],
            ["allowed_models", "array of strings", "no", "Catalog model ids, at least one. Default: all models."],
            ["expires_in_days", "integer", "no", "Greater than 0. Default: never expires."],
            ["rpm_limit", "integer", "no", "Greater than 0. Requests per minute (sliding 60 s window). Default: none."],
            ["token_limit", "integer", "no", "Greater than 0. Tokens allowed per window. Default: none."],
            ["token_window_minutes", "integer", "no", "1 to 43200. Default: the server default (360)."],
            ["monthly_budget_usd", "number", "no", "Greater than 0. Resets each UTC month. Default: none."],
            ["fail_open", "boolean", "no", "Default `false`. When Redis is down: `false` rejects limited requests with 503, `true` serves them unlimited."],
            ["cache_enabled", "boolean", "no", "Default `false`. Opts the key in to the exact cache."],
          ],
          responses: [
            {
              status: "201", text: "The key object plus the secret in `key`.",
              example: `{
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
}`,
            },
          ],
          errors: [
            ["404", "not_found", "Unknown team (`param: team_id`)."],
            ["400", "—", "Unknown model id (`param: allowed_models`) or a value outside the rules above."],
            ["401", "invalid_api_key", "Missing or wrong admin key."],
          ],
          example: `curl -X POST {{origin}}/admin/keys -H "Authorization: Bearer $ADMIN_API_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{"team_id": 1, "name": "ci-bot", "rpm_limit": 60, "monthly_budget_usd": 5, "cache_enabled": true}'`,
        },
        {
          id: "list-keys", method: "GET", path: "/admin/keys", auth: "admin",
          title: "List keys",
          summary: "All keys ordered by id, revoked and expired ones included. `status` is `active`, `expired` or `revoked`. The secret is never returned.",
          query: [["team_id", "integer", "no", "Only this team's keys."]],
          responses: [{ status: "200", text: "An array of key objects (as in the create response, without `key`)." }],
          errors: [["401", "invalid_api_key", "Missing or wrong admin key."]],
          example: `curl "{{origin}}/admin/keys?team_id=1" -H "Authorization: Bearer $ADMIN_API_KEY"`,
        },
        {
          id: "update-key", method: "PATCH", path: "/admin/keys/{key_id}", auth: "admin",
          title: "Change a key",
          summary: "Only the fields you send change. `null` removes a limit. Takes effect immediately. The name, team and expiry cannot be changed, and unknown fields are ignored.",
          params: [["key_id", "integer", "yes", "The key to change."]],
          body: [
            ["allowed_models", "array or null", "no", "At least one model id; `null` allows every model."],
            ["rpm_limit", "integer or null", "no", "Greater than 0, or `null` to remove."],
            ["token_limit", "integer or null", "no", "Greater than 0, or `null` to remove."],
            ["token_window_minutes", "integer or null", "no", "1 to 43200, or `null` for the server default."],
            ["monthly_budget_usd", "number or null", "no", "Greater than 0, or `null` to remove."],
            ["fail_open", "boolean", "no", "Cannot be `null`."],
            ["cache_enabled", "boolean", "no", "Cannot be `null`."],
          ],
          responses: [{ status: "200", text: "The updated key object." }],
          errors: [
            ["404", "not_found", "No such key (`param: key_id`)."],
            ["400", "—", "The key is expired or revoked; a flag is `null`; an unknown model id; or a value outside the rules."],
            ["401", "invalid_api_key", "Missing or wrong admin key."],
          ],
          example: `curl -X PATCH {{origin}}/admin/keys/2 -H "Authorization: Bearer $ADMIN_API_KEY" \\
  -H "Content-Type: application/json" -d '{"rpm_limit": 120, "cache_enabled": true}'`,
        },
        {
          id: "revoke-key", method: "POST", path: "/admin/keys/{key_id}/revoke", auth: "admin",
          title: "Revoke a key",
          summary: "The key stops working at once. Revoking twice is harmless and keeps the first `revoked_at`. Usage history stays.",
          params: [["key_id", "integer", "yes", "The key to revoke."]],
          responses: [{ status: "200", text: "The key object with `status: revoked`." }],
          errors: [
            ["404", "not_found", "No such key."],
            ["401", "invalid_api_key", "Missing or wrong admin key."],
          ],
          example: `curl -X POST {{origin}}/admin/keys/3/revoke -H "Authorization: Bearer $ADMIN_API_KEY"`,
        },
        {
          id: "usage", method: "GET", path: "/admin/usage", auth: "admin",
          title: "Usage, cost and cache report",
          summary: "Built from the usage log. Includes provider errors, rate-limited requests, cache hits and replays. Requests rejected for a bad key or a malformed body are not logged. Dates without a time zone are read as UTC.",
          query: [
            ["group_by", "model | key | team | day", "no", "Default `model`. Models, keys and teams are listed most expensive first; days oldest first (days without traffic are absent)."],
            ["team_id", "integer", "no", "Only this team."],
            ["key_id", "integer", "no", "Only this key."],
            ["since", "ISO 8601 datetime", "no", "Inclusive start. Default: the start of the current UTC month."],
            ["until", "ISO 8601 datetime", "no", "Exclusive end. Default: now."],
          ],
          responses: [
            {
              status: "200", text: "`totals` and `groups` carry the same fields; the groups add up to the totals. `cost_micro_usd` is in millionths of a dollar. `saved_*` is what the cache and replays avoided. `cached_prompt_tokens` are tokens the provider served from its own cache.",
              example: `{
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
  "groups": [ { "group": "groq/gpt-oss-120b", "requests": 9, "...": "same fields as totals" } ]
}`,
            },
          ],
          errors: [
            ["400", "—", "`since` is not earlier than `until` (`param: since`), or `group_by` is not one of the four values (`param: query.group_by`)."],
            ["401", "invalid_api_key", "Missing or wrong admin key."],
          ],
          example: `curl "{{origin}}/admin/usage?group_by=day&since=2026-12-01" -H "Authorization: Bearer $ADMIN_API_KEY"`,
        },
        {
          id: "purge-cache", method: "DELETE", path: "/admin/cache", auth: "admin",
          title: "Purge cached answers",
          summary: "Deletes cached answers from Redis. Idempotency records and login entries are untouched. Entries also expire by themselves.",
          query: [["team_id", "integer", "no", "Only this team's entries. Without it, every entry is deleted."]],
          responses: [{ status: "200", text: "How many entries were removed.", example: `{ "deleted": 1 }` }],
          errors: [["401", "invalid_api_key", "Missing or wrong admin key."]],
          example: `curl -X DELETE "{{origin}}/admin/cache?team_id=1" -H "Authorization: Bearer $ADMIN_API_KEY"`,
        },
        {
          id: "admin-models", method: "GET", path: "/admin/models", auth: "admin",
          title: "Loaded models and aliases",
          summary: "What the gateway loaded from models.toml at startup, and which providers are active (those with an API key). Prices are USD per million tokens. This page's Models tab is built from it.",
          responses: [
            {
              status: "200", text: "Providers, the catalog and the aliases with their routing rules.",
              example: `{
  "providers": ["gemini", "groq"],
  "models": [
    { "id": "groq/gpt-oss-20b", "provider": "groq", "upstream_model": "openai/gpt-oss-20b",
      "input_usd_per_million": 0.17, "output_usd_per_million": 0.36,
      "cached_input_usd_per_million": 0.085, "timeout_seconds": null,
      "fallbacks": ["groq/gpt-oss-120b", "gemini/3.5-flash-lite"] }
  ],
  "aliases": [
    { "name": "auto", "default": "groq/gpt-oss-20b",
      "rules": [ { "use": "gemini/3.8-flash", "prompt_tokens_over": null, "has_images": true,
                   "has_tools": null, "wants_json": null } ] }
  ]
}`,
            },
          ],
          errors: [["401", "invalid_api_key", "Missing or wrong admin key."]],
          example: `curl {{origin}}/admin/models -H "Authorization: Bearer $ADMIN_API_KEY"`,
        },
        {
          id: "metrics", method: "GET", path: "/metrics", auth: "admin",
          title: "Prometheus metrics",
          summary: "Prometheus text format. Needs the admin key (use an authorization block in the scrape config). Hidden from the generated OpenAPI schema. The metrics are listed in docs/operations.md.",
          responses: [{ status: "200", text: "Counters, histograms and gauges: requests, latency, tokens, cost, savings, fallbacks, circuit state, queues." }],
          errors: [["401", "invalid_api_key", "Missing or wrong admin key."]],
          example: `curl {{origin}}/metrics -H "Authorization: Bearer $ADMIN_API_KEY"`,
        },
      ],
    },

    {
      id: "probes",
      title: "Health probes",
      blurb: "Public: no key needed. Use them for container health checks and load balancers.",
      endpoints: [
        {
          id: "health", method: "GET", path: "/health", auth: "none",
          title: "Liveness",
          summary: "Always 200 while the process runs. Does not touch Postgres or Redis.",
          responses: [{ status: "200", text: "The process is up.", example: `{ "status": "ok" }` }],
          example: `curl {{origin}}/health`,
        },
        {
          id: "ready", method: "GET", path: "/ready", auth: "none",
          title: "Readiness",
          summary: "Runs `select 1` on Postgres and PING on Redis. Returns 503 and names the failing service when one is down.",
          responses: [
            { status: "200", text: "Both answer.", example: `{ "status": "ready", "postgres": "ok", "redis": "ok" }` },
            { status: "503", text: "At least one does not.", example: `{ "status": "not_ready", "postgres": "ok", "redis": "unavailable" }` },
          ],
          example: `curl {{origin}}/ready`,
        },
      ],
    },
  ],

  headers: [
    ["X-Request-ID", "Every response", "Unique id for the request (`req_` and 16 hex characters). Also stored in the usage log."],
    ["X-RateLimit-Limit-Requests", "Key has rpm_limit", "The key's requests-per-minute limit."],
    ["X-RateLimit-Remaining-Requests", "Key has rpm_limit", "Requests left in the current 60-second window."],
    ["X-RateLimit-Reset-Requests", "Key has rpm_limit", "Seconds until the oldest counted request leaves the window, for example `60s`."],
    ["X-RateLimit-Limit-Tokens", "Key has token_limit", "The key's token allowance for its window."],
    ["X-RateLimit-Remaining-Tokens", "Key has token_limit", "Tokens left. After a non-streamed answer it already includes that answer's tokens."],
    ["Retry-After", "429 and models_unavailable", "Seconds to wait before retrying."],
    ["X-Gateway-Cache", "Cache on and request cacheable (or bypass sent)", "`miss`, `hit`, `coalesced` (shared with an identical request in flight) or `bypass`."],
    ["Age", "Cache hit or coalesced", "Seconds since the cached answer was stored."],
    ["X-Gateway-Served-Model", "A fallback answered", "The model that really answered."],
    ["X-Gateway-Fallback-From", "A fallback answered", "The model that was tried first."],
    ["Idempotent-Replayed", "Answered from a stored idempotent result", "Always `true` when present."],
  ],

  errorShape: `{
  "error": {
    "message": "Model 'nope' not found",
    "type": "invalid_request_error",
    "param": "model",
    "code": "model_not_found"
  }
}`,

  errorNotes: [
    "Every error has this shape, on every route. Branch on `code`, not on `message`. `code` is null for plain validation errors, where `param` names the field (`temperature`, `messages.0.role`, `query.group_by`, `path.key_id`).",
    "Errors in the middle of a stream arrive as a final `data: {\"error\": {...}}` event followed by `[DONE]`, because the HTTP status is already 200 by then.",
    "Retry 429 (after Retry-After), 500, 502, 503 and 504 with backoff, and send an Idempotency-Key so a retry cannot be billed twice. Do not retry 400, 401, 403, 404 or budget_exceeded.",
  ],

  errors: [
    ["400", "invalid_request_error", "—", "Validation failed, the provider rejected the request, or an Idempotency-Key problem."],
    ["401", "authentication_error", "invalid_api_key", "Missing, malformed, unknown, revoked or expired key (admin routes: wrong admin key)."],
    ["403", "permission_error", "permission_denied", "The key may not use this model."],
    ["404", "invalid_request_error", "model_not_found", "Unknown model, or its provider has no API key."],
    ["404", "invalid_request_error", "not_found", "Admin: team or key does not exist."],
    ["409", "invalid_request_error", "conflict", "Admin: team name exists. Chat: Idempotency-Key still running."],
    ["429", "rate_limit_error", "rate_limit_exceeded", "Requests per minute used up."],
    ["429", "rate_limit_error", "token_quota_exceeded", "Token quota used up."],
    ["429", "insufficient_quota", "budget_exceeded", "Monthly budget used up."],
    ["429", "rate_limit_error", "provider_rate_limited", "The provider returned 429 on every model tried."],
    ["500", "api_error", "internal_error", "Unexpected gateway error."],
    ["502", "api_error", "provider_error", "The provider failed on every model tried."],
    ["503", "api_error", "limits_unavailable", "Redis is down and the key is fail-closed."],
    ["503", "api_error", "models_unavailable", "Every candidate has an open circuit."],
    ["504", "api_error", "provider_timeout", "The provider timed out on every model tried."],
  ],

  env: {
    required: [
      ["GROQ_API_KEY", "", "API key for Groq."],
      ["ADMIN_API_KEY", "", "The admin secret. At least 24 characters."],
      ["POSTGRES_USER", "", "Postgres user."],
      ["POSTGRES_PASSWORD", "", "Postgres password."],
      ["POSTGRES_DB", "", "Postgres database name. Tables are created on startup."],
    ],
    optional: [
      ["GEMINI_API_KEY", "unset", "Without it, Gemini models are unavailable and fallbacks skip them."],
      ["GROQ_BASE_URL", "https://api.groq.com/openai/v1", "Groq's OpenAI-compatible endpoint."],
      ["GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai", "Gemini's OpenAI-compatible endpoint."],
      ["REQUEST_TIMEOUT_SECONDS", "60", "Default provider timeout. A model's own timeout_seconds overrides it."],
      ["MODELS_FILE", "models.toml", "Path to the model catalog."],
      ["POSTGRES_HOST", "localhost", "Postgres host."],
      ["POSTGRES_PORT", "5432", "Postgres port."],
      ["REDIS_URL", "redis://localhost:6379/0", "Redis connection URL."],
      ["DEFAULT_TOKEN_WINDOW_MINUTES", "360", "Token window for keys that do not set one (1 to 43200)."],
      ["AUTH_CACHE_TTL_SECONDS", "60", "How long a validated key is remembered (0 to 3600; 0 disables). Admin edits clear it at once."],
      ["RETRY_MAX_ATTEMPTS", "3", "Total attempts per model, including the first (1 to 10)."],
      ["RETRY_BASE_DELAY_SECONDS", "0.5", "Backoff base. Each wait is random between 0 and min(max delay, base times 2 to the k)."],
      ["RETRY_MAX_DELAY_SECONDS", "4.0", "Upper bound for one wait."],
      ["BREAKER_FAILURE_THRESHOLD", "5", "Failures in the window that open a model's circuit. 0 turns the breaker off."],
      ["BREAKER_WINDOW_SECONDS", "60", "Failures are counted until this long passes without a new one."],
      ["BREAKER_COOLDOWN_SECONDS", "30", "How long an open circuit skips the model."],
      ["CACHE_TTL_SECONDS", "3600", "How long a cached answer lives (1 to 604800)."],
      ["CACHE_MAX_ENTRY_BYTES", "262144", "Largest answer stored by the cache or an idempotency record."],
      ["COALESCE_WAIT_SECONDS", "60", "How long an identical in-flight request waits for the first one (1 to 600)."],
      ["IDEMPOTENCY_TTL_SECONDS", "86400", "How long a finished idempotent result is kept (60 to 604800)."],
    ],
  },

  models: {
    intro: "models.toml is read at startup, so restart the gateway after editing it. Prices are USD per million tokens, which is numerically micro-dollars per token.",
    model: [
      ["id", "string", "yes", "The name clients send as `model`. Unique, and not the name of an alias."],
      ["provider", "groq | gemini", "yes", "Which adapter handles it."],
      ["upstream_model", "string", "yes", "The exact model name sent to the provider."],
      ["input_usd_per_million", "number", "no", "Price of 1M prompt tokens. Default 0."],
      ["output_usd_per_million", "number", "no", "Price of 1M completion tokens. Default 0."],
      ["cached_input_usd_per_million", "number", "no", "Price of prompt tokens the provider served from its cache. Default: the input price."],
      ["timeout_seconds", "number", "no", "Per-model timeout, above 0 and up to 600. Default: REQUEST_TIMEOUT_SECONDS."],
      ["fallbacks", "array of ids", "no", "Models to try, in order, if this one fails. Each must exist and not be the model itself."],
    ],
    alias: [
      ["name", "string", "yes", "The alias clients send as `model`. Unique, and not the id of a model."],
      ["default", "string", "yes", "The model used when no rule matches."],
      ["rules", "array", "no", "Checked in order. See the rule fields below."],
    ],
    rule: [
      ["use", "string", "yes", "The model to use when the rule matches."],
      ["prompt_tokens_over", "integer", "no", "True when the estimated prompt size (characters of text divided by 4) is greater than this."],
      ["has_images", "boolean", "no", "True when the request has an image_url part (or has none, if false)."],
      ["has_tools", "boolean", "no", "True when the request has a non-empty tools list."],
      ["wants_json", "boolean", "no", "True when response_format.type is json_object or json_schema."],
    ],
    ruleNote: "A rule needs `use` and at least one condition; when several are given, all must be true. The gateway tries every matching rule's model in order, then the default, and takes the first one whose provider is configured and that the key may use.",
    cost: "cost (micro-USD) = ceil( (prompt - cached) x input_price + cached x cached_input_price + completion x output_price )\n\nExample, groq/gpt-oss-20b (0.17 / 0.085 / 0.36): 1,000 prompt tokens of which 400 cached, 200 completion tokens:\n600 x 0.17 + 400 x 0.085 + 200 x 0.36 = 102 + 34 + 72 = 208 micro-USD ($0.000208).",
  },

  github: "https://github.com/MONISH-S-0042/LLMGateway/tree/master/docs",
};
