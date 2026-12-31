"""Qualification tools require explicit lab and authentication locations."""

from types import SimpleNamespace

import pytest

from tools.qualification_paths import configured_path, lab_path


def test_lab_paths_require_an_explicit_root_or_override(monkeypatch, tmp_path):
    for variable in ("HA_LAB_ROOT", "HA_VOIP_LAB_ROOT", "HA_LAB_CREDENTIALS"):
        monkeypatch.delenv(variable, raising=False)
    assert lab_path("HA_LAB_CREDENTIALS", ".credentials") is None

    monkeypatch.setenv("HA_LAB_ROOT", str(tmp_path / "lab"))
    assert lab_path("HA_LAB_CREDENTIALS", ".credentials") == tmp_path / "lab/.credentials"

    monkeypatch.setenv("HA_LAB_CREDENTIALS", str(tmp_path / "private-credentials"))
    assert lab_path("HA_LAB_CREDENTIALS", ".credentials") == tmp_path / "private-credentials"


def test_configured_paths_preserve_explicit_profile_priority(monkeypatch, tmp_path):
    monkeypatch.setenv("INBOUND_CALLER_CONFIG", str(tmp_path / "caller"))
    monkeypatch.setenv("TRUNK_PEER_CONFIG", str(tmp_path / "fallback"))
    assert configured_path("INBOUND_CALLER_CONFIG", "TRUNK_PEER_CONFIG") == tmp_path / "caller"


def test_explicit_token_file_does_not_require_browser_credentials(tmp_path):
    from tools.live_voip_qualification import qualification_token

    token_file = tmp_path / "token"
    token_file.write_text("test-access-token\n")
    args = SimpleNamespace(token="", token_file=token_file, auth_file=None)
    assert qualification_token(args) == "test-access-token"


def test_browser_auth_requires_explicit_private_files(monkeypatch):
    from tools import ha_playwright_auth

    monkeypatch.delenv("PLAYWRIGHT_STORAGE_STATE", raising=False)
    monkeypatch.delenv("HA_PLAYWRIGHT_REFRESH_CREDENTIALS", raising=False)
    assert ha_playwright_auth._storage_candidates() == ()
    with pytest.raises(RuntimeError, match="HA_PLAYWRIGHT_REFRESH_CREDENTIALS"):
        ha_playwright_auth._credentials_path()


def test_missing_baresip_profile_fails_before_starting_a_process(monkeypatch):
    from tools.browser_phone_matrix import BareSip

    def unexpected_process(*_args, **_kwargs):
        pytest.fail("a peer process started without an explicit profile")

    monkeypatch.setattr("tools.browser_phone_matrix.subprocess.Popen", unexpected_process)
    with pytest.raises(ValueError, match="explicit bareSIP profile"):
        BareSip(None)
