#pragma once

#include "esphome/components/font/font.h"
#include "esphome/components/lvgl/lvgl_esphome.h"

#include <algorithm>
#include <cmath>
#include <cstdio>

namespace esphome::lvgl_ota {

// Native ESPHome OTA runs synchronously on the main loop. Its callbacks
// must refresh the existing display directly; a paused LVGL skips flushes.
class OtaDisplay {
 public:
  OtaDisplay(lvgl::LvglComponent *owner, font::Font *value) : owner_(owner), value_(value) {}
  void set_caption_font(font::Font *caption) { this->caption_ = caption; }

#ifdef USE_LVGL_BACKLIGHT_BLANK
  // The system layer covers the active page and Wi-Fi/HA indicators on
  // the top layer. The same object can show OTA progress while the light is off.
  void set_screen_on(bool on) {
    this->blank_requested_ = !on;
    if (this->percent_ >= 0)
      return;  // A blocking update owns the display until abort or reboot.
    if (!on) {
      if (this->overlay_ == nullptr && this->ensure_overlay_())
        this->blank_();
    } else if (this->overlay_ != nullptr) {
      this->resume_();
      this->remove_overlay_();
    }
  }
#endif

  void begin() {
    if (this->percent_ >= 0 || !this->ensure_overlay_())
      return;
#ifdef USE_LVGL_BACKLIGHT_BLANK
    this->resume_();
#endif
    this->percent_ = 0;
    lv_obj_set_style_bg_color(this->overlay_, lv_color_hex(0x0C1525), 0);
    this->refresh_(true);
  }

  void progress(float received) {
    if (this->percent_ < 0 || !std::isfinite(received))
      return;
    // The last received byte precedes image verification and commit.
    const int next = static_cast<int>(std::clamp(received, 0.0f, 99.0f));
    if (next <= this->percent_)
      return;
    this->percent_ = next;
    this->refresh_(false);
  }

  void complete() {
    if (this->percent_ >= 0 && this->percent_ < 100) {
      this->percent_ = 100;
      this->refresh_(true);
    }
  }

  void close() {
    if (this->percent_ < 0)
      return;
    this->percent_ = -1;
#ifdef USE_LVGL_BACKLIGHT_BLANK
    if (this->blank_requested_) {
      this->blank_();
      return;
    }
#endif
    this->remove_overlay_();
  }

 protected:
  bool ensure_overlay_() {
    auto *display = this->owner_->get_disp();
    if (display == nullptr || this->owner_->is_failed())
      return false;
    if (this->overlay_ != nullptr)
      return true;
    if (this->owner_->is_paused())
      return false;
    auto *layer = lv_display_get_layer_sys(display);
    if (layer == nullptr)
      return false;
    this->overlay_ = lv_obj_create(layer);
    if (this->overlay_ == nullptr)
      return false;
    lv_obj_remove_style_all(this->overlay_);
    lv_obj_set_size(this->overlay_, lv_pct(100), lv_pct(100));
    lv_obj_set_style_bg_opa(this->overlay_, LV_OPA_COVER, 0);
    lv_obj_set_scrollable(this->overlay_, false);
    lv_obj_add_event_cb(this->overlay_, draw_, LV_EVENT_DRAW_MAIN_END, this);
    return true;
  }

#ifdef USE_LVGL_BACKLIGHT_BLANK
  void blank_() {
    lv_obj_set_style_bg_color(this->overlay_, lv_color_black(), 0);
    lv_obj_invalidate(this->overlay_);
    lv_refr_now(this->owner_->get_disp());
    // ESPHome's flush callback drops pixels once paused.
    this->owner_->set_paused(true, false);
  }

  void resume_() {
    if (!this->owner_->is_paused())
      return;
    // A held wake touch must not activate a control underneath the cover.
    for (auto *input = lv_indev_get_next(nullptr); input != nullptr; input = lv_indev_get_next(input)) {
      if (lv_indev_get_display(input) == this->owner_->get_disp() && lv_indev_get_type(input) == LV_INDEV_TYPE_POINTER)
        lv_indev_wait_release(input);
    }
    this->owner_->set_paused(false, false);
  }
#endif

  void remove_overlay_() {
    lv_obj_delete(this->overlay_);
    this->overlay_ = nullptr;
    lv_refr_now(this->owner_->get_disp());
  }

  void refresh_(bool full) {
    auto *display = this->owner_->get_disp();
    const int width = lv_display_get_horizontal_resolution(display);
    const int height = lv_display_get_vertical_resolution(display);
    this->cx_ = width / 2;
    this->cy_ = height / 2;
    this->unit_ = std::min({width, height, 600}) / 20;
    std::snprintf(this->text_, sizeof(this->text_), "%d%%", this->percent_);
    if (full) {
      lv_obj_invalidate(this->overlay_);
    } else {
      const int u = this->unit_;
      const lv_area_t dirty{this->cx_ - 7 * u, this->cy_ - 2 * u, this->cx_ + 7 * u - 1, this->cy_ + 4 * u - 1};
      lv_obj_invalidate_area(this->overlay_, &dirty);
    }
    lv_refr_now(display);
  }

  static void draw_(lv_event_t *event) {
    auto *self = static_cast<OtaDisplay *>(lv_event_get_user_data(event));
    if (self->percent_ < 0)
      return;
    auto *layer = lv_event_get_layer(event);
    const int x = self->cx_, y = self->cy_, u = self->unit_;
    const bool ready = self->percent_ == 100;
    const auto accent = lv_color_hex(ready ? 0x54E6AF : 0x5CDAFF);
    auto rectangle = [&](int left, int top, int width, int height, lv_color_t color) {
      lv_draw_rect_dsc_t dsc;
      lv_draw_rect_dsc_init(&dsc);
      dsc.bg_color = color;
      dsc.radius = LV_RADIUS_CIRCLE;
      const lv_area_t box{left, top, left + width - 1, top + height - 1};
      lv_draw_rect(layer, &dsc, &box);
    };
    auto label = [&](const char *text, int center, const lv_font_t *font, lv_color_t color) {
      lv_draw_label_dsc_t dsc;
      lv_draw_label_dsc_init(&dsc);
      dsc.text = text;
      dsc.font = font;
      dsc.color = color;
      dsc.align = LV_TEXT_ALIGN_CENTER;
      const int top = center - font->line_height / 2;
      const lv_area_t bounds{x - 8 * u, top, x + 8 * u - 1, top + font->line_height - 1};
      lv_draw_label(layer, &dsc, &bounds);
    };
    const int icon_y = y - 5 * u;
    rectangle(x - 2 * u, icon_y - 2 * u, 4 * u, 4 * u, lv_color_hex(0x14384D));
    auto stroke = [&](int ax, int ay, int bx, int by) {
      lv_draw_line_dsc_t dsc;
      lv_draw_line_dsc_init(&dsc);
      dsc.p1.x = x + ax;
      dsc.p1.y = icon_y + ay;
      dsc.p2.x = x + bx;
      dsc.p2.y = icon_y + by;
      dsc.color = accent;
      dsc.width = std::max(2, u / 4);
      dsc.round_start = dsc.round_end = 1;
      lv_draw_line(layer, &dsc);
    };
    if (ready) {
      stroke(-u, 0, -u / 4, u * 3 / 4);
      stroke(-u / 4, u * 3 / 4, u, -u * 3 / 4);
    } else {
      stroke(0, -u, 0, u / 3);
      stroke(-u * 2 / 3, -u / 4, 0, u / 3);
      stroke(u * 2 / 3, -u / 4, 0, u / 3);
      stroke(-u, u, u, u);
    }
    const auto *caption = self->caption_ ? self->caption_->get_lv_font() : LV_FONT_DEFAULT;
    label(ready ? "Restarting" : "Updating", y - 2 * u, caption, lv_color_hex(0xBED1E6));
    label(self->text_, y + u / 2, self->value_->get_lv_font(), lv_color_hex(0xFFFFFF));
    const int width = 12 * u, height = std::max(5, u / 2);
    rectangle(x - width / 2, y + 3 * u, width, height, lv_color_hex(0x263953));
    if (self->percent_ > 0)
      rectangle(x - width / 2, y + 3 * u, width * self->percent_ / 100, height, accent);
    if (!ready)
      label("Keep power on", y + 5 * u, LV_FONT_DEFAULT, lv_color_hex(0x92A9C3));
  }

  lvgl::LvglComponent *owner_;
  font::Font *value_;
  font::Font *caption_{nullptr};
  lv_obj_t *overlay_{nullptr};
  int cx_{}, cy_{}, unit_{}, percent_{-1};
#ifdef USE_LVGL_BACKLIGHT_BLANK
  bool blank_requested_{false};
#endif
  char text_[6]{};
};

}  // namespace esphome::lvgl_ota
