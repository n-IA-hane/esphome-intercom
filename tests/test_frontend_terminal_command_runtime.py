"""Manual terminal commands retain their exact occurrence and local media scope."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path(__file__).with_name("frontend_terminal_command_runtime.mjs")
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "duplicate", "distinct_generations", "infer_generation", "late_reply",
    "late_query", "late_reconnect", "late_retry_reply", "same_generation_successor",
    "same_generation_two_commands",
])
def test_terminal_reply_cannot_release_another_occurrence(scenario, tmp_path):
    result = subprocess.run(["node", str(RUNTIME), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr or result.stdout
    (tmp_path / f"terminal-command-{scenario}.json").write_text(
        json.dumps(json.loads(result.stdout), indent=2)
    )
