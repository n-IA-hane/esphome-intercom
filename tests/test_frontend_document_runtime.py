"""Exercise the shared document command/store against controlled browser APIs."""

from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "percall_autoanswer", "percall_autoanswer_disarmed", "presence", "late_snapshot", "query_absence", "coalesced_answer", "candidate_failure", "autoanswer_unmounted",
    "paging_manual_reply", "paging_no_capture", "late_capture", "autoanswer_disarmed", "optional_camera",
])
def test_shared_document_contract(scenario):
    result = subprocess.run(["node", str(ROOT / "tests/frontend_document_runtime.mjs"), scenario],
                            cwd=ROOT, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
