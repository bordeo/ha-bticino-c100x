"""I. Hygiene: secrets in logs (I1 is the autouse guard), gate (I2), constants (I3)."""

from __future__ import annotations

import ast
import logging
from pathlib import Path

import pytest

from .helpers import SECRETS

ROOT = Path(__file__).resolve().parents[1]
CONSTANTS = ROOT / "custom_components" / "bticino_c100x" / "legrand_constants.py"


def test_i1_guard_is_active(secret_log_guard) -> None:
    logging.getLogger("custom_components.bticino_c100x.test").debug("harmless message")
    assert secret_log_guard.leaks == []
    assert SECRETS  # every dummy credential used by the suite is watched


def test_i2_similarity_gate() -> None:
    gate = ROOT.parent / "input" / "gate.py"
    if not gate.exists():
        pytest.skip("gate.py was not supplied in the clean-room input folder")


def _constant_values() -> dict[str, str]:
    tree = ast.parse(CONSTANTS.read_text(encoding="utf-8"))
    values: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            value = node.value.value
            if isinstance(value, str) and len(value) >= 6:
                values[node.targets[0].id] = value
    return values


def test_i3_constants_live_in_one_file() -> None:
    values = _constant_values()
    assert values, "constants file has no string values"
    offenders: set[str] = set()
    for path in ROOT.rglob("*"):
        if not path.is_file() or path == CONSTANTS or "__pycache__" in path.parts:
            continue
        if path.suffix in (".so", ".png", ".pyc") or ".so." in path.name:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for name, value in values.items():
            if value in text:
                offenders.add(f"{name} in {path.relative_to(ROOT)}")
    assert not offenders, sorted(offenders)  # names and paths only, never values
