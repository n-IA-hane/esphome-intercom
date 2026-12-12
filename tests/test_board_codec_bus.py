"""Protect board I2C clock choices independently of I2S sample rates."""

from pathlib import Path

import pytest
import yaml
from esphome import config_validation as cv

BOARD = Path(__file__).resolve().parents[1] / "packages" / "board"


@pytest.mark.parametrize("profile", [
    "waveshare_s3_audio", "waveshare-s3-phone", "waveshare_s3_box_v2",
    "waveshare-s3-box-v1-aec", "waveshare-s3-box-v1-phone-afe",
    "spotpear_ball_v2", "spotpear-ball-v2-phone",
    "waveshare-p4-full-landscape", "waveshare-p4-full-portrait", "waveshare-p4-phone",
])
def test_codec_bus_clock(profile):
    buses = yaml.load((BOARD / f"{profile}.yaml").read_text(), Loader=yaml.BaseLoader)["i2c"]
    if isinstance(buses, dict):
        buses = [buses]
    codec, = [bus for bus in buses if bus["id"] in {"i2c_bus", "internal_i2c"}]
    expected = 400_000 if profile.startswith("waveshare-p4") else 100_000
    assert cv.frequency(codec["frequency"]) == expected
