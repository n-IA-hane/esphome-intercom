#include "lvgl_ota.h"

#include <cassert>
#include <cstring>
#include <fstream>
#include <limits>
#include <string>
#include <vector>

// The real LVGL flush callback renders strips into an RGB565 panel.
static std::vector<uint16_t> panel;
static unsigned flushed;
static int first_row;

static void flush(lv_display_t *display, const lv_area_t *area, uint8_t *data) {
  auto *owner = static_cast<esphome::lvgl::LvglComponent *>(lv_display_get_user_data(display));
  if (owner && owner->is_paused()) {
    lv_display_flush_ready(display);
    return;
  }
  const int width = lv_display_get_horizontal_resolution(display);
  first_row = std::min(first_row, static_cast<int>(area->y1));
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
  lv_display_set_user_data(display, &owner);
  esphome::font::Font font;
  const int side = width == 240 ? 64 : width == 360 ? 96 : 160;
  std::vector<uint16_t> icon(side * side);
  std::ifstream input(std::to_string(side) + ".rgb565", std::ios::binary);
  assert(input.read(reinterpret_cast<char *>(icon.data()), 2 * side * side));
  esphome::lvgl_ota::OtaDisplay ota(&owner, &font, reinterpret_cast<const uint8_t *>(icon.data()), side);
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
  const int left = width / 2 - side / 2;
  const int top = height / 2 - 9 * unit;
  assert(top + side <= height / 2 - 2 * unit - font.get_lv_font()->line_height / 2);
  if (width == height) {
    // The top corners are furthest away from the round panel center.
    assert((side / 2) * (side / 2) + (9 * unit) * (9 * unit) < (width / 2) * (width / 2));
  }
  assert(std::count(icon.begin(), icon.end(), zero.front()) < side * side / 2);
  for (int row = 0; row < side; ++row)
    assert(std::equal(icon.begin() + row * side, icon.begin() + (row + 1) * side,
                      zero.begin() + (top + row) * width + left));
  const int bar = (height / 2 + unit * 3 + 2) * width + width / 2;
  assert(zero[bar - 4 * unit] == zero[bar + 4 * unit]);
  flushed = 0;
  first_row = height;
  ota.progress(50.7f);
  assert(first_row >= top + side);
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
#ifdef USE_LVGL_BACKLIGHT_BLANK
  if (width == 360 && height == 360) {
    auto *top = lv_display_get_layer_top(display);
    // Stand-ins for the Wi-Fi and Home Assistant indicators above the page.
    auto indicator = [&](int x) {
      auto *icon = lv_obj_create(top);
      lv_obj_remove_style_all(icon);
      lv_obj_set_size(icon, 22, 16);
      lv_obj_set_pos(icon, x, 40);
      lv_obj_set_style_bg_color(icon, lv_color_white(), 0);
      lv_obj_set_style_bg_opa(icon, LV_OPA_COVER, 0);
      return icon;
    };
    auto *wifi = indicator(135);
    auto *ha = indicator(195);
    lv_refr_now(display);
    const int wifi_pixel = 45 * width + 140, ha_pixel = 45 * width + 200;
    assert(panel[wifi_pixel] == 0xffff && panel[ha_pixel] == 0xffff);
    const auto black = [] { return std::all_of(panel.begin(), panel.end(), [](auto pixel) { return pixel == 0; }); };
    ota.set_screen_on(false);
    assert(owner.is_paused() && black());
    assert(lv_obj_get_child_count(layer) == children + 1);
    flushed = 0;
    ota.set_screen_on(false);
    ota.progress(20);
    ota.complete();
    assert(flushed == 0 && black());
    lv_obj_set_style_bg_color(page, lv_color_hex(0x24C060), 0);
    lv_obj_set_hidden(wifi, true);
    lv_obj_set_style_bg_color(ha, lv_color_hex(0x0000ff), 0);
    ota.begin();
    assert(!owner.is_paused() && !black() && lv_obj_get_child_count(layer) == children + 1);
    ota.progress(50);
    assert(panel == half);
    ota.close();  // Interrupted update must restore the off state.
    assert(owner.is_paused() && black());
    ota.set_screen_on(true);
    assert(!owner.is_paused() && page == lv_display_get_screen_active(display));
    assert(panel[wifi_pixel] == panel[0] && panel[0] != original[0] && panel[ha_pixel] == 0x001f);
    assert(lv_obj_get_child_count(layer) == children);
    const auto refreshed = panel;
    ota.set_screen_on(false);
    ota.begin();
    ota.set_screen_on(true);
    ota.complete();
    assert(!owner.is_paused() && panel != refreshed);
    ota.close();
    assert(panel == refreshed && !owner.is_paused());
    // Releasing a held touch must not activate a control under the blank layer.
    static bool pressed = false;
    static unsigned clicks = 0;
    auto *button = lv_obj_create(page);
    lv_obj_set_size(button, 100, 100);
    lv_obj_center(button);
    lv_obj_add_event_cb(button, [](lv_event_t *) { ++clicks; }, LV_EVENT_CLICKED, nullptr);
    auto *input = lv_indev_create();
    lv_indev_set_type(input, LV_INDEV_TYPE_POINTER);
    lv_indev_set_display(input, display);
    lv_indev_set_read_cb(input, [](lv_indev_t *, lv_indev_data_t *data) {
      data->point = {180, 180};
      data->state = pressed ? LV_INDEV_STATE_PRESSED : LV_INDEV_STATE_RELEASED;
    });
    ota.set_screen_on(false);
    pressed = true;
    ota.set_screen_on(true);
    lv_indev_read(input);
    pressed = false;
    lv_indev_read(input);
    assert(clicks == 0);
    pressed = true;
    lv_indev_read(input);
    pressed = false;
    lv_indev_read(input);
    assert(clicks == 1);
    lv_indev_delete(input);
  }
#endif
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
