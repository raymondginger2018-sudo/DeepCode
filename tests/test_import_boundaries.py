"""Architecture guard: documented module import boundaries stay intact."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from check_import_boundaries import find_violations  # noqa: E402


def test_import_boundaries_are_clean() -> None:
    assert find_violations() == []
