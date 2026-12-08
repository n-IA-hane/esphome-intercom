"""A view rebinding cannot retire or command another phone's occurrence."""

from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.js_runtime


@pytest.mark.parametrize("scenario", [
    "esp_service_failure", "esp_service_success", "esp_lookup_failure",
    "esp_lookup_success", "esp_current_failure", "ha_originate_rebind",
    "ha_originate_rebind_back", "ha_answer_rebind", "ha_answer_rebind_back",
    "ha_visual_config",
])
def test_card_operation_retains_its_exact_view_binding(scenario):
    result = subprocess.run(
        ["node", "--experimental-vm-modules",
         str(ROOT / "tests/frontend_card_operation_runtime.mjs"), scenario],
        cwd=ROOT, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_card_cannot_retire_document_media_directly():
    """Views submit intentions; the document's exact resource owner retires media."""
    source = (ROOT / "custom_components/voip_stack/frontend/voip-stack-card.js").read_text()
    direct_retirement = re.compile(
        r"\bvoipStackEngine\s*(?:\.\s*(?:close|releaseLocalMedia)\b"
        r"|\[\s*['\"](?:close|releaseLocalMedia)['\"]\s*\])"
    )
    assert not direct_retirement.search(source)
    for forbidden in ("voipStackEngine.close()", "voipStackEngine['releaseLocalMedia'](call, endpoint)"):
        assert direct_retirement.search(forbidden), "The boundary rejects the deleted capability"
