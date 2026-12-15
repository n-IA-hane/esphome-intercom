"""Render native OTA callbacks on LVGL's software renderer without polling the UI."""

import importlib.util
import os
from pathlib import Path
import subprocess

import pytest

from tests.lvgl_host_source import lvgl_source_tag

ROOT = Path(__file__).resolve().parents[1]
pytestmark = [pytest.mark.diagnostic_reference, pytest.mark.integration, pytest.mark.timeout(60)]


@pytest.mark.parametrize("blanking", [False, True])
def test_native_ota_overlay_renders_partial_progress_and_restores_page(tmp_path, blanking):
    source = Path(os.environ["LVGL_HOST_SOURCE"])
    lvgl_source_tag(source)
    config = Path(os.environ["LVGL_HOST_CONFIG"])
    library = Path(os.environ["LVGL_HOST_LIBRARY"])
    # Substitute only the ESPHome owner and font storage. All drawing, events,
    # invalidation, layout, clipping and deletion use the actual LVGL archive.
    components = tmp_path / "esphome/components"
    for component in ("font", "lvgl"):
        (components / component).mkdir(parents=True)
    (components / "font/font.h").write_text("""
#include "lvgl.h"
#include <cassert>
namespace esphome::font {
struct Font { const lv_font_t *get_lv_font() const { return LV_FONT_DEFAULT; } };
}
""")
    (components / "lvgl/lvgl_esphome.h").write_text("""
namespace esphome::lvgl {
struct LvglComponent {
  lv_display_t *display;
  lv_display_t *get_disp() const { return display; }
  bool is_failed() const { return false; }
  bool paused{false};
  bool is_paused() const { return paused; }
  void set_paused(bool value, bool snow) {
    assert(!snow);
    paused = value;
    if (!value) lv_obj_invalidate(lv_display_get_screen_active(display));
  }
};
}
""")
    # Exercise the same external component file lookup and RGB565 encoder as
    # an ESPHome build, without relying on the device YAML's working directory.
    spec = importlib.util.spec_from_file_location("lvgl_ota", ROOT / "esphome/components/lvgl_ota/__init__.py")
    component = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(component)
    for side in (64, 96, 160):
        data = component.encode_icon(side)
        assert len(data) == 2 * side * side
        (tmp_path / f"{side}.rgb565").write_bytes(data)
    binary = tmp_path / "ota"
    subprocess.run([
        "g++", "-std=c++17", "-Wall", "-Wextra", "-Werror",
        *(["-DUSE_LVGL_BACKLIGHT_BLANK"] if blanking else []),
        f'-DLV_CONF_PATH="{config}"', "-DLV_KCONFIG_IGNORE", "-DLV_LVGL_H_INCLUDE_SIMPLE",
        f"-I{source}", f"-I{tmp_path}", f"-I{ROOT / 'esphome/components/lvgl_ota'}",
        str(ROOT / "tests/fixtures/lvgl_ota/runtime.cpp"), str(library), "-lm", "-o", str(binary),
    ], check=True)
    subprocess.run([str(binary)], cwd=tmp_path, check=True, timeout=15)
