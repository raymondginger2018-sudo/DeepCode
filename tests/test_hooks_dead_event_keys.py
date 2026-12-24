"""Dead hook event keys must be reported, not silently dropped (C-8).

Kept in its own file on purpose: ``tests/test_hooks.py`` sits at 1157 lines against
the 1200-line ceiling (``scripts/check_file_sizes.py``), so this concern pays for its
own file rather than pushing an existing one over and joining the allowlist -- the
repo's rule is to split, never to extend ``.size-allowlist``.

Measured 2026-09-27: the project declared its cerebellum failure-signal hook under
``OnError``, a key this engine never dispatches.  The hook therefore never ran,
``skill_signals`` stayed 0 in both cerebellum DBs, and the self-evolution chain that
starts there (failure signal -> >=3 -> proposal -> gate run -> lineage) was dead.
No symptom appeared anywhere an operator would look, which is what made it survive
for months: the engine's forward-compat choice was to ignore unknown event keys
*without warning*.  Not dispatching them stays correct -- a config written for a
newer engine must not break this one -- but silence was never the required part.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.harness.hooks.discovery import discover_hooks


def _write_hooks(tmp_path: Path, events: dict) -> None:
    (tmp_path / ".deepcode").mkdir()
    (tmp_path / ".deepcode" / "hooks.json").write_text(
        json.dumps({"hooks": events}), encoding="utf-8"
    )


def test_discovery_warns_about_an_event_the_engine_never_dispatches(tmp_path):
    """A dead hook key must be reported."""
    _write_hooks(
        tmp_path,
        {
            "OnError": [{"hooks": [{"type": "command", "command": "echo on-error"}]}],
            "PreToolUse": [{"hooks": [{"type": "command", "command": "echo alive"}]}],
        },
    )

    result = discover_hooks(
        str(tmp_path), home=str(tmp_path / "no_home"), project_trusted=True
    )

    # The unknown key does not run ...
    assert [h.event_name for h in result.handlers] == ["PreToolUse"]
    # ... and does not go unmentioned.
    assert len(result.warnings) == 1
    assert "OnError" in result.warnings[0]
    assert "never dispatched" in result.warnings[0]


def test_warning_names_the_source_file_the_operator_has_to_edit(tmp_path):
    """The warning has to say *where* the dead key is, or it cannot be fixed."""
    _write_hooks(tmp_path, {"Route": []})

    result = discover_hooks(
        str(tmp_path), home=str(tmp_path / "no_home"), project_trusted=True
    )

    assert result.handlers == []
    assert "hooks.json" in result.warnings[0]


def test_discovery_is_silent_when_every_event_is_known(tmp_path):
    """The converse: the warning fires on the key, not on every config."""
    _write_hooks(
        tmp_path,
        {"SessionStart": [{"hooks": [{"type": "command", "command": "echo start"}]}]},
    )

    result = discover_hooks(
        str(tmp_path), home=str(tmp_path / "no_home"), project_trusted=True
    )

    assert [h.event_name for h in result.handlers] == ["SessionStart"]
    assert result.warnings == []
