"""Generate the public WS3 twice and verify the actual linked LVGL decoder."""

import os
from pathlib import Path
import re
import struct
import subprocess
import sys

from esphome import yaml_util
import pytest
import yaml

from tests.test_package_composition import ROOT, device_config


PROFILE = "yamls/full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml"
FIXTURE = ROOT / "tests/fixtures/lvgl_lz4"


def generate(directory, enabled):
    features = yaml_util.load_yaml(ROOT / PROFILE)["substitutions"]["firmware_features"]
    config = device_config(directory, features, PROFILE, overrides={"lvgl_lz4_static": True} if enabled else {})
    subprocess.run([sys.executable, "-m", "esphome", "compile", "--only-generate", str(config)], check=True)
    return next((directory / ".esphome/build").glob("*/src"))


def arrays(src):
    cpp = (src / "main.cpp").read_text()
    names = {symbol: (name, kind) for name, kind, symbol in re.findall(
        r"new\((\w+)\) (image::Image|lvgl_lz4::StaticImage|lvgl_gif::GifAnimation)\((\w+),", cpp)}
    result = {}
    for symbol, values in re.findall(r"static constexpr uint8_t (\w+)\[\] PROGMEM = \{([^}]+)\};", cpp):
        if symbol in names:
            name, kind = names[symbol]
            result[name] = (kind, bytes.fromhex(values.replace("0x", "").replace(",", "")))
    return result


def compare_sources(base, opt):
    assert "lvgl_lz4" not in (base / "esphome.h").read_text()
    assert "#define LV_USE_LZ4 0" in (base / "lv_conf.h").read_text()
    cfg = (opt / "lv_conf.h").read_text()
    for flag in ("LV_USE_LZ4", "LV_USE_LZ4_INTERNAL", "LV_BIN_DECODER_RAM_LOAD"):
        assert f"#define {flag} 1" in cfg
    original, candidate = arrays(base), arrays(opt)
    # The idle avatar is now one compressed stream, independent of static LZ4.
    animation = original.pop("idle_gif")
    assert animation[0] == "lvgl_gif::GifAnimation" and animation[1]
    assert candidate.pop("idle_gif") == animation
    assert original.keys() == candidate.keys() == {
        "assistant_gui_error", "assistant_gui_listening", "assistant_gui_thinking",
        "assistant_gui_timer_finished", "assistant_gui_initializing", "error_no_wifi",
        "error_no_ha", "mood_happy", "mood_neutral", "mood_angry",
    }
    stream = bytearray()
    for name, (kind, raw) in original.items():
        assert kind == "image::Image" and len(raw) == 360 * 360 * 2
        compressed_kind, payload = candidate[name]
        assert compressed_kind == "lvgl_lz4::StaticImage"
        assert struct.unpack_from("<III", payload) == (2, len(payload) - 12, len(raw))
        assert len(payload) < len(raw)
        stream.extend(struct.pack("<I", len(payload)) + payload + raw)
    return stream


@pytest.mark.timeout(420)
@pytest.mark.diagnostic_reference
@pytest.mark.integration
def test_ws3_native_lz4_decoder(tmp_path):
    assert os.environ.get("LVGL_HOST_SOURCE"), "Provide the managed LVGL source from the Box firmware build"
    source = Path(os.environ["LVGL_HOST_SOURCE"])
    metadata = yaml.safe_load((source / "idf_component.yml").read_text())
    assert metadata["version"] == "9.6.0"
    assert metadata["repository_info"]["commit_sha"] == "80ca777e37a2b176770726a02e07a6fb79ef0b39"
    stream = compare_sources(generate(tmp_path / "base", False), generate(tmp_path / "opt", True))
    build = tmp_path / "build"
    subprocess.run(["cmake", "-S", str(FIXTURE), "-B", str(build), f"-DLVGL_SOURCE={source}"], check=True)
    subprocess.run(["cmake", "--build", str(build), "--target", "image_oracle", "--parallel", "3"], check=True)
    for args in ([], ["existing-cache"]):
        subprocess.run([str(build / "image_oracle"), *args], input=stream, check=True, timeout=10)
