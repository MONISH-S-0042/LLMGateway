# Documentation

Start with the [project README](../README.md) for what the gateway is and a five-minute quick start. These documents go deeper.

| If you want to... | Read |
|---|---|
| Call the gateway from an application: parameters, headers, streaming, the models list | [api-reference.md](api-reference.md) |
| Create teams and keys, change limits, read usage and cost, purge the cache | [admin-api.md](admin-api.md) |
| Understand an error response or decide whether to retry it | [errors.md](errors.md) |
| Set an environment variable, edit `models.toml`, add an alias, work out the cost of a request | [configuration.md](configuration.md) |
| Know what happens to a request, and why limits, caching, retries and the circuit breaker behave as they do | [how-it-works.md](how-it-works.md) |
| Deploy it, watch it with Prometheus, back it up, or fix a problem | [operations.md](operations.md) |
| Change the code, run the tests, add a provider or a route | [development.md](development.md) |

The routes, parameters, headers, errors, environment variables and `models.toml` fields are also in the admin UI, on the **API docs** tab at `/ui/#docs`. That tab works without the admin key, and its examples use the address you opened the page from.

Every route, setting, error code and metric in these documents is checked against the code by `tests/unit/test_docs.py`, so a change to the code that is not documented fails the tests. See [Keeping the docs true](development.md#keeping-the-docs-true).
