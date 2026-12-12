#pragma once

#include "esphome/components/image/image.h"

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
};

}  // namespace esphome::lvgl_lz4
