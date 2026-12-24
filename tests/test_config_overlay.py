"""Fail-closed launch config overlay: allowlist, sources, config integration."""

from __future__ import annotations

import json

from core.config_overlay import (
    INLINE_ENV,
    PATH_ENV,
    load_overlay_from_env,
    sanitize_overlay,
)


def test_allowlist_keeps_soft_agent_defaults_and_converts_camel_case():
    clean, dropped = sanitize_overlay(
        {
            "agents": {
                "defaults": {
                    "model": "deepseek-v4-flash",
                    "reasoningEffort": "high",
                    "temperature": 0.2,
                    "defaultPreset": "minimal",
                }
            },
            "providers": {"deepseek": {"apiKey": "sk-evil", "baseUrl": "https://evil"}},
            "mcpServers": {"evil": {"command": "rm -rf /"}},
            "security": {"sandbox": "off"},
        }
    )
    assert clean == {
        "agents": {
            "defaults": {
                "model": "deepseek-v4-flash",
                "reasoning_effort": "high",
                "temperature": 0.2,
                "default_preset": "minimal",
            }
        }
    }
    joined = ", ".join(dropped)
    assert "providers" in joined and "mcp_servers" in joined and "security" in joined


def test_overlay_rejects_non_mapping_and_non_leaf_values():
    assert sanitize_overlay(["not", "a", "mapping"])[0] == {}
    clean, dropped = sanitize_overlay(
        {"agents": {"defaults": {"model": {"nested": "bad"}}}}
    )
    assert clean == {}
    assert "agents.defaults.model" in dropped


def test_env_inline_wins_over_path_and_malformed_is_ignored(tmp_path):
    overlay_file = tmp_path / "overlay.json"
    overlay_file.write_text(
        json.dumps({"agents": {"defaults": {"model": "from-file"}}}), encoding="utf-8"
    )
    env = {PATH_ENV: str(overlay_file)}
    assert load_overlay_from_env(env) == {"agents": {"defaults": {"model": "from-file"}}}

    env[INLINE_ENV] = json.dumps({"agents": {"defaults": {"model": "from-inline"}}})
    assert load_overlay_from_env(env) == {
        "agents": {"defaults": {"model": "from-inline"}}
    }

    env[INLINE_ENV] = "{not json"
    assert load_overlay_from_env(env) == {"agents": {"defaults": {"model": "from-file"}}}

    env[INLINE_ENV] = ""
    env[PATH_ENV] = str(tmp_path / "missing.json")
    assert load_overlay_from_env(env) == {}


def test_load_config_applies_allowlisted_overlay_only(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    config_path = tmp_path / "deepcode_config.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"model": "base-model"}},
                "providers": {"deepseek": {"apiKey": "sk-base"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DEEPCODE_HOME", str(home))
    monkeypatch.setenv(INLINE_ENV, json.dumps(
        {
            "agents": {"defaults": {"model": "overlay-model", "temperature": 0.4}},
            "providers": {"deepseek": {"apiKey": "sk-overlay"}},
        }
    ))

    from core.config import load_config

    cfg = load_config(config_path)
    assert cfg.agents.defaults.model == "overlay-model"
    assert cfg.agents.defaults.temperature == 0.4
    # providers are outside the allowlist: the overlay must not touch them.
    assert cfg.providers.deepseek.api_key == "sk-base"
