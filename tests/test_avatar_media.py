"""Check the shipped streams independently of ESPHome's URL cache."""

from io import BytesIO
from pathlib import Path
import struct

from PIL import Image
import pytest


ROOT = Path(__file__).resolve().parents[1] / "assets/images/assistant"
HEADER = struct.Struct("<4sBBHHHH")
ENTRY = struct.Struct("<IH")
ANIMATED = {"idle", "listening", "thinking", "happy", "angry", "neutral"}
FIXED = {"error", "error_no_wifi", "error_no_ha", "loading", "timer_finished"}


@pytest.mark.parametrize("theme", ["raven", "n-IA-hane"])
@pytest.mark.parametrize("side", [240, 360, 400])
def test_shipped_avatar_clips(theme, side):
    files = list((ROOT / theme / str(side)).glob("*.ljp"))
    assert {file.stem for file in files} == ANIMATED | FIXED
    for file in files:
        data = file.read_bytes()
        magic, version, flags, width, height, count, forward = HEADER.unpack_from(data)
        assert (magic, version, flags, width, height) == (b"LJP1", 1, 0, side, side)
        assert count == forward > 0
        assert (forward > 1) == (file.stem in ANIMATED)
        position = HEADER.size + count * ENTRY.size
        for index in range(count):
            offset, delay = ENTRY.unpack_from(data, HEADER.size + index * ENTRY.size)
            assert offset == position and delay == 125
            length, = struct.unpack_from("<I", data, offset)
            position = offset + 4 + length
            assert position <= len(data)
            with Image.open(BytesIO(data[offset + 4:position])) as frame:
                assert frame.size == (side, side) and frame.format == "JPEG"
                assert not frame.info.get("progressive")
                frame.load()
                if side != 400:
                    assert max(frame.getpixel((0, 0))) <= 8
        assert position == len(data)
