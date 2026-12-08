"""Current Call/slot presentation comes only from the ordered monitor replica."""

from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize("scenario", [
    "ordered_activity", "activity_retraction", "revision_gap", "runtime_reset",
    "connection_replacement", "permissions_closed", "immutable_replay",
    "raw_event_rejected", "listener_isolation",
])
def test_activity_uses_the_same_ordered_monitor_projection(scenario):
    """Run the actual engine/reducer around a controlled HA delivery boundary."""
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_activity_projection.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
