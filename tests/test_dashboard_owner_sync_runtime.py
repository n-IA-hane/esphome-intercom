"""Dashboard bindings consume the common ordered account replica."""

from pathlib import Path
import shutil
import subprocess

import pytest


pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is unavailable")
def test_dashboard_owner_sync_survives_rebinding_and_current_failure():
    for scenario in (
        "late_reject", "late_success", "return_to_A", "newer_push",
        "current_failure", "queued_rebind",
    ):
        result = subprocess.run(
            ["node", str(Path(__file__).with_name("frontend_owner_sync_runtime.mjs")), scenario],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert result.returncode == 0, scenario + "\n" + result.stdout + result.stderr
