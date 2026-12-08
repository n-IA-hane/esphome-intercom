"""The real keypad and document media owner keep DTMF on its authorized call."""

from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize("scenario", [
    "other_account", "same_account", "generation_successor", "generation_pending",
    "authorization_revoked", "no_control", "socket_replaced", "unscoped",
    "missing_generation", "zero_generation",
])
def test_keypad_uses_only_the_exact_authorized_media_socket(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_dtmf_scope_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
