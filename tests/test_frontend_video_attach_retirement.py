"""Retired optional video startup cannot close the exact media successor."""

from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize(
    ("barrier", "completion"),
    [("sign_path", "resolve"), ("sign_path", "reject"), ("decoder", "resolve")],
)
def test_retired_video_start_preserves_same_call_successor(barrier, completion):
    """Exercise the real engine, Video owner and receiver across a late host result."""
    result = subprocess.run(
        [
            "node",
            str(ROOT / "tests/frontend_video_attach_retirement.mjs"),
            barrier,
            completion,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
