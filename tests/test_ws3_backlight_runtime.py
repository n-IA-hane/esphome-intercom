"""Run the V2 board's binding on the actual ESPHome host light and scheduler."""

import os
from pathlib import Path
import subprocess
import sys

import pytest
from esphome import yaml_util
from esphome.components.substitutions import do_substitution_pass
from esphome.core import Lambda

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.timeout(180)
def test_manual_and_unpublished_targets_drive_the_same_display(tmp_path):
    board = yaml_util.load_yaml(ROOT / "packages/board/waveshare_s3_box_v2_display.yaml")
    screen = yaml_util.load_yaml(ROOT / "packages/features/presentation/screen_timeout.yaml")
    # Inject LVGL input times and observe visibility. The real system layer
    # and touch suppression have their own LVGL pixel test.
    (tmp_path / "panel.h").write_text("""
        #pragma once
        struct Panel {
          bool visible{true};
          bool calling{false};
          bool listening{false};
          int resets{0};
          void (*idle)(uint32_t){nullptr};
          void add_on_idle_callback(void (*fn)(uint32_t)) { idle = fn; }
          Panel *get_disp() { return this; }
          bool is_paused() const { return !visible; }
          bool is_active() const { return calling; }
          bool is_running() const { return listening; }
          void set_screen_on(bool on) { visible = on; }
        };
        inline Panel test_panel;
        inline void lv_display_trigger_activity(Panel *p) { ++p->resets; }
    """)

    def observe(action):
        source = str(action["lambda"])
        for owner in ("ota_display", "phone", "va", "screen_lvgl"):
            source = source.replace(f"id({owner})", "test_panel")
        return {"lambda": Lambda(source)}

    # Expand the production feature expressions before substituting observers.
    screen.pop("packages")
    screen = do_substitution_pass(screen, {
        "_screen_light": "backlight", "_fw_voip": True, "_fw_voice": True,
    })
    boot = screen["esphome"]["on_boot"][0]
    for script in screen["script"]:
        script["then"] = [observe(action) for action in script["then"]]
    light = board["light"][0]
    config = {
        "host": {},
        "esphome": {
            "name": "backlight-target-test",
            "includes": ["<cstdlib>", "panel.h"],
            "build_path": str(tmp_path / "build"),
            "on_boot": {"priority": boot["priority"], "then": [
                *[observe(action) for action in boot["then"]],
                {"delay": "500ms"},
                {"lambda": Lambda("""
                    if (!test_panel.visible) std::exit(1);
                    id(backlight).turn_off().set_transition_length(0).perform();
                    if (test_panel.visible || id(backlight).remote_values.is_on()) std::exit(2);
                    id(backlight).turn_on().set_transition_length(0).perform();
                    if (!test_panel.visible || !id(backlight).remote_values.is_on()) std::exit(3);
                    id(backlight).turn_off().set_publish(false).set_save(false).perform();
                    if (!test_panel.visible) std::exit(4);
                """)},
                {"delay": "500ms"},
                {"lambda": Lambda("""
                    if (test_panel.visible || !id(backlight).remote_values.is_on()) std::exit(5);
                    id(backlight).turn_on().set_brightness(0.2f).set_publish(false).set_save(false).perform();
                """)},
                {"delay": "500ms"},
                {"lambda": Lambda("""
                    auto &panel = test_panel;
                    if (!panel.visible) std::exit(6);
                    panel.idle(3600000);
                    if (!panel.visible) std::exit(7);
                    id(backlight).turn_on().set_brightness(0.45f).set_transition_length(0).perform();
                    id(screen_timeout).publish_state(3);
                    panel.calling = true;
                    panel.idle(5000);
                    panel.calling = false;
                    panel.listening = true;
                    panel.idle(5000);
                    panel.listening = false;
                    panel.idle(2999);
                    if (!panel.visible || panel.resets < 3) std::exit(8);
                    panel.idle(3000);
                    if (panel.visible || !id(backlight).remote_values.is_on()) std::exit(9);
                    id(screen_activity).execute();
                    if (!panel.visible || id(backlight).current_values.get_brightness() != 0.45f) std::exit(10);
                    panel.idle(3000);
                    id(screen_timeout).publish_state(0);
                    panel.idle(3600000);
                    if (!panel.visible) std::exit(11);
                    id(backlight).turn_on().set_brightness(0.8f).set_transition_length(0).perform();
                    id(screen_dim_after).publish_state(2);
                    id(screen_dim_percent).publish_state(30);
                    panel.idle(1999);
                    if (id(backlight).current_values.get_brightness() != 0.8f) std::exit(12);
                    panel.idle(2000);
                    panel.idle(3600000);
                    if (!panel.visible || std::abs(id(backlight).current_values.get_brightness() - 0.56f) > 1e-5f ||
                        id(backlight).remote_values.get_brightness() != 0.8f) std::exit(13);
                    id(screen_activity).execute();
                    if (id(backlight).current_values.get_brightness() != 0.8f) std::exit(14);
                    id(screen_dim_percent).publish_state(99);
                    panel.idle(2000);
                    float pwm;
                    id(backlight).current_values_as_brightness(&pwm);
                    if (pwm <= 0.0f || pwm > 0.01f) std::exit(19);
                    id(screen_timeout).publish_state(3);
                    panel.idle(2000);
                    panel.idle(3000);
                    if (panel.visible) std::exit(15);
                    id(screen_wake).execute();
                    if (!panel.visible || id(backlight).current_values.get_brightness() != 0.8f) std::exit(16);
                    id(backlight).turn_off().set_transition_length(0).perform();
                    id(screen_dim_after).publish_state(0);
                    id(screen_activity).execute();
                    if (panel.visible) std::exit(17);
                    id(screen_wake).execute();
                    std::exit(panel.visible && id(backlight).remote_values.is_on() ? 0 : 18);
                """)},
            ]},
        },
        "globals": [{"id": "g_va_state", "type": "int"},
                    {"id": "g_ota_in_progress", "type": "bool"}],
        "number": screen["number"],
        "script": screen["script"],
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
