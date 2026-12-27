"""Voicemail actions retain the exact server occurrence across asynchronous I/O."""

from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize("scenario", [
    "current", "denied", "replaced_before", "replaced_during",
])
def test_listening_to_another_message_only_ends_the_playback_it_replaces(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_mailbox_occurrence_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
