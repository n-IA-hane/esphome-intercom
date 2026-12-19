"""Verify the wired P4 example through native ESPHome composition and codegen."""

from pathlib import Path
import subprocess
import sys

from esphome import yaml_util
import pytest

from tests.native_profile import by_id, profile
from tests.test_package_composition import device_config

ROOT = Path(__file__).resolve().parents[1]
PROFILE = "yamls/voip-only/esphome-native/generic-p4-ethernet-voip.yaml"
pytestmark = [pytest.mark.architecture, pytest.mark.timeout(180)]


def test_p4_ethernet_board_routes_analog_mic_and_speaker_over_one_bus():
    config = profile(PROFILE)
    assert not {
        "wifi", "esp32_hosted", "esp_audio_stack", "esp_afe", "esp_aec",
        "display", "lvgl", "esp_video_camera", "voice_assistant", "micro_wake_word",
    }.intersection(config)
    assert config["esp32"]["variant"] == "esp32p4"
    assert config["esp32"]["flash_size"] == "32MB"
    assert config["ethernet"] == {
        "type": "IP101", "phy_addr": 1, "mdc_pin": "GPIO31", "mdio_pin": "GPIO52",
        "power_pin": "GPIO51", "clk": {"mode": "CLK_EXT_IN", "pin": "GPIO50"},
    }
    control = by_id(config["i2c"], "internal_i2c")
    assert (control["sda"], control["scl"]) == ("GPIO7", "GPIO8")
    assert by_id(config["switch"], "speaker_power")["pin"] == "GPIO53"
    bus, = config["i2s_audio"]
    assert bus["full_duplex"] is True
    assert (bus["i2s_mclk_pin"], bus["i2s_bclk_pin"], bus["i2s_lrclk_pin"]) == ("GPIO13", "GPIO12", "GPIO10")
    codec, = config["audio_dac"]
    assert codec["platform"] == "es8311" and int(str(codec["address"]), 0) == 0x18
    assert codec["use_mclk"] is True and codec["use_microphone"] is False
    mic = by_id(config["microphone"], "mic_main")
    speaker = by_id(config["speaker"], "hw_speaker")
    assert mic["i2s_audio_id"] == speaker["i2s_audio_id"] == bus["id"]
    assert mic["sample_rate"] == speaker["sample_rate"] == codec["sample_rate"] == 16000
    assert mic["bits_per_sample"] == speaker["bits_per_sample"] == codec["bits_per_sample"] == "16bit"
    assert mic["i2s_din_pin"] == "GPIO11" and speaker["i2s_dout_pin"] == "GPIO9"
    assert speaker["audio_dac"] == codec["id"]
    assert "video" not in config["voip_stack"]


@pytest.mark.parametrize("early", [False, True])
def test_p4_ethernet_generates_native_duplex_without_wifi_credentials(tmp_path, early):
    features = yaml_util.load_yaml(ROOT / PROFILE)["substitutions"]["firmware_features"]
    overrides = {}
    if early:
        features = ["voip", "blf"]
        overrides = {"p4_engineering_sample": True, "audio_mic_channel": "right", "speaker_enable_pin": ""}
    path = device_config(tmp_path, features, PROFILE, overrides=overrides)
    (tmp_path / "secrets.yaml").unlink()
    result = subprocess.run(
        [sys.executable, "-m", "esphome", "compile", "--only-generate", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    src = next(tmp_path.rglob("main.cpp")).parent
    sdk = (src.parent / "sdkconfig.generic-p4-eth").read_text()
    assert f"CONFIG_ESP32P4_SELECTS_REV_LESS_V3={'y' if early else 'n'}" in sdk
    defines = (src / "esphome/core/defines.h").read_text().splitlines()
    for symbol in ("ETHERNET_IP101", "I2S_AUDIO_FULL_DUPLEX", "ESPHOME_VOIP_STACK_PCM", "VOIP_HA_AUTO_REGISTER"):
        assert f"#define USE_{symbol}" in defines
    for feature in ("blf", "directory", "mwi"):
        assert (f"#define USE_ESPHOME_VOIP_{feature.upper()}" in defines) == (feature in features)
    cpp = (src / "main.cpp").read_text()
    assert ("speaker_power->" in cpp) is not early
    assert f"mic_main->set_std_slot_mask(::I2S_STD_SLOT_{'RIGHT' if early else 'LEFT'})" in cpp
    assert "codec_bus->set_audio_in(mic_main)" in cpp
    assert "codec_bus->set_audio_out(hw_speaker)" in cpp
    assert "phone->set_microphone(mic_main)" in cpp
    assert "phone->set_speaker(voip_speaker_input)" in cpp
    assert "voip_speaker_input->set_output_speaker(hw_speaker)" in cpp
    assert "voip_speaker_input->set_target_sample_rate(16000)" in cpp
