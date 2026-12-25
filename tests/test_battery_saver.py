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
def test_screen_timers_are_independent_of_battery_telemetry(tmp_path, profile, enabled):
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
    assert not controls
    boot = yaml_util.dump(data["esphome"].get("on_boot", []))
    assert "-DUSE_LVGL_BACKLIGHT_BLANK" in data["esphome"].get("build_flags", [])
    avatar = "lvgl_media" in data
    assert boot.count("add_target_state_reached_callback") == 1 + int(avatar)
    light = next(str(row["id"]) for row in data["light"] if str(row["id"]) in ("backlight", "display_backlight"))
    assert f"id({light}).add_target_state_reached_callback(sync);" in boot
    assert f"id(ota_display).set_screen_on(id({light}).current_values.is_on());" in boot
    assert ("id(sync_avatar).execute();" in boot) == avatar
    assert "resume_on_input: false" in yaml_util.dump(data["lvgl"])
    timeout, = [row for row in data["number"] if str(row.get("id")) == "screen_timeout"]
    assert timeout["initial_value"] == timeout["min_value"] == 0
    assert timeout["restore_value"] and timeout["step"] == 1
    assert "add_on_idle_callback" in boot
    assert "screen_activity" in yaml_util.dump(data["touchscreen"])
    numbers = {str(row["id"]): row for row in data["number"] if "id" in row}
    dim = numbers["screen_dim_after"]
    assert dim["initial_value"] == dim["min_value"] == 0
    assert dim["restore_value"] and dim["step"] == 1
    reduction = numbers["screen_dim_percent"]
    assert reduction["restore_value"] and reduction["initial_value"] == 50
    assert reduction["min_value"] == 1 and reduction["max_value"] == 99
    assert "screen_wake" in yaml_util.dump(data["touchscreen"])
    assert "battery_threshold" not in numbers
    gauge = "waveshare-p4" not in profile and "box-voip-only-afe" not in profile
    sensor_ids = {str(row.get("id")) for row in data.get("sensor", [])}
    assert ("battery_voltage" in sensor_ids) == (enabled and gauge)
    assert ("battery_percentage" in sensor_ids) == (enabled and gauge)
    assert "Battery saver" not in yaml_util.dump(data["lvgl"])
