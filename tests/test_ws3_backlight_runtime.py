"""Run the V2 board's binding on the actual ESPHome host light and scheduler."""

import os
from pathlib import Path
import subprocess
import sys

import pytest
from esphome import yaml_util
from esphome.core import Lambda

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(180)
def test_manual_and_unpublished_targets_drive_the_same_display(tmp_path):
    board = yaml_util.load_yaml(ROOT / "packages/board/waveshare_s3_box_v2_display.yaml")
    boot = board["esphome"]["on_boot"][0]
    # Replace the panel with an observer. The real LVGL layer has its own pixel test.
    binding = str(boot["then"][0]["lambda"])
    binding = binding.replace("id(ota_display).set_screen_on(", "id(visible) = (")
    light = board["light"][0]
    config = {
        "host": {},
        "esphome": {
            "name": "backlight-target-test",
            "includes": ["<cstdlib>"],
            "build_path": str(tmp_path / "build"),
            "on_boot": {"priority": boot["priority"], "then": [
                {"lambda": Lambda(binding)},
                {"delay": "500ms"},
                {"lambda": Lambda("""
                    if (!id(visible)) std::exit(1);
                    id(backlight).turn_off().set_transition_length(0).perform();
                    if (id(visible) || id(backlight).remote_values.is_on()) std::exit(2);
                    id(backlight).turn_on().set_transition_length(0).perform();
                    if (!id(visible) || !id(backlight).remote_values.is_on()) std::exit(3);
                    id(backlight).turn_off().set_publish(false).set_save(false).perform();
                    if (!id(visible)) std::exit(4);
                """)},
                {"delay": "500ms"},
                {"lambda": Lambda("""
                    if (id(visible) || !id(backlight).remote_values.is_on()) std::exit(5);
                    id(backlight).turn_on().set_brightness(0.2f).set_publish(false).set_save(false).perform();
                """)},
                {"delay": "500ms"},
                {"lambda": Lambda("std::exit(id(visible) ? 0 : 6);")},
            ]},
        },
        "globals": [{"id": "visible", "type": "bool", "initial_value": "false"}],
        "light": [light],
        "output": [{"platform": "template", "type": "float", "id": "backlight_output",
                    "write_action": [{"lambda": Lambda("(void) state;")}]}],
    }
    path = tmp_path / "binding.yaml"
    path.write_text(yaml_util.dump(config))
    result = subprocess.run([sys.executable, "-m", "esphome", "compile", str(path)],
                            capture_output=True, text=True, timeout=150)
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
    binary, = [file for name in ("program", "firmware.elf") for file in tmp_path.rglob(name)
               if file.is_file() and os.access(file, os.X_OK)]
    subprocess.run([str(binary)], check=True, timeout=10)
