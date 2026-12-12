"""Measure real setup() symbols and ensure the estimator emits metrics only."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

pytest.importorskip("elftools")
from tools import estimate_lvgl_lz4 as estimator  # noqa: E402


@pytest.fixture
def build(tmp_path):
    firmware = tmp_path / "firmware.elf"
    source = tmp_path / "main.cpp"
    # Retain two local C++ arrays in a linked ELF using ESPHome's naming scheme.
    subprocess.run(
        ["g++", "-x", "c++", "-", "-o", str(firmware)],
        input="""
        void setup() {
          static constexpr unsigned char uint8_t_id_13[512] __attribute__((used)) = {1, 0, 3};
          static constexpr unsigned char uint8_t_id_14[256] __attribute__((used)) = {4, 5, 0};
        }
        int main() { setup(); }
        """,
        text=True,
        check=True,
    )
    source.write_text(
        """new(private_name) image::Image(uint8_t_id_13, 16, 16, image::IMAGE_TYPE_RGB565, image::TRANSPARENCY_OPAQUE, false);
new(idle_03) image::Image(uint8_t_id_14, 16, 8, image::IMAGE_TYPE_RGB565, image::TRANSPARENCY_OPAQUE, false);
new(cover) sendspin_::ArtworkImageView(nullptr, 400, 400, image::IMAGE_TYPE_RGB565, image::TRANSPARENCY_OPAQUE, false);
"""
    )
    return firmware, source


def test_reports_separate_verified_lvgl_payloads(build):
    result = subprocess.run(
        [sys.executable, str(Path(estimator.__file__)), *build],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "private_name" not in result.stdout and not result.stderr
    report = json.loads(result.stdout)
    assert report["verified_images"] == report["total"]["images"] == 2
    assert report["header_bytes_per_image"] == 12
    assert report["static"]["raw_bytes"] == 512
    assert report["idle"]["raw_bytes"] == 256
    assert report["total"]["largest_raw_bytes"] == 512
    assert report["total"]["lvgl_bytes"] == report["static"]["lvgl_bytes"] + report["idle"]["lvgl_bytes"]
    assert report["total"]["saved_bytes"] == 768 - report["total"]["lvgl_bytes"] > 0
    assert set(build[0].parent.iterdir()) == set(build)


@pytest.mark.parametrize(
    ("original", "replacement", "error"),
    [
        ("16, 16", "32, 16", "dimensions"),
        ("uint8_t_id_13", "unknown", "symbol"),
        ("OPAQUE", "ALPHA_CHANNEL", "layout"),
    ],
)
def test_mismatched_or_unsupported_images_fail_closed(build, original, replacement, error):
    firmware, source = build
    source.write_text(source.read_text().replace(original, replacement))
    with pytest.raises(ValueError, match=error):
        estimator.measure(firmware, source)


def test_same_size_corrupt_decode_is_rejected(monkeypatch):
    lib = estimator.codec.load_lz4()

    def corrupt(block, output, size, capacity):
        output[0] = 0xff
        return capacity

    monkeypatch.setattr(lib, "LZ4_decompress_safe", corrupt)
    with pytest.raises(RuntimeError, match="round trip"):
        estimator.codec.encode(bytes(64), lib)
