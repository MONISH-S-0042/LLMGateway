# tests/unit/test_config.py

import pytest
from pydantic import ValidationError
from sqlalchemy.engine import make_url

from app.config import ROOT_DIR, Settings, load_aliases, load_models

MODEL_X = '[[models]]\nid = "x"\nprovider = "groq"\nupstream_model = "x"\n'
MODEL_Y = '[[models]]\nid = "y"\nprovider = "gemini"\nupstream_model = "y"\n'
ALIAS = '[[aliases]]\nname = "fast"\ndefault = "x"\n'
IDS = {"x", "y"}


def write(tmp_path, text):
    # tmp_path is pytest's private temporary folder, new for every test
    path = tmp_path / "models.toml"
    path.write_text(text)
    return path


# ---------- models ----------


def test_the_real_models_file_is_valid():
    path = ROOT_DIR / "models.toml"
    models = load_models(path)
    ids = {model.id for model in models}
    assert len(ids) == len(models)  # no duplicates
    for alias in load_aliases(path, ids):  # also proves every alias target exists
        assert alias.default in ids


def test_models_load_with_defaults(tmp_path):
    [model] = load_models(write(tmp_path, MODEL_X))  # unpacking proves there is exactly one
    assert model.input_usd_per_million == 0
    assert model.output_usd_per_million == 0
    assert model.timeout_seconds is None
    assert model.fallbacks == []


def test_duplicate_model_ids_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="duplicate model ids"):
        load_models(write(tmp_path, MODEL_X + MODEL_X))


def test_unknown_provider_is_rejected(tmp_path):
    with pytest.raises(ValidationError):
        load_models(write(tmp_path, MODEL_X.replace('"groq"', '"grok"')))


def test_fallbacks_are_loaded(tmp_path):
    models = load_models(write(tmp_path, MODEL_X + 'fallbacks = ["y"]\n' + MODEL_Y))
    assert models[0].fallbacks == ["y"]


def test_unknown_fallback_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="unknown fallback 'nope'"):
        load_models(write(tmp_path, MODEL_X + 'fallbacks = ["nope"]\n' + MODEL_Y))


def test_a_model_cannot_fall_back_to_itself(tmp_path):
    with pytest.raises(ValueError, match="lists itself"):
        load_models(write(tmp_path, MODEL_X + 'fallbacks = ["x"]\n'))


@pytest.mark.parametrize("field", ["input_usd_per_million", "output_usd_per_million"])
def test_negative_prices_are_rejected(tmp_path, field):
    with pytest.raises(ValidationError):
        load_models(write(tmp_path, MODEL_X + f"{field} = -1\n"))


@pytest.mark.parametrize("value", [0, -5, 601])
def test_timeout_outside_its_bounds_is_rejected(tmp_path, value):
    with pytest.raises(ValidationError):
        load_models(write(tmp_path, MODEL_X + f"timeout_seconds = {value}\n"))


def test_timeout_inside_its_bounds_is_kept(tmp_path):
    [model] = load_models(write(tmp_path, MODEL_X + "timeout_seconds = 120\n"))
    assert model.timeout_seconds == 120


# ---------- aliases ----------


def test_no_alias_section_means_no_aliases(tmp_path):
    assert load_aliases(write(tmp_path, MODEL_X), IDS) == []


def test_alias_without_rules(tmp_path):
    [alias] = load_aliases(write(tmp_path, ALIAS), IDS)
    assert (alias.name, alias.default, alias.rules) == ("fast", "x", [])


def test_alias_rule_is_loaded(tmp_path):
    text = ALIAS + '[[aliases.rules]]\nuse = "y"\nhas_images = true\nprompt_tokens_over = 500\n'
    [alias] = load_aliases(write(tmp_path, text), IDS)
    [rule] = alias.rules
    assert rule.use == "y"
    assert rule.has_images is True
    assert rule.prompt_tokens_over == 500
    assert rule.has_tools is None  # conditions that were not written stay unset
    assert rule.wants_json is None


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (ALIAS + ALIAS, "duplicate alias names"),
        ('[[aliases]]\nname = "x"\ndefault = "y"\n', "same name as a model"),
        ('[[aliases]]\nname = "fast"\ndefault = "nope"\n', "unknown model 'nope'"),
        (ALIAS + '[[aliases.rules]]\nuse = "nope"\nhas_images = true\n', "unknown model 'nope'"),
    ],
    ids=["duplicate-name", "clashes-with-a-model", "unknown-default", "unknown-rule-target"],
)
def test_bad_aliases_are_rejected(tmp_path, text, message):
    with pytest.raises(ValueError, match=message):
        load_aliases(write(tmp_path, text), IDS)


def test_a_rule_needs_at_least_one_condition(tmp_path):
    text = ALIAS + '[[aliases.rules]]\nuse = "y"\n'
    with pytest.raises(ValidationError, match="at least one condition"):
        load_aliases(write(tmp_path, text), IDS)


def test_a_zero_size_condition_is_rejected(tmp_path):
    text = ALIAS + '[[aliases.rules]]\nuse = "y"\nprompt_tokens_over = 0\n'
    with pytest.raises(ValidationError):
        load_aliases(write(tmp_path, text), IDS)


# ---------- settings ----------


def make_settings(**overrides):
    values = {
        "groq_api_key": "k",
        "admin_api_key": "a" * 24,
        "postgres_user": "u",
        "postgres_password": "p",
        "postgres_db": "d",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # explicit values beat the environment


def test_a_short_admin_key_is_rejected():
    with pytest.raises(ValidationError):
        make_settings(admin_api_key="a" * 23)


def test_token_window_default_and_bounds():
    assert make_settings().default_token_window_minutes == 360
    for bad in (0, 43201):
        with pytest.raises(ValidationError):
            make_settings(default_token_window_minutes=bad)


def test_database_url_escapes_special_characters():
    settings = make_settings(
        postgres_password="p@ss/word:1", postgres_host="db", postgres_port=5433
    )
    rendered = settings.database_url.render_as_string(hide_password=False)
    assert "p@ss/word:1" not in rendered  # the raw password would break the URL
    url = make_url(rendered)  # parsing it back must give every part unchanged
    assert url.password == "p@ss/word:1"
    assert (url.drivername, url.username, url.host, url.port, url.database) == (
        "postgresql+asyncpg",
        "u",
        "db",
        5433,
        "d",
    )


def test_database_url_hides_the_password_when_printed():
    settings = make_settings(postgres_password="s3cr3t")
    assert "s3cr3t" not in str(settings.database_url)
    assert "***" in str(settings.database_url)
