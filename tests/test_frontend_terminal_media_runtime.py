"""An audio failure cannot terminate or dispose its admitted successor."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path(__file__).with_name("frontend_terminal_media_runtime.mjs")
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "active_failure", "retry_current", "retry_remote_successor", "retired_setup",
    "reply_successor", "retry_successor", "retry_same_generation",
])
def test_audio_failure_uses_exact_terminal_command(scenario, tmp_path):
    result = subprocess.run(
        ["node", str(RUNTIME), scenario], cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    (tmp_path / f"terminal-media-{scenario}.json").write_text(
        json.dumps(json.loads(result.stdout), indent=2)
    )
