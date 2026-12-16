# Errors

Every error from the gateway, on both the client and admin routes, has the same JSON shape, the one
the OpenAI SDKs already understand:

```json
{
  "error": {
    "message": "Model 'nope' not found",
    "type": "invalid_request_error",
    "param": "model",
    "code": "model_not_found"
  }
}
```

| Field | Meaning |
|---|---|
| `message` | A human-readable explanation. Safe to show to developers; do not parse it. |
| `type` | The broad category (see the table below). |
| `param` | The request field, header or parameter at fault, or `null`. |
| `code` | A stable machine-readable code, or `null` for plain validation errors. **Branch on this, not on `message`.** |

Every response also has `X-Request-ID`. Quote it when reporting a problem.

## Error catalogue

| HTTP | `type` | `code` | When | Retry? |
|---|---|---|---|---|
| 400 | `invalid_request_error` | `null` | The body, a query parameter or a path parameter failed validation; the provider rejected the request (its own 400/422); an `Idempotency-Key` problem. `param` says what. | No: fix the request. |
| 401 | `authentication_error` | `invalid_api_key` | Missing, malformed, unknown, revoked or expired key (admin routes: wrong admin key). | No. |
| 403 | `permission_error` | `permission_denied` | The key may not use this model, or any model behind the alias. | No. |
| 404 | `invalid_request_error` | `model_not_found` | Unknown model, or its provider has no API key configured, or no model behind an alias is available. | No. |
| 404 | `invalid_request_error` | `not_found` | Admin routes: team or key does not exist. | No. |
| 409 | `invalid_request_error` | `conflict` | Admin: team name already exists. Chat: another request with the same `Idempotency-Key` is still running. | Chat: yes, shortly. |
| 429 | `rate_limit_error` | `rate_limit_exceeded` | The key's requests per minute are used up. `Retry-After` is set. | Yes, after `Retry-After`. |
| 429 | `rate_limit_error` | `token_quota_exceeded` | The key's token quota for its window is used up. `Retry-After` is set. | Yes, after `Retry-After`. |
| 429 | `insufficient_quota` | `budget_exceeded` | The key's monthly budget is used up. It resets at the start of the next UTC month. | No: raise the budget (`PATCH /admin/keys/{id}`) or wait. |
| 429 | `rate_limit_error` | `provider_rate_limited` | The provider returned 429 on every model that was tried. | Yes, with backoff. |
| 500 | `api_error` | `internal_error` | An unexpected error in the gateway (or Postgres unreachable for an uncached lookup). | Yes, with backoff. |
| 502 | `api_error` | `provider_error` | The provider failed on every model that was tried. | Yes, with backoff. |
| 503 | `api_error` | `limits_unavailable` | Redis is down and the key is `fail_open: false`. | Yes, with backoff. |
| 503 | `api_error` | `models_unavailable` | Every model for the request is skipped because its circuit is open. `Retry-After: 30` is set. | Yes, after `Retry-After`. |
| 504 | `api_error` | `provider_timeout` | The provider did not answer in time on every model that was tried. | Yes, with backoff. |

## Validation errors

A failed validation uses `type: invalid_request_error`, `code: null` and puts the location in
`param`:

| Where the problem is | `param` | Example `message` |
|---|---|---|
| A body field | the field name, with dots for nesting | `temperature: Input should be less than or equal to 2` |
| An item in an array | the path with the index | `messages.0.role: Input should be 'system', 'user', 'assistant', 'tool' or 'developer'` |
| A missing field | the field name | `model: Field required` |
| A query parameter | `query.<name>` | `query.group_by: Input should be 'model', 'key', 'team' or 'day'` |
| A path parameter | `path.<name>` | `path.key_id: Input should be a valid integer, unable to parse string as an integer` |
| A header | `Idempotency-Key` | `Idempotency-Key must be 1 to 255 printable characters` |

Only the **first** problem is reported. A body that is not valid JSON also gives a `400`; its
`param` is the character position of the syntax error (for example `"1"`) rather than a field name.

## How provider errors map to gateway errors

The gateway does not pass provider error codes through. It translates them, so your code only ever
sees the codes above:

| Provider response | You get | Notes |
|---|---|---|
| 400 or 422 | `400` with the provider's message | Not retried, no fallback. The request itself is wrong. |
| 429 | `429 provider_rate_limited` | Not retried, falls back to the next model. |
| 500, 502, 503, 504 | `502 provider_error` | Retried, then falls back. |
| Connection failed or lost | `502 provider_error` | Retried, then falls back. |
| Any other status (401, 403, 404, ...) or an unreadable body | `502 provider_error` | Not retried, falls back. A `401` here usually means the provider API key in `.env` is wrong. |
| Timeout | `504 provider_timeout` | Not retried, falls back. |

When every candidate fails, the error of the **first** model tried is the one you receive. The
provider's real message is written to the gateway log. It is also included in the error `message` for
400/422 (as is) and 429 (prefixed with the provider name); for every other failure the client gets a
generic message such as `Groq error 503`.

## Errors inside a stream

Before the first chunk is sent, errors are normal HTTP errors with the status codes above. After the
first chunk the status is already `200`, so a failure arrives as a final event with the same shape,
followed by `[DONE]`:

```text
data: {"error": {"message": "Lost connection to Groq", "type": "api_error", "param": null, "code": "provider_error"}}

data: [DONE]
```

Clients should check each event for an `error` key.

## Retry advice for clients

- Retry `429` (after `Retry-After`), `500`, `502`, `503` and `504` with exponential backoff and
  jitter, and **send an `Idempotency-Key` so a retry cannot be billed twice**.
- Do not retry `400`, `401`, `403`, `404`, or `429 budget_exceeded`.
- The gateway already retries transient provider failures and falls back between models for you, so
  a `502` or `504` that reaches your code means every candidate failed.
