"""Late lifecycle observers cannot release or reacquire a successor's media."""

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "terminal_generation", "health_generation", "health_same_generation", "health_current",
    "handoff_ended", "handoff_successor", "handoff_reset", "handoff_current",
    "inspection_successor", "inspection_reset", "inspection_revoked",
    "replacement_socket_close", "replacement_old_terminal", "replacement_reconcile", "replacement_chain",
    "replacement_lookup_superseded", "replacement_lookup_other", "replacement_local_close", "replacement_new_connection",
    "video_push_during_audio_attach",
])
def test_document_media_recovery_preserves_current_owner(scenario):
    result = subprocess.run(["node", str(ROOT / "tests/frontend_media_recovery_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
