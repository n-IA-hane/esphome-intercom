"""Exercise the document's aggregate renewal and exact connection lifetime."""

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize(
    "scenario",
    [
        "aggregate_default",
        "advertised_interval",
        "frozen_resume",
        "old_renewal",
        "disconnect",
    ],
)
def test_document_lease_renewal_lifecycle(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_document_lease_runtime.mjs"), scenario],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
