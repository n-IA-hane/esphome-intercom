#include "image.h"
#include "src/lvgl_private.h"

#include <cstdlib>

#include <cassert>
#include <cstdio>
#include <cstring>
#include <vector>

static unsigned allocations, releases, flushes;
static const uint8_t *pixels;

static void check_refresh(esphome::image::Image *image, const uint8_t *raw, bool existing_cache) {
  constexpr size_t bytes = 360 * 360 * 2;
  auto *display = lv_display_create(360, 360);
  lv_display_set_color_format(display, LV_COLOR_FORMAT_RGB565);
  alignas(32) static uint8_t buffer[bytes / 2];
  lv_display_set_buffers(display, buffer, nullptr, sizeof(buffer), LV_DISPLAY_RENDER_MODE_PARTIAL);
  pixels = raw;
  lv_display_set_flush_cb(display, [](lv_display_t *d, const lv_area_t *area, uint8_t *data) {
    ++flushes;
    assert(lv_area_get_width(area) == 360);
    assert(std::memcmp(data, pixels + area->y1 * 720, lv_area_get_size(area) * 2) == 0);
    lv_display_flush_ready(d);
  });
  auto *handlers = lv_draw_buf_get_image_handlers();
  handlers->buf_malloc_cb = [](size_t size, lv_color_format_t) {
    ++allocations;
    return std::aligned_alloc(32, (size + 31) & ~size_t(31));
  };
  handlers->buf_free_cb = [](void *ptr) {
    ++releases;
    std::free(ptr);
  };
  if (existing_cache) lv_image_cache_resize(bytes * 2, false);
  auto *widget = lv_image_create(lv_screen_active());
  lv_image_set_src(widget, image->get_lv_image_dsc());
  image->add_lvgl_widget(widget);
  image->add_lvgl_widget(widget);
  auto *cache = LV_GLOBAL_DEFAULT()->img_cache;
  assert(lv_cache_get_max_size(cache, nullptr) == (existing_cache ? 2 * bytes : bytes));
  for (unsigned pass = 1; pass <= 3; ++pass) {
    lv_obj_invalidate(lv_screen_active());
    lv_refr_now(display);
    assert(flushes == 2 * pass);
    assert(allocations == (existing_cache ? 1 : pass));
    assert(releases == (existing_cache ? 0 : pass));
    assert(lv_cache_get_size(cache, nullptr) == (existing_cache ? bytes : 0));
  }
  if (existing_cache) lv_image_cache_drop(image->get_lv_image_dsc());
  assert(allocations == releases);
  lv_display_delete(display);
}

int main(int argc, char **) {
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
    if (++images == 10) check_refresh(base, expected.data(), argc > 1);
  }
  assert(images == 10);
  lv_deinit();
}
