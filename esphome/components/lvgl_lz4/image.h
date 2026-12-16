// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

#pragma once

#include "esphome/components/image/image.h"

// LVGL 9.6.0 exposes its image cache only through this internal header.
// Other versions and applications with a configured cache keep their own policy.
#if defined(USE_LVGL_IMAGE) && LVGL_VERSION_MAJOR == 9 && LVGL_VERSION_MINOR == 6 && LVGL_VERSION_PATCH == 0 && \
    LV_CACHE_DEF_SIZE == 0 && __has_include("src/misc/cache/instance/lv_image_cache.h")
#include "src/misc/cache/instance/lv_image_cache.h"
#define ESPHOME_LVGL_LZ4_REFRESH_CACHE
#endif

namespace esphome::lvgl_lz4 {

static_assert(LV_USE_LZ4 && LV_USE_LZ4_INTERNAL && LV_BIN_DECODER_RAM_LOAD);
static_assert(LV_IMAGE_COMPRESS_LZ4 == 2);

// An LVGL source only. Keep the base pixel plane empty so direct display
// helpers never interpret compressed bytes as an addressable RGB565 raster.
class StaticImage final : public image::Image {
 public:
  StaticImage(const uint8_t *payload, uint32_t length, uint16_t width, uint16_t height)
      : Image(nullptr, 0, 0, image::IMAGE_TYPE_RGB565, image::TRANSPARENCY_OPAQUE) {
    this->dsc_.header.magic = LV_IMAGE_HEADER_MAGIC;
    this->dsc_.header.cf = LV_COLOR_FORMAT_RGB565;
    this->dsc_.header.flags = LV_IMAGE_FLAGS_COMPRESSED;
    this->dsc_.header.w = width;
    this->dsc_.header.h = height;
    this->dsc_.header.stride = width * 2;
    this->dsc_.data_size = length;
    this->dsc_.data = payload;
  }

  int get_width() const override { return this->dsc_.header.w; }
  int get_height() const override { return this->dsc_.header.h; }
  lv_image_dsc_t *get_lv_image_dsc() override { return &this->dsc_; }

#ifdef ESPHOME_LVGL_LZ4_REFRESH_CACHE
  void add_lvgl_widget(lv_obj_t *widget) override {
    if (this->registered_ || this->get_width() != 360 || this->get_height() != 360) return;
    auto *display = lv_obj_get_display(widget);
    if (display == nullptr) return;
    if (owner_ == nullptr) {
      // An existing runtime owner takes precedence, including on other displays.
      if (lv_image_cache_is_enabled()) return;
      owner_ = display;
      lv_image_cache_resize(360U * 360U * 2U, false);
    }
    if (display != owner_) return;
    // ESPHome's statically generated images and display live for the boot.
    // Only invalidate our exact source once all partial draw buffers are done.
    // Resizing to zero can spin forever on a referenced LVGL 9.6 cache entry.
    this->registered_ = lv_display_add_event_cb(display, release_, LV_EVENT_REFR_READY, &this->dsc_) != nullptr;
  }

 private:
  static void release_(lv_event_t *event) { lv_image_cache_drop(lv_event_get_user_data(event)); }
  inline static lv_display_t *owner_{nullptr};
  bool registered_{false};
#endif
};

}  // namespace esphome::lvgl_lz4

#undef ESPHOME_LVGL_LZ4_REFRESH_CACHE
