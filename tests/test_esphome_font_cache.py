"""Verify the download boundary separately from the native font and glyph tests."""
import hashlib
import os
import re
import subprocess
import sys
from types import SimpleNamespace

from esphome import net_retry
import pytest

from tests.fixtures.offline_schema import schema_fonts


def test_recorded_font_responses_point_to_verified_assets(tmp_path):
    catalog = schema_fonts.CATALOG
    requested = set(catalog["aliases"].values())
    for url, css in catalog["css"].items():
        assert schema_fonts.font_bytes(tmp_path, url) == css.encode()
        source, = re.findall(r"url\((https://fonts\.gstatic\.com/[^)]+\.ttf)\)", css)
        requested.add(source)
    assert requested == set(catalog["ttf"])
    assert all(re.fullmatch(r"[a-f0-9]{64}", digest) for digest in catalog["ttf"].values())
    assert schema_fonts.font_bytes(tmp_path, "https://example.org/other.ttf") is None


def test_schema_font_css_is_fresh_without_a_network_connection(tmp_path):
    # Explicitly exercise the subprocess fixture. ESPHome only attempts the
    # second stage of Google Fonts prefetch for a fresh CSS response.
    css_url, css = next(iter(schema_fonts.CATALOG["css"].items()))
    path = tmp_path / "font.css"
    probe = """
import sys
from pathlib import Path
from esphome import external_files
from requests import Session

def offline(*args, **kwargs):
    raise AssertionError("Unexpected network request")

Session.request = offline
path = Path(sys.argv[3])
external_files.download_content(sys.argv[2], path)
assert external_files.is_fresh_this_run(path)
"""
    subprocess.run(
        [sys.executable, "-c", probe, "esphome", css_url, str(path)],
        env={**os.environ, "VOIP_SCHEMA_FONT_CACHE": str(tmp_path)},
        check=True, timeout=10,
    )
    assert path.read_text() == css


def test_prefetch_reuses_only_verified_bytes_and_detects_corruption(tmp_path, monkeypatch):
    catalog = schema_fonts.CATALOG
    alias, pinned = next(iter(catalog["aliases"].items()))
    # This test exercises transport and caching only. ESPHome profile tests
    # use the real, unmodified fonts with the committed SHA256 values.
    content = b"transport test"
    digest = hashlib.sha256(content).hexdigest()
    monkeypatch.setitem(catalog, "ttf", {pinned: digest})
    requests = []

    def fetch(method, url, *, timeout):
        requests.append((method, url))
        return SimpleNamespace(content=content, raise_for_status=lambda: None)

    monkeypatch.setattr(net_retry, "http_request", fetch)
    schema_fonts.prepare(tmp_path)
    schema_fonts.prepare(tmp_path)
    assert requests == [("GET", pinned)]
    assert schema_fonts.font_bytes(tmp_path, alias) == schema_fonts.font_bytes(tmp_path, pinned) == content
    (tmp_path / digest).write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        schema_fonts.font_bytes(tmp_path, alias)
    schema_fonts.prepare(tmp_path)
    assert requests == [("GET", pinned)] * 2
    assert schema_fonts.font_bytes(tmp_path, alias) == content
    content = b"corrupt download"
    with pytest.raises(ValueError, match="SHA256 mismatch"):
        schema_fonts.prepare(tmp_path / "cold")
    assert not (tmp_path / "cold" / digest).exists()
