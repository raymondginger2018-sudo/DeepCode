from __future__ import annotations

import json
from pathlib import Path

from cli.plugin_cli import run
from core.plugins.formats.agent_plugins_v1 import AGENT_PLUGIN_SCHEMA


def _write_plugin(root: Path) -> Path:
    skill = root / "skills" / "plugin-review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: plugin-review\ndescription: Review code\n---\nReview it.\n",
        encoding="utf-8",
    )
    (root / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": AGENT_PLUGIN_SCHEMA,
                "name": "review-tools",
                "version": "1.0.0",
                "description": "Review tools",
            }
        ),
        encoding="utf-8",
    )
    return root


def _output(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


def test_plugin_cli_manages_the_shared_local_registry(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    plugin = _write_plugin(tmp_path / "plugin")

    assert run(["--json", "add", str(plugin)]) == 0
    assert _output(capsys)["plugins"][0]["status"] == "active"
    assert run(["--json", "disable", "review-tools"]) == 0
    assert _output(capsys)["plugins"][0]["status"] == "disabled"
    assert run(["--json", "enable", "review-tools"]) == 0
    assert _output(capsys)["plugins"][0]["status"] == "active"
    assert run(["--json", "remove", "review-tools", "--yes"]) == 0
    assert _output(capsys)["removed"] is True
    assert plugin.is_dir()


def test_plugin_cli_lock_writes_version_and_manifest_pins(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    plugin = _write_plugin(tmp_path / "plugin")

    assert run(["--json", "add", str(plugin)]) == 0
    capsys.readouterr()

    lock_path = tmp_path / "home" / "plugins" / "lock.json"
    pinned = json.loads(lock_path.read_text(encoding="utf-8"))
    assert pinned["schemaVersion"] == 1
    entry = pinned["plugins"][0]
    assert entry["name"] == "review-tools"
    assert entry["version"] == "1.0.0"
    assert entry["manifestRevision"].startswith("sha256:")

    assert run(["--json", "lock", "--check"]) == 0
    assert _output(capsys)["inSync"] is True


def test_plugin_cli_lock_check_detects_manifest_drift(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    plugin = _write_plugin(tmp_path / "plugin")
    assert run(["--json", "add", str(plugin)]) == 0
    capsys.readouterr()

    (plugin / "plugin.json").write_text(
        json.dumps(
            {
                "$schema": AGENT_PLUGIN_SCHEMA,
                "name": "review-tools",
                "version": "2.0.0",
                "description": "Review tools",
            }
        ),
        encoding="utf-8",
    )

    assert run(["--json", "lock", "--check"]) == 1
    report = _output(capsys)
    assert report["inSync"] is False
    assert set(report["drift"][0]["fields"]) >= {"version", "manifestRevision"}

    # Writing the lock accepts the reviewed change, after which check is clean.
    assert run(["--json", "lock"]) == 0
    capsys.readouterr()
    assert run(["--json", "lock", "--check"]) == 0
    assert _output(capsys)["inSync"] is True


def test_plugin_cli_remove_drops_the_pin(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    plugin = _write_plugin(tmp_path / "plugin")
    assert run(["--json", "add", str(plugin)]) == 0
    assert run(["--json", "remove", "review-tools", "--yes"]) == 0
    capsys.readouterr()

    lock_path = tmp_path / "home" / "plugins" / "lock.json"
    assert json.loads(lock_path.read_text(encoding="utf-8"))["plugins"] == []
    assert run(["--json", "lock", "--check"]) == 0
    assert _output(capsys)["inSync"] is True


def _write_marketplace(root: Path, plugin_source: str) -> Path:
    manifest = root / ".claude-plugin" / "marketplace.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                "name": "test-market",
                "plugins": [
                    {
                        "name": "review-tools",
                        "source": plugin_source,
                        "description": "Review tools",
                        "version": "1.0.0",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return root


def test_plugin_cli_marketplace_add_list_and_install(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    market = _write_marketplace(tmp_path / "market", "./plugin")
    _write_plugin(market / "plugin")

    assert run(["--json", "marketplace", "list"]) == 0
    assert _output(capsys)["marketplaces"] == []

    assert run(["--json", "marketplace", "add", str(market)]) == 0
    listed = _output(capsys)["marketplaces"]
    assert listed[0]["name"] == "test-market"
    assert listed[0]["plugins"][0]["name"] == "review-tools"

    assert run(
        ["--json", "marketplace", "install", "review-tools@test-market"]
    ) == 0
    assert _output(capsys)["plugins"][0]["status"] == "active"

    assert run(["--json", "marketplace", "remove", "test-market"]) == 0
    assert _output(capsys)["marketplaces"] == []


def test_plugin_skill_disable_is_enforced(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from cli.skill_cli import run as skill_run

    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    plugin = _write_plugin(tmp_path / "plugin")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert run(["--json", "add", str(plugin)]) == 0
    capsys.readouterr()

    assert skill_run(["--workspace", str(workspace), "--json", "list"]) == 0
    inventory = _output(capsys)
    record = next(
        skill for skill in inventory["skills"] if skill["name"] == "plugin-review"
    )
    assert record["status"] == "active"

    assert (
        skill_run(
            ["--workspace", str(workspace), "--json", "disable", record["id"]]
        )
        == 0
    )
    assert _output(capsys)["status"] == "disabled"

    # A fresh catalog read must also honor the persisted policy.
    assert skill_run(["--workspace", str(workspace), "--json", "list"]) == 0
    inventory = _output(capsys)
    record = next(
        skill for skill in inventory["skills"] if skill["name"] == "plugin-review"
    )
    assert record["status"] == "disabled"


def test_skill_cli_lists_registered_plugin_skills(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from cli.skill_cli import run as skill_run

    monkeypatch.setenv("DEEPCODE_HOME", str(tmp_path / "home"))
    plugin = _write_plugin(tmp_path / "plugin")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assert run(["--json", "add", str(plugin)]) == 0
    capsys.readouterr()

    assert skill_run(["--workspace", str(workspace), "--json", "list"]) == 0
    inventory = _output(capsys)
    plugin_skill = next(
        skill for skill in inventory["skills"] if skill["name"] == "plugin-review"
    )
    assert plugin_skill["source"].startswith("custom:plg_")
