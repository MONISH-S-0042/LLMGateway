# tests/route_list.py
#
# One way to ask "which routes does this app really answer?", shared by the tests that compare the
# app with something else (the docs, the list of protected routes).
#
# It reads the OpenAPI schema, which FastAPI builds from the real routes and which keeps the same
# shape across versions. (Walking app.routes does not: newer FastAPI versions keep included
# routers as opaque objects instead of listing their routes.)

from app.main import app

# FastAPI's own pages are not part of this project's API.
BUILT_IN_PATHS = {"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}

# Routes that are deliberately left out of the OpenAPI schema (include_in_schema=False).
# There is exactly one; if another is ever added, add it here too.
HIDDEN_ROUTES = {("GET", "/metrics")}


def app_routes() -> set[tuple[str, str]]:
    # every (METHOD, path) the app exposes, for example ("PATCH", "/admin/keys/{key_id}")
    found = set(HIDDEN_ROUTES)
    for path, operations in app.openapi()["paths"].items():
        if path in BUILT_IN_PATHS:
            continue
        for method in operations:
            found.add((method.upper(), path))
    return found
