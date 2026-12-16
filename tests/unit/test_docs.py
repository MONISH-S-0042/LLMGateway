# tests/unit/test_docs.py
#
# The documentation is written by hand, so it can quietly fall out of date. These tests compare
# it with the code itself: add a route, a setting, an error code or a metric without documenting
# it (or break a link while editing) and the build fails instead of the docs silently lying.
#
# Where the docs live:
#   README.md and docs/*.md   read on GitHub
#   app/ui/docs.js            the same reference, shown in the admin UI's "Docs" tab

import inspect
import re
from pathlib import Path

import pytest

from app import errors, metrics
from app.config import AliasEntry, AliasRule, ModelEntry, Settings
from tests.route_list import app_routes

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
UI_DOCS = (ROOT / "app" / "ui" / "docs.js").read_text()
MARKDOWN_FILES = [ROOT / "README.md", *sorted(DOCS.glob("*.md"))]


def read(name: str) -> str:
    return (DOCS / name).read_text()


def without_code_blocks(markdown: str) -> str:
    # a "# comment" inside a bash block must not be mistaken for a heading
    return re.sub(r"^```.*?^```", "", markdown, flags=re.DOTALL | re.MULTILINE)


# ---------- routes ----------


def test_route_discovery_finds_the_routes_this_file_relies_on():
    # guards the guards: an empty result would make every comparison below pass for free
    routes = app_routes()
    assert ("POST", "/v1/chat/completions") in routes
    assert ("PATCH", "/admin/keys/{key_id}") in routes
    assert len(routes) >= 14


def test_every_route_has_a_heading_in_the_markdown_reference_and_nothing_else_does():
    # headings look like:  ## `POST /v1/chat/completions`
    heading = re.compile(r"^#{2,3} `([A-Z]+) (/\S*)`$", re.MULTILINE)
    documented = set()
    for name in ("api-reference.md", "admin-api.md"):
        documented |= set(heading.findall(without_code_blocks(read(name))))
    assert documented == app_routes()


def test_every_route_is_in_the_ui_docs_and_nothing_else_is():
    # entries in docs.js are written as:  method: "POST", path: "/v1/chat/completions"
    entry = re.compile(r'method:\s*"([A-Z]+)",\s*path:\s*"([^"]+)"')
    assert set(entry.findall(UI_DOCS)) == app_routes()


# ---------- settings ----------


def setting_names() -> list[str]:
    return [name.upper() for name in Settings.model_fields]


def test_every_environment_variable_is_documented_in_the_markdown_and_the_ui():
    configuration = read("configuration.md")
    for name in setting_names():
        assert f"`{name}`" in configuration, f"{name} is missing from docs/configuration.md"
        assert f'"{name}"' in UI_DOCS, f"{name} is missing from app/ui/docs.js"


def test_the_example_env_file_has_every_required_variable():
    # a required setting is one with no default
    required = [
        name.upper() for name, field in Settings.model_fields.items() if field.is_required()
    ]
    example = (ROOT / ".env.example").read_text()
    assert required, "expected some required settings"
    for name in required:
        assert re.search(rf"^{name}=", example, re.MULTILINE), (
            f"{name} is missing from .env.example"
        )


def test_every_models_toml_field_is_documented():
    configuration = read("configuration.md")
    for model in (ModelEntry, AliasEntry, AliasRule):
        for field in model.model_fields:
            assert f"`{field}`" in configuration, f"{model.__name__}.{field} is undocumented"
            assert f'"{field}"' in UI_DOCS, f"{model.__name__}.{field} is missing from docs.js"


# ---------- errors ----------


def error_codes() -> set[str]:
    codes = {
        cls.code
        for _, cls in inspect.getmembers(errors, inspect.isclass)
        if issubclass(cls, errors.GatewayError) and cls.code
    }
    # these two are not the default code of any class: one is passed in by the token quota
    # check (app/limits.py) and one is set by the catch-all handler (app/errors.py)
    return codes | {"token_quota_exceeded", "internal_error"}


def test_every_error_code_is_documented_in_the_markdown_and_the_ui():
    documented = read("errors.md")
    for code in error_codes():
        assert f"`{code}`" in documented, f"{code} is missing from docs/errors.md"
        assert f'"{code}"' in UI_DOCS, f"{code} is missing from app/ui/docs.js"


# ---------- metrics ----------


def test_every_metric_is_documented():
    exposition = metrics.render()[0].decode()
    names = set(re.findall(r"^# TYPE (gateway_\w+) ", exposition, re.MULTILINE))
    names = {name for name in names if not name.endswith("_created")}  # a library extra
    assert len(names) >= 15, "expected the gateway's own metrics"
    documented = read("operations.md")
    for name in names:
        assert f"`{name}" in documented, f"{name} is missing from docs/operations.md"


# ---------- links ----------


def anchor_of(heading: str) -> str:
    # GitHub's rule: lower-case, drop punctuation (keep letters, digits, - and _), spaces become -
    text = heading.strip().lower().replace("`", "")
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors_in(path: Path) -> set[str]:
    text = without_code_blocks(path.read_text())
    return {anchor_of(match) for match in re.findall(r"^#{1,6} (.+)$", text, re.MULTILINE)}


def links_in(path: Path) -> list[tuple[str, str]]:
    # (target, anchor) for every relative Markdown link, such as [text](admin-api.md#teams)
    text = without_code_blocks(path.read_text())
    found = []
    for target in re.findall(r"\[[^\]]*\]\(([^)\s]+)\)", text):
        if re.match(r"^[a-z]+:", target):  # https:, mailto: and so on
            continue
        file_part, _, anchor = target.partition("#")
        found.append((file_part, anchor))
    return found


@pytest.mark.parametrize("path", MARKDOWN_FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_relative_link_and_anchor_resolves(path):
    for file_part, anchor in links_in(path):
        target = path if not file_part else (path.parent / file_part).resolve()
        assert target.exists(), f"{path.name}: link to missing file {file_part}"
        if anchor and target.suffix == ".md":
            assert anchor in anchors_in(target), (
                f"{path.name}: no heading for #{anchor} in {target.name}"
            )
