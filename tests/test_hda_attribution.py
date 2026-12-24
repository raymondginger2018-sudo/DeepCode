"""Regression for scripts/hda_attribution.py (arXiv:2610.22466 HDA protocol).

Properties under test:
  1. pure overfitting (search +10, heldout +0) ⇒ overfitting_share == 1.0
  2. full transfer (search +10, heldout +10) ⇒ overfitting_share == 0.0,
     residual_share_upper_bound == 1.0
  3. partial transfer (+10 search, +4 heldout) ⇒ 0.6 / 0.4 split
  4. search_gain <= 0 ⇒ verdict "no_gain" (paper only attributes
     settings with significant search-set gains)
  5. measured TTS path: tts_share = (tts_baseline_after - before)/gain,
     clamped to [0, 1]; absent baseline ⇒ tts_share is None + note
     (never a fabricated proxy; a note must not fail --strict)
  6. warnings fire at combined share > 50% (paper: 14/21 settings) and
     at held-out gain <= 0
  7. missing fields raise ValueError (incomplete protocol ≠ attributable)
  8. failure boundary is carried verbatim on every report
  9. --strict exits 1 on warnings / no_gain, 0 otherwise
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.hda_attribution import (  # noqa: E402
    FAILURE_BOUNDARY,
    attribute_gain,
    main,
    render_markdown,
)


def test_pure_overfitting_share_is_one() -> None:
    report = attribute_gain(
        {
            "search_before": 0.50,
            "search_after": 0.60,
            "heldout_before": 0.50,
            "heldout_after": 0.50,
        }
    )
    assert report["verdict"] == "attributed"
    assert report["overfitting_share"] == pytest.approx(1.0)
    assert report["residual_share_upper_bound"] == pytest.approx(0.0)
    assert any("did not transfer" in w for w in report["warnings"])


def test_full_transfer_residual_is_upper_bound_one() -> None:
    report = attribute_gain(
        {
            "search_before": 0.50,
            "search_after": 0.60,
            "heldout_before": 0.50,
            "heldout_after": 0.60,
        }
    )
    assert report["verdict"] == "attributed"
    assert report["overfitting_share"] == pytest.approx(0.0)
    assert report["residual_share_upper_bound"] == pytest.approx(1.0)
    assert not any("did not transfer" in w for w in report["warnings"])


def test_partial_transfer_split() -> None:
    # search +10, heldout +4 ⇒ transfer 0.4, overfitting 0.6, residual 0.4
    report = attribute_gain(
        {
            "search_before": 0.50,
            "search_after": 0.60,
            "heldout_before": 0.50,
            "heldout_after": 0.54,
        }
    )
    assert report["overfitting_share"] == pytest.approx(0.6)
    assert report["residual_share_upper_bound"] == pytest.approx(0.4)
    # 合计 0.6 > 0.50 ⇒ 论文常态线报警
    assert any("exceeds 50%" in w for w in report["warnings"])


def test_no_gain_verdict() -> None:
    report = attribute_gain(
        {
            "search_before": 0.60,
            "search_after": 0.55,
            "heldout_before": 0.60,
            "heldout_after": 0.62,
        }
    )
    assert report["verdict"] == "no_gain"
    assert report["overfitting_share"] is None
    assert any(
        "no_gain" in w or "Nothing" in w or "nothing" in w for w in report["warnings"]
    )


def test_measured_tts_share() -> None:
    # search gain 0.20; tts baseline +0.10 ⇒ tts_share 0.5;
    # overfitting = 1 - 0.15/0.20 = 0.25; residual = 1 - 0.25 - 0.5 = 0.25
    report = attribute_gain(
        {
            "search_before": 0.50,
            "search_after": 0.70,
            "heldout_before": 0.50,
            "heldout_after": 0.65,
            "tts_baseline_after": 0.60,
        }
    )
    assert report["tts_measured"] is True
    assert report["tts_share"] == pytest.approx(0.5)
    assert report["overfitting_share"] == pytest.approx(0.25)
    assert report["residual_share_upper_bound"] == pytest.approx(0.25)


def test_unmeasured_tts_is_none_not_proxy() -> None:
    report = attribute_gain(
        {
            "search_before": 0.50,
            "search_after": 0.60,
            "heldout_before": 0.50,
            "heldout_after": 0.55,
        }
    )
    assert report["tts_share"] is None
    assert report["tts_measured"] is False
    # 信息性说明走 notes, 不是 warning —— 未测 TTS 不该让 --strict 拒掉
    # 一条 otherwise-clean 的记录。
    assert any("unmeasured" in n for n in report["notes"])
    assert not any("unmeasured" in w for w in report["warnings"])
    md = render_markdown(report)
    assert "unmeasured" in md
    assert "token" not in md.lower() or "tokens_before" not in report


def test_negative_heldout_transfer_warns() -> None:
    report = attribute_gain(
        {
            "search_before": 0.50,
            "search_after": 0.70,
            "heldout_before": 0.60,
            "heldout_after": 0.55,
        }
    )
    assert report["overfitting_share"] == pytest.approx(1.0)
    assert any("did not transfer" in w for w in report["warnings"])


def test_missing_field_raises() -> None:
    with pytest.raises(ValueError, match="heldout_after"):
        attribute_gain(
            {"search_before": 0.5, "search_after": 0.6, "heldout_before": 0.5}
        )


def test_failure_boundary_verbatim_on_every_report() -> None:
    for record in (
        {
            "search_before": 0.5,
            "search_after": 0.6,
            "heldout_before": 0.5,
            "heldout_after": 0.5,
        },
        {
            "search_before": 0.6,
            "search_after": 0.5,
            "heldout_before": 0.6,
            "heldout_after": 0.6,
        },
    ):
        report = attribute_gain(record)
        assert report["failure_boundary"] == FAILURE_BOUNDARY
        assert (
            "validation-based signals are insufficient" in (report["failure_boundary"])
        )
        assert FAILURE_BOUNDARY in render_markdown(report)


def test_strict_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    good = tmp_path / "good.json"
    good.write_text(
        json.dumps(
            {
                "search_before": 0.5,
                "search_after": 0.6,
                "heldout_before": 0.5,
                "heldout_after": 0.6,
            }  # full transfer, no warnings
        ),
        encoding="utf-8",
    )
    bad = tmp_path / "bad.json"
    bad.write_text(
        json.dumps(
            {
                "search_before": 0.5,
                "search_after": 0.6,
                "heldout_before": 0.5,
                "heldout_after": 0.5,
            }  # pure overfitting ⇒ warning
        ),
        encoding="utf-8",
    )

    assert main([str(good), "--strict"]) == 0
    assert main([str(bad), "--strict"]) == 1
    out = capsys.readouterr().out
    assert "HDA 归因报告" in out
    assert FAILURE_BOUNDARY in out


def test_self_test_passes() -> None:
    assert main(["--self-test"]) == 0
