"""Regression gates for source-faithful LVGL host rendering and owner sync."""
from pathlib import Path
import hashlib
import json
import os
import subprocess
import sys

from esphome import yaml_util
from esphome.components.lvgl.lv_validation import size_validator
from esphome.core import Lambda
from PIL import Image
import pytest

from tests.test_lvgl_settings_composition import expanded_scene
from tools.render_lvgl import find_id, number_owner_traits, yaml_input


ROOT = Path(__file__).resolve().parents[1]
pytestmark = [pytest.mark.architecture, pytest.mark.timeout(600)]


def test_reloading_validated_sizes_does_not_turn_percent_into_pixels():
    source = {"width": 1.0, "height": "LV_SIZE_CONTENT", "x": 0, "bg_opa": 0.0}
    public = yaml_input(source)
    assert public == {"width": "100%", "height": "SIZE_CONTENT", "x": 0, "bg_opa": 0.0}
    assert size_validator(public["width"]) == source["width"]
    assert size_validator(public["height"]) == source["height"]
    assert yaml_input({"width": 1})["width"] == 1


def test_owner_lookup_uses_declaration_instead_of_an_earlier_script_reference():
    reference = {"id": "caller", "then": [{"script.execute": {"id": "draw_display"}}]}
    declaration = {"id": "draw_display", "then": [{"lambda": Lambda("const bool show_status = true;")}]}
    assert find_id({"script": [reference, declaration]}, "script", "draw_display") is declaration
    assert find_id({"script": [reference]}, "script", "draw_display") is None


def test_host_number_traits_follow_validated_producers_instead_of_slider_placeholders():
    config = {"number": [
        {"platform": "esp_audio_stack", "master_volume": {"id": "master", "unit_of_measurement": "%"}},
        {"platform": "esp_audio_stack", "_hardware_gain_es8311": True,
         "input_pga": {"id": "es8311", "unit_of_measurement": "dB"}},
        {"platform": "esp_audio_stack", "_hardware_gain_es8311": False,
         "reference_pga": {"id": "es7210", "unit_of_measurement": "dB"}},
        {"platform": "esp_audio_stack", "mic_gain": {"id": "post", "min_value": -12, "max_value": 24}},
        {"platform": "template", "id": "custom", "min_value": 2, "max_value": 5, "step": 0.25},
    ], "lvgl": {"widgets": [{"slider": {"min_value": 0, "max_value": 1}}]}}
    expected = {"master": (0, 100, 5), "es8311": (0, 36, 6), "es7210": (0, 37.5, 0.5),
                "post": (-12, 24, 1), "custom": (2, 5, 0.25)}
    for owner, traits in expected.items():
        actual = number_owner_traits(config, owner)
        assert tuple(actual[key] for key in ("min_value", "max_value", "step")) == traits
    assert number_owner_traits(config, "master")["unit_of_measurement"] == "%"
    assert number_owner_traits(config, "es8311")["unit_of_measurement"] == "dB"
    config["number"].append({"platform": "unknown", "id": "unsupported"})
    with pytest.raises(ValueError, match="Unknown production Number traits"):
        number_owner_traits(config, "unsupported")


@pytest.mark.parametrize("scene,width,height", [
    ("spot240", 240, 240), ("box360-aec", 360, 360), ("p4-landscape", 1280, 800),
])
def test_production_page_runs_real_lvgl_owner_sync_and_snapshot(tmp_path, scene, width, height):
    document = expanded_scene(scene, "full")
    source = tmp_path / "expanded.yaml"
    source.write_text(yaml_util.dump(document))
    (tmp_path / "secrets.yaml").write_text("wifi_ssid: fixture-network\nwifi_password: fixture-password\n")
    output = tmp_path / "render"
    round_display = width == height
    page_id = "settings_continuous_page" if round_display else "settings_p4_page"
    command = [sys.executable, str(ROOT / "tools/render_lvgl.py"), "--input", str(source),
               "--page", page_id, "--width", str(width), "--height", str(height),
               "--output", str(output), "--build-parent",
               str(Path(os.environ["LVGL_HOST_BUILD_ROOT"]) / str(width))
               if "LVGL_HOST_BUILD_ROOT" in os.environ else str(tmp_path / "host-cache")]
    if round_display:
        command.extend(["--round", "--pointer"])
    result = subprocess.run(command, capture_output=True, text=True, timeout=480)
    diagnostics = "\n".join(path.read_text(errors="replace")[-5000:]
                            for path in (output / "compile.log", output / "run.log") if path.exists())
    assert result.returncode == 0, result.stdout + result.stderr + diagnostics
    report = json.loads((output / "RESULTS.json").read_text())
    log = (output / "run.log").read_text()
    groups = ("audio", "voice", "voip", "accounts", "sendspin", "power")
    positions = ("top", *groups, "single", "mid", "end")
    assert {Path(path).stem for path in report["snapshots"]} == set(positions)
    assert "UI_OPTIONS group=initial expanded=0 exclusive=pass writes=0" in log
    assert "UI_OPTIONS group=audio expanded=0 exclusive=pass writes=0" in log
    for group in groups:
        assert f"UI_OPTIONS group={group} expanded=1 exclusive=pass writes=0" in log
    assert "UI_OPTIONS account_callback=pass lines=4 transitions=pass literal_hash=pass clear=pass restore=pass" in log
    assert "UI_OPTIONS selection=pass stale_press=pass swipe=pass writes=3" in log
    assert "UI_OPTIONS flow_header=pass scrollbar_auto=pass" in log
    assert "UI_PROBE owner_sync=pass user_write=pass drag=pass reject=pass" in log
    frames = set()
    for position in positions:
        with Image.open(output / (position + ".png")) as image:
            assert image.size == (width, height)
            frames.add(hashlib.sha256(image.tobytes()).digest())
            if position in ("accounts", "single"):
                colors = [rgb for _, rgb in image.getcolors(width * height)]
                # RGB565 quantization can move a channel by up to seven levels.
                def visible(expected):
                    return any(all(abs(a - b) <= 7 for a, b in zip(rgb, expected)) for rgb in colors)
                assert visible((0x72, 0xE6, 0xA3))
                assert visible((0xFF, 0xAE, 0x7A)) == (position == "accounts")
            # The P4 uses a monochrome font. The collapsed list can have
            # very few colors, but the labels must contrast with the page.
            if round_display:
                assert len(image.getcolors(width * height) or []) > 8
            else:
                low, high = image.convert("L").getextrema()
                assert high - low > 128
    assert len(frames) == len(positions), "A tap or scroll left a stale frame"
    if not round_display:
        return
    assert "UI_PROBE hidden_deferred=pass screen_loaded=pass scroll_deferred=pass scroll_end=pass writes=0" in log
    assert "UI_PROBE overlay_restore=pass" in log
    assert "UI_POINTER source_dialer_gestures=pass suppressed_commands=pass positive_digit_tap=pass" in log
    assert "UI_BOOT registry=1 first_valid=1" in log
    assert "UI_POINTER ordered_navigation=pass bounded_ends=pass real_registry=pass" in log
    assert "UI_POINTER options_body_scroll=pass navigation_suppressed=pass" in log
    assert "UI_POINTER in_call_gesture=pass hangup_suppressed=pass positive_hangup_tap=pass" in log
    for name in ("master", "playback", "mic"):
        assert f"UI_POINTER slider={name} knob=pass extension=pass track_rejected=pass" in log
    assert "UI_POINTER passive_row_child_switch=pass writes=1" in log
    assert "id: ui_mic_vol_slider" not in (output / "host.yaml").read_text()
    if scene == "spot240":
        assert "UI_POINTER keypad_button=pass contacts_button=pass swipe_skips_keypad=pass" in log
        assert "UI_POINTER connected_keypad=pass dtmf=pass swipe_returns_to_call=pass" in log
        assert "UI_POINTER microphone_owner=microphone_pga minimum=0 maximum=36" in log
        for value in (24, 36):
            assert f"UI_POINTER mic_value={value} knob=pass extended_topmost=pass no_switch_overlap=pass" in log
        assert "UI_POINTER microphone_caption=Microphone gain (pre-AFE): 36 dB" in log
    else:
        assert "UI_POINTER microphone_owner=microphone_pga minimum=0 maximum=37.5" in log
        for value in (24, 37.5):
            assert f"UI_POINTER mic_value={value} knob=pass extended_topmost=pass no_switch_overlap=pass" in log
        assert "UI_POINTER microphone_caption=Microphone input gain: 37.5 dB" in log
    assert report["production_overlay_policy_sha256"]
    assert report["production_page_selector_sha256"]
    assert report["production_settings_registry_boot_sha256"]
