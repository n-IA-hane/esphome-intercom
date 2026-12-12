#pragma once
#include "lvgl.h"
#define USE_LVGL_IMAGE

// The ESPHome image boundary only. All descriptor types and decoding come from LVGL.
namespace esphome::image {
enum ImageType { IMAGE_TYPE_RGB565 };
enum Transparency { TRANSPARENCY_OPAQUE };
class Image {
 public:
  Image(const uint8_t *, int, int, ImageType, Transparency) {}
  virtual void add_lvgl_widget(lv_obj_t *) {}
  virtual int get_width() const = 0;
  virtual int get_height() const = 0;
  virtual lv_image_dsc_t *get_lv_image_dsc() = 0;

 protected:
  lv_image_dsc_t dsc_{};
};
}  // namespace esphome::image
