"""One document intention prepares required audio before the server reply."""

from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "originate_coalesced", "pickup_coalesced", "originate_camera_pending", "answer_camera_pending",
])
def test_document_intention_joins_required_audio_without_camera_wait(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_pending_media_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", [
    "query_runtime_reset", "stale_answer_generation", "stale_answer_dial", "storage_spoof",
    "request_sequence_lifecycle", "autoanswer_next_dial",
    "stale_decline_generation", "stale_decline_dial", "unknown_endpoint_id",
    "unknown_endpoint_device", "monitor_snapshot_order",
    "alias_stream", "alias_query", "alias_media_query",
    "media_inspection_publishes", "media_inspection_then_push", "media_inspection_scope",
])
def test_document_authority_comes_from_the_ordered_server_projection(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_document_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_reload_recovers_exact_prepared_grant_and_sends_audio_ready():
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_media_recovery_runtime.mjs"), "prepared_reload"],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("scenario", ["prepared_reload_muted", "prepared_reload_new_generation"])
def test_reload_mute_preference_requires_the_exact_authorized_generation(scenario):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_media_recovery_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
@pytest.mark.parametrize("outcome", ["success", "failure"])
def test_hangup_retires_only_the_exact_originate_intention(outcome):
    result = subprocess.run(
        ["node", str(ROOT / "tests/frontend_document_runtime.mjs"), f"originate_retirement_{outcome}"],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
