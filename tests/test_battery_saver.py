"""Exercise the feature boundary in the actual panel templates."""
from pathlib import Path
import subprocess
import sys

from esphome import yaml_util
import pytest

from tests.test_package_composition import ROOT, device_config

PANELS = sorted(
    str(path.relative_to(ROOT)) for path in (ROOT / "yamls").rglob("*.yaml")
    if path.name.startswith(("waveshare-p4-", "waveshare-s3-touch-lcd-", "spotpear-ball-v2-"))
    and "display" in yaml_util.load_yaml(path).get("substitutions", {}).get("firmware_features", [])
)


@pytest.mark.architecture
@pytest.mark.timeout(180)
@pytest.mark.parametrize("profile", PANELS, ids=lambda item: Path(item).stem)
@pytest.mark.parametrize("enabled", [True, False], ids=["battery", "fixed"])
def test_battery_saver_is_optional_on_each_panel(tmp_path, profile, enabled):
    features = list(yaml_util.load_yaml(ROOT / profile)["substitutions"]["firmware_features"])
    assert features.count("battery_saver") == 1
    if not enabled:
        features.remove("battery_saver")
    config = device_config(tmp_path, features, profile)
    result = subprocess.run([sys.executable, "-m", "esphome", "config", "--no-defaults", str(config)],
                            capture_output=True, text=True, timeout=150)
    assert result.returncode == 0, (result.stdout + result.stderr)[-2400:]
    assert "Could not resolve substitution" not in result.stderr, result.stderr[:1300]
    expanded = tmp_path / "resolved.yaml"
    expanded.write_text(result.stdout)
    data = yaml_util.load_yaml(expanded)
    controls = [row for row in data.get("switch", []) if str(row.get("id")) == "battery_saver"]
    assert len(controls) == int(enabled)
    boot = yaml_util.dump(data["esphome"].get("on_boot", []))
    box_v2 = "waveshare-s3-touch-lcd-1.85c-box-v2-" in profile
    assert ("-DUSE_LVGL_BACKLIGHT_BLANK" in data["esphome"].get("build_flags", [])) == box_v2
    # The V2 blanking callback and avatar playback both follow backlight transitions.
    avatar = "lvgl_media" in data
    assert boot.count("add_target_state_reached_callback") == int(box_v2) + int(avatar)
    assert ("id(backlight).add_target_state_reached_callback(sync);" in boot) == box_v2
    assert ("id(ota_display).set_screen_on(id(backlight).current_values.is_on());" in boot) == box_v2
    assert ("id(sync_avatar).execute();" in boot) == avatar
    if box_v2:
        assert "id(backlight).current_values.is_on()" in boot
        assert "resume_on_input: false" in yaml_util.dump(data["lvgl"])
    if enabled:
        assert str(controls[0]["restore_mode"]) == "RESTORE_DEFAULT_ON"
        assert controls[0]["optimistic"]
        assert "id(battery_saver).add_on_state_callback" in boot
        assert "apply_battery_saver" in boot
    timers = {str(row.get("id")) for row in data.get("script", [])}
    assert ("backlight_timer" in timers) == enabled
    assert ("apply_battery_saver" in timers) == enabled
    gauge = "waveshare-p4" not in profile and "box-voip-only-afe" not in profile
    sensor_ids = {str(row.get("id")) for row in data.get("sensor", [])}
    assert ("battery_voltage" in sensor_ids) == (enabled and gauge)
    assert ("battery_percentage" in sensor_ids) == (enabled and gauge)
    assert ("Battery saver" in yaml_util.dump(data["lvgl"])) == enabled
