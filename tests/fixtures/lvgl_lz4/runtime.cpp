#include "image.h"
#include "src/image/lv_image_decoder_private.h"

#include <cassert>
#include <cstdio>
#include <cstring>
#include <vector>

int main() {
  lv_init();
  constexpr int WIDTH = 360;
  constexpr int HEIGHT = 360;
  constexpr size_t BYTES = WIDTH * HEIGHT * 2;
  std::vector<uint8_t> expected(BYTES);
  uint32_t length;
  size_t images = 0;
  while (std::fread(&length, sizeof(length), 1, stdin) == 1) {
    std::vector<uint8_t> block(length);
    assert(std::fread(block.data(), 1, block.size(), stdin) == block.size());
    assert(std::fread(expected.data(), 1, BYTES, stdin) == BYTES);
    esphome::lvgl_lz4::StaticImage image(block.data(), length, WIDTH, HEIGHT);
    esphome::image::Image *base = &image;
    assert(base->get_width() == WIDTH && base->get_height() == HEIGHT);
    for (int pass = 0; pass < 2; ++pass) {
      lv_image_decoder_dsc_t decoder{};
      assert(lv_image_decoder_open(&decoder, base->get_lv_image_dsc(), nullptr) == LV_RESULT_OK);
      assert(decoder.decoded && decoder.decoded->header.cf == LV_COLOR_FORMAT_RGB565);
      assert(decoder.decoded->header.stride == WIDTH * 2);
      assert(std::memcmp(decoder.decoded->data, expected.data(), BYTES) == 0);
      lv_image_decoder_close(&decoder);
    }
    ++images;
  }
  assert(images == 10);
  lv_deinit();
}
