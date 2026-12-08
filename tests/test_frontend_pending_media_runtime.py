"""A prepared browser route must attach before its public call reply commits."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path(__file__).with_name("frontend_pending_media_runtime.mjs")
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "answer_ready", "answer_commit_progress", "pickup_ready", "ready", "ordinary_call", "duplicate", "queued_prepared", "late_query_reply", "success_during_resume",
    "stale_replay", "no_prepared", "query_call", "query_generation", "query_endpoint",
    "query_owner", "query_attach", "query_control", "query_sequence", "query_revision",
    "second_query_generation", "cancel_query", "cancel_setup", "cancel_after_success", "cancel_terminal_after_success",
    "setup_failure", "service_error_setup", "service_error_ready",
    "successor_generation", "successor_same_generation",
])
def test_prepared_audio_readiness_unblocks_pending_public_call(scenario, tmp_path):
    result = subprocess.run(
        ["node", str(RUNTIME), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    (tmp_path / f"prepared-public-call-{scenario}.json").write_text(
        json.dumps(json.loads(result.stdout), indent=2)
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario,selector", [
    ("ready", "endpoint"), ("ready", "device"), ("ready", "preferred"),
    ("cancel_setup", "endpoint"), ("cancel_setup", "device"), ("cancel_setup", "preferred"),
    ("ready", "preferred_mismatch"), ("scope_revoked", "preferred"),
])
def test_pending_call_shares_only_the_resolved_phone_subscription(scenario, selector, tmp_path):
    result = subprocess.run(
        ["node", str(RUNTIME), scenario, selector],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    (tmp_path / f"pending-scope-{selector}-{scenario}.json").write_text(
        json.dumps(json.loads(result.stdout), indent=2)
    )
