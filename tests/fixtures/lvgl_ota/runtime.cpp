#include "lvgl_ota.h"

#include <cassert>
#include <cstring>
#include <limits>
#include <vector>

// The real LVGL flush callback renders strips into an RGB565 panel.
static std::vector<uint16_t> panel;
static unsigned flushed;

static void flush(lv_display_t *display, const lv_area_t *area, uint8_t *data) {
  const int width = lv_display_get_horizontal_resolution(display);
  const int count = lv_area_get_width(area);
  for (int y = area->y1; y <= area->y2; ++y) {
    std::memcpy(&panel[y * width + area->x1], data, 2 * count);
    data += 2 * count;
    flushed += count;
  }
  lv_display_flush_ready(display);
}

static void exercise(int width, int height) {
  auto *display = lv_display_create(width, height);
  lv_display_set_default(display);
  lv_display_set_color_format(display, LV_COLOR_FORMAT_RGB565);
  std::vector<uint16_t> strip(width * 24);
  panel.assign(width * height, 0);
  lv_display_set_buffers(display, strip.data(), nullptr, strip.size() * 2, LV_DISPLAY_RENDER_MODE_PARTIAL);
  lv_display_set_flush_cb(display, flush);
  auto *page = lv_display_get_screen_active(display);
  lv_obj_set_style_bg_color(page, lv_color_hex(0xE02060), 0);
  lv_refr_now(display);
  const auto original = panel;
  esphome::lvgl::LvglComponent owner{display};
  esphome::font::Font font;
  esphome::lvgl_ota::OtaDisplay ota(&owner, &font);
  ota.set_caption_font(&font);
  auto *layer = lv_display_get_layer_sys(display);
  const auto children = lv_obj_get_child_count(layer);
  flushed = 0;
  ota.close();
  ota.progress(20);
  ota.complete();
  assert(flushed == 0);
  ota.begin();
  ota.begin();
  assert(lv_obj_get_child_count(layer) == children + 1);
  assert(page == lv_display_get_screen_active(display) && panel != original);
  const auto zero = panel;
  const int unit = std::min({width, height, 600}) / 20;
  const int bar = (height / 2 + unit * 3 + 2) * width + width / 2;
  assert(zero[bar - 4 * unit] == zero[bar + 4 * unit]);
  flushed = 0;
  ota.progress(50.7f);
  assert(flushed && flushed < panel.size());
  assert(panel[bar - unit] != zero[bar - unit] && panel[bar + unit] == zero[bar + unit]);
  const auto half = panel;
  flushed = 0;
  ota.progress(50.9f);
  ota.progress(49);
  ota.progress(std::numeric_limits<float>::quiet_NaN());
  assert(flushed == 0 && panel == half);
  ota.progress(100);
  const auto unverified = panel;
  ota.complete();
  assert(panel != unverified && panel[bar + 4 * unit] != zero[bar + 4 * unit]);
  ota.close();
  assert(panel == original && page == lv_display_get_screen_active(display));
  assert(lv_obj_get_child_count(layer) == children);
  ota.begin();
  assert(panel == zero);
  ota.close();
  assert(panel == original);
  lv_display_delete(display);
}

int main() {
  lv_init();
  exercise(240, 240);
  exercise(360, 360);
  exercise(1280, 800);
  exercise(800, 1280);
  lv_deinit();
}
