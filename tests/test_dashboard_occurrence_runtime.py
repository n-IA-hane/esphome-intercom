"""The dashboard joins only matching Call occurrences from its two projections."""

from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize("scenario", [
    "matching", "monitor_ahead", "document_ahead", "held_old_query",
    "different_call", "other_endpoint", "zero_generation", "missing_generation",
])
def test_dashboard_joins_only_the_exact_monitor_and_document_occurrence(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_dashboard_occurrence_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
