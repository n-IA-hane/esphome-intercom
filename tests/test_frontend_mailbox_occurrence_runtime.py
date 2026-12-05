"""Voicemail actions retain the exact server occurrence across asynchronous I/O."""

from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize("scenario", [
    "current_list", "current_confirmation", "current_list_failure",
    "late_list", "late_confirmation", "late_list_failure",
    "stale_confirmation_generation", "missing_confirmation_generation",
])
def test_mailbox_callbacks_cannot_command_a_reused_call_id(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_mailbox_occurrence_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
