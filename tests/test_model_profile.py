"""Model resolution preserves explicitly selected routes and flat config."""

import pytest
import yaml

from aacode.config import Settings


@pytest.fixture(autouse=True)
def synthetic_environment(monkeypatch):
    for name in [
        "LLM_API_KEY",
        "LLM_API_URL",
        "LLM_MODEL_NAME",
        "LLM_GATEWAY",
        "LLM_MULTIMODAL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    ]:
        monkeypatch.delenv(name, raising=False)


def settings_from(tmp_path, config):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    return Settings(config_file=str(path))


def test_explicit_openai_environment_beats_flat_yaml(tmp_path, monkeypatch):
    for key, value in {
        "LLM_API_KEY": "synthetic-env-key",
        "LLM_API_URL": "https://gateway.example.test/v1",
        "LLM_MODEL_NAME": "test-model",
        "LLM_GATEWAY": "openai",
        "OPENAI_API_KEY": "synthetic-fallback-key",
        "OPENAI_BASE_URL": "https://fallback.example.test/v1",
    }.items():
        monkeypatch.setenv(key, value)
    settings = settings_from(
        tmp_path,
        {
            "model": {
                "name": "yaml-model",
                "api_key": "synthetic-yaml-key",
                "base_url": "https://yaml.example.test/v1",
                "gateway": "anthropic",
            }
        },
    )
    profile = settings.get_model_profile("test-model")
    assert profile["api_key"] == "synthetic-env-key"
    assert profile["base_url"] == "https://gateway.example.test/v1"
    assert profile["gateway"] == "openai"
    assert profile["name"] == "test-model"


def test_explicit_environment_beats_catalog_route(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "synthetic-env-key")
    monkeypatch.setenv("LLM_API_URL", "https://gateway.example.test/v1")
    monkeypatch.setenv("LLM_GATEWAY", "openai")
    settings = settings_from(
        tmp_path,
        {
            "model": {
                "default_model": "catalog",
                "models": {
                    "catalog": {
                        "name": "catalog-model",
                        "base_url": "https://catalog.example.test/v1",
                        "api_key": "synthetic-catalog-key",
                        "gateway": "anthropic",
                    }
                },
            }
        },
    )
    profile = settings.get_model_profile("catalog-model")
    assert (profile["api_key"], profile["base_url"], profile["gateway"]) == (
        "synthetic-env-key",
        "https://gateway.example.test/v1",
        "openai",
    )


def test_yaml_route_is_used_without_environment(tmp_path):
    settings = settings_from(
        tmp_path,
        {
            "model": {
                "name": "yaml-model",
                "base_url": "https://yaml.example.test/v1",
                "api_key": "synthetic-yaml-key",
                "gateway": "openai",
            }
        },
    )
    profile = settings.get_model_profile()
    assert (profile["base_url"], profile["api_key"], profile["gateway"]) == (
        "https://yaml.example.test/v1",
        "synthetic-yaml-key",
        "openai",
    )


@pytest.mark.parametrize("selector", ["catalog", "catalog-model"])
def test_catalog_key_and_model_id_resolve_the_matching_entry(tmp_path, selector):
    settings = settings_from(
        tmp_path,
        {
            "model": {
                "default_model": "catalog",
                "models": {
                    "catalog": {
                        "name": "catalog-model",
                        "base_url": "https://catalog.example.test/v1",
                        "api_key": "synthetic-catalog-key",
                        "gateway": "anthropic",
                    }
                },
            }
        },
    )
    profile = settings.get_model_profile(selector)
    assert (
        profile["name"],
        profile["base_url"],
        profile["api_key"],
        profile["gateway"],
    ) == (
        "catalog-model",
        "https://catalog.example.test/v1",
        "synthetic-catalog-key",
        "anthropic",
    )


def test_unlisted_requested_model_keeps_its_name_and_flat_route(tmp_path):
    settings = settings_from(
        tmp_path,
        {
            "model": {
                "name": "flat-model",
                "base_url": "https://flat.example.test/v1",
                "api_key": "synthetic-flat-key",
                "gateway": "openai",
            }
        },
    )
    profile = settings.get_model_profile("unlisted-model")
    assert (
        profile["name"],
        profile["base_url"],
        profile["api_key"],
        profile["gateway"],
    ) == (
        "unlisted-model",
        "https://flat.example.test/v1",
        "synthetic-flat-key",
        "openai",
    )
