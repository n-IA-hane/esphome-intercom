#ifdef USE_HOST
#include "esphome/components/mipi_dsi/mipi_dsi.h"
#include "esphome/core/hal.h"
#include "mipi_test_sdk.h"
#include <array>
#include <atomic>
#include <future>
#include <gtest/gtest.h>
#include <limits>
namespace esphome::mipi_dsi::testing {
struct OwnedRig {
  MipiDsi *driver;
  TestDpiPanel *panel;
};
OwnedRig new_owned(bool synced = false) {
  auto *driver = new MipiDsi(8, 4, display::COLOR_BITNESS_565, 16);
  driver->set_auto_clear(false);
  driver->set_writer([](display::Display &) {});
  if (synced)
    driver->enable_frame_sync();
  driver->setup();
  return {driver, mipi_test_sdk::last_panel};
}
ppa_srm_oper_config_t request(const uint16_t *pixels, unsigned width = 3,
                              unsigned height = 2, float scale = 1) {
  ppa_srm_oper_config_t c{};
  c.in.buffer = pixels;
  c.in.pic_w = c.in.block_w = width;
  c.in.pic_h = c.in.block_h = height;
  c.in.srm_cm = PPA_SRM_COLOR_MODE_RGB565;
  c.rotation_angle = PPA_SRM_ROTATION_ANGLE_0;
  c.scale_x = c.scale_y = scale;
  // Caller outputs cannot redirect the driver-owned destination.
  c.out.buffer = reinterpret_cast<void *>(1);
  c.out.buffer_size = 1;
  return c;
}
class MipiOwned : public ::testing::Test {
protected:
  static void SetUpTestSuite() { arch_init(); }
  void SetUp() override { mipi_test_sdk::reset_calls(); }
};
class MipiOwnedRotation
    : public MipiOwned,
      public ::testing::WithParamInterface<display::DisplayRotation> {};
TEST_P(MipiOwnedRotation, LogicalOnePassMatchesThePublicScalarDisplay) {
  auto actual = new_owned(), expected = new_owned();
  actual.driver->set_rotation(GetParam());
  expected.driver->set_rotation(GetParam());
  const uint16_t pixels[]{0xf800, 0x07e0, 0x001f, 0xffff, 0, 0xf81f};
  auto c = request(pixels);
  mipi_test_sdk::reset_calls();
  ASSERT_TRUE(actual.driver->supports_rgb565_transform());
  ASSERT_TRUE(
      actual.driver->draw_rgb565_transformed(c, sizeof(pixels), 1, 1, 3, 2));
  ASSERT_EQ(mipi_test_sdk::ppa_calls, 1u);
  ASSERT_EQ(mipi_test_sdk::draw_calls, 1u);
  EXPECT_EQ(mipi_test_sdk::no_copy_calls, 1u);
  EXPECT_TRUE(mipi_test_sdk::observed.owner_output);
  EXPECT_EQ(mipi_test_sdk::observed.mode, PPA_TRANS_MODE_BLOCKING);
  EXPECT_EQ(c.rotation_angle, PPA_SRM_ROTATION_ANGLE_0);
  EXPECT_EQ(c.out.buffer, reinterpret_cast<void *>(1));
  const Color colors[]{Color(255, 0, 0), Color(0, 255, 0),
                       Color(0, 0, 255), Color(255, 255, 255),
                       Color(0, 0, 0),   Color(255, 0, 255)};
  for (int y = 0; y < 2; y++)
    for (int x = 0; x < 3; x++)
      expected.driver->draw_pixel_at(1 + x, 1 + y, colors[y * 3 + x]);
  expected.driver->update();
  EXPECT_EQ(actual.panel->memory, expected.panel->memory);
}
INSTANTIATE_TEST_SUITE_P(
    OwnerRotation, MipiOwnedRotation,
    ::testing::Values(display::DISPLAY_ROTATION_0_DEGREES,
                      display::DISPLAY_ROTATION_90_DEGREES,
                      display::DISPLAY_ROTATION_180_DEGREES,
                      display::DISPLAY_ROTATION_270_DEGREES));
TEST_F(MipiOwned, GenericYuvInputStaysOnePassAndUsesItsActualByteDepth) {
  auto rig = new_owned();
  std::array<uint8_t, 24> pixels{};
  auto c = request(nullptr, 4, 4);
  c.in.buffer = pixels.data();
  c.in.srm_cm = PPA_SRM_COLOR_MODE_YUV420;
  mipi_test_sdk::reset_calls();
  EXPECT_FALSE(rig.driver->draw_rgb565_transformed(c, 23, 0, 0, 4, 4));
  EXPECT_EQ(mipi_test_sdk::ppa_calls, 0u);
  ASSERT_TRUE(
      rig.driver->draw_rgb565_transformed(c, pixels.size(), 0, 0, 4, 4));
  EXPECT_EQ(mipi_test_sdk::ppa_calls, 1u);
  EXPECT_EQ(mipi_test_sdk::draw_calls, 1u);
  EXPECT_EQ(mipi_test_sdk::observed.input_cm, PPA_SRM_COLOR_MODE_YUV420);
  EXPECT_EQ(mipi_test_sdk::observed.output_cm, PPA_SRM_COLOR_MODE_RGB565);
}
TEST_F(MipiOwned, InvalidRequestsCannotMutateOrRotateTwice) {
  auto rig = new_owned();
  uint16_t pixels[6]{};
  auto c = request(pixels);
  mipi_test_sdk::reset_calls();
  const auto before = rig.panel->memory;
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels) - 1, 0, 0, 3, 2));
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), -1, 0, 3, 2));
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 7, 0, 3, 2));
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 4, 2));
  c.rotation_angle = PPA_SRM_ROTATION_ANGLE_90;
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3, 2));
  c.rotation_angle = PPA_SRM_ROTATION_ANGLE_0;
  c.scale_x = std::numeric_limits<float>::quiet_NaN();
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3, 2));
  c.scale_x = 1;
  c.in.buffer = rig.panel->cache.data();
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, rig.panel->size, 0, 0, 3, 2));
  EXPECT_EQ(mipi_test_sdk::ppa_calls, 0u);
  EXPECT_EQ(rig.panel->memory, before);
}
TEST_F(MipiOwned,
       DriverRechecksReadOnlyAdmissionAndReadbackIsBusyDuringTheTransaction) {
  auto rig = new_owned();
  uint16_t pixels[6]{};
  auto c = request(pixels);
  std::array<uint8_t, 64> target;
  target.fill(0xa5);
  bool allow = false;
  auto admitted = [](void *p) { return *static_cast<bool *>(p); };
  mipi_test_sdk::reset_calls();
  EXPECT_FALSE(rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3,
                                                   2, admitted, &allow));
  EXPECT_EQ(mipi_test_sdk::ppa_calls, 0u);
  allow = true;
  bool copied = true;
  mipi_test_sdk::on_ppa = [&] {
    copied = rig.driver->copy_frame_buffer_rgb565(target.data(), target.size());
  };
  ASSERT_TRUE(rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3, 2,
                                                  admitted, &allow));
  EXPECT_FALSE(copied);
  EXPECT_TRUE(std::all_of(target.begin(), target.end(),
                          [](uint8_t b) { return b == 0xa5; }));
  mipi_test_sdk::on_ppa = {};
  ASSERT_TRUE(
      rig.driver->copy_frame_buffer_rgb565(target.data(), target.size()));
}
TEST_F(MipiOwned,
       CompletionWorksFromTaskAndIsrAndErrorsNeverWaitForMissingCallbacks) {
  for (bool isr : {false, true}) {
    auto rig = new_owned();
    uint16_t pixels[6]{};
    auto c = request(pixels);
    mipi_test_sdk::reset_calls();
    mipi_test_sdk::callback_isr = isr;
    ASSERT_TRUE(
        rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3, 2));
    EXPECT_EQ(mipi_test_sdk::from_isr_gives, isr ? 1u : 0u);
    EXPECT_EQ(mipi_test_sdk::ppa_calls, 1u);
  }
  auto rig = new_owned();
  uint16_t pixels[6]{};
  auto c = request(pixels);
  mipi_test_sdk::reset_calls();
  mipi_test_sdk::ppa_error = ESP_FAIL;
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3, 2));
  EXPECT_EQ(mipi_test_sdk::draw_calls, 0u);
  mipi_test_sdk::ppa_error = ESP_OK;
  ASSERT_TRUE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3, 2));
}
TEST_F(MipiOwned, NormalBulkRotationKeepsTheExistingCanvasCoherent) {
  auto actual = new_owned(), expected = new_owned();
  EXPECT_EQ(actual.panel->transform_burst_bytes, 16u);
  actual.driver->set_rotation(display::DISPLAY_ROTATION_90_DEGREES);
  expected.driver->set_rotation(display::DISPLAY_ROTATION_90_DEGREES);
  actual.driver->draw_pixel_at(0, 0, Color(255, 255, 255));
  actual.driver->update();
  expected.driver->draw_pixel_at(0, 0, Color(255, 255, 255));
  expected.driver->update();
  uint16_t pixels[]{0xf800, 0x07e0};
  mipi_test_sdk::reset_calls();
  actual.driver->draw_pixels_at(1, 2, 2, 1, reinterpret_cast<uint8_t *>(pixels),
                                display::COLOR_BITNESS_565, false);
  EXPECT_EQ(mipi_test_sdk::ppa_calls, 1u);
  expected.driver->draw_pixel_at(1, 2, Color(255, 0, 0));
  expected.driver->draw_pixel_at(2, 2, Color(0, 255, 0));
  for (auto *driver : {actual.driver, expected.driver}) {
    driver->draw_pixel_at(0, 0, Color(0, 0, 255));
    driver->draw_pixel_at(driver->get_width() - 1, driver->get_height() - 1,
                          Color(0, 0, 255));
    driver->update();
  }
  EXPECT_EQ(actual.panel->memory, expected.panel->memory);
}
TEST_F(MipiOwned, StaleCompletionCannotReleaseTheNextBorrowEarly) {
  auto rig = new_owned();
  uint16_t pixels[32]{};
  for (unsigned i = 0; i < 32; i++)
    pixels[i] = 0x1357 + i;
  mipi_test_sdk::callback(rig.panel); // A prior SDK edge that was not consumed.
  mipi_test_sdk::reset_calls();
  rig.driver->draw_pixels_at(0, 0, 8, 4, reinterpret_cast<uint8_t *>(pixels),
                             display::COLOR_BITNESS_565, false);
  ASSERT_FALSE(mipi_test_sdk::pending.active);
  EXPECT_EQ(mipi_test_sdk::io_waits, 1u);
  EXPECT_EQ(std::memcmp(rig.panel->memory.data(), pixels, sizeof(pixels)), 0);
}
TEST_F(MipiOwned, RejectedPanelSubmitNeverWaitsForAnAbsentCallback) {
  auto rig = new_owned();
  uint16_t pixels[6]{};
  auto c = request(pixels);
  mipi_test_sdk::reset_calls();
  mipi_test_sdk::draw_error = ESP_FAIL;
  EXPECT_FALSE(
      rig.driver->draw_rgb565_transformed(c, sizeof(pixels), 0, 0, 3, 2));
  EXPECT_EQ(mipi_test_sdk::io_waits, 0u);
  EXPECT_FALSE(mipi_test_sdk::pending.active);
}
TEST_F(MipiOwned, ThreeRotatedStripsArePresentedTogetherAndPartialUpdatesKeepVideo) {
  auto rig = new_owned(true);
  EXPECT_EQ(rig.panel->transform_burst_bytes, 128u);
  auto *driver = rig.driver;
  driver->set_rotation(display::DISPLAY_ROTATION_270_DEGREES);
  auto *panel = rig.panel;
  ASSERT_NE(panel->scanout, nullptr);
  auto complete = [&] {
    mipi_test_sdk::frame_complete(panel);
    mipi_test_sdk::frame_complete(panel);
  };
  auto strip = [&](int y, int height, uint16_t color) {
    std::array<uint16_t, 32> pixels{};
    pixels.fill(color);
    driver->draw_pixels_at(0, y, 4, height, reinterpret_cast<uint8_t *>(pixels.data()),
                           display::COLOR_BITNESS_565, false);
  };
  std::array<uint8_t, 64> image{};
  driver->begin_refresh();
  strip(0, 3, 0xf800);
  strip(3, 3, 0x07e0);
  strip(6, 2, 0x001f);
  EXPECT_EQ(mipi_test_sdk::draw_calls, 0u);
  EXPECT_FALSE(driver->copy_frame_buffer_rgb565(image.data(), image.size()));
  driver->end_refresh();
  EXPECT_EQ(mipi_test_sdk::draw_calls, 1u);
  EXPECT_NE(panel->requested, panel->scanout);
  for (int i = 0; i < 64; ++i)
    EXPECT_EQ(panel->scanout[i], 0);
  complete();
  driver->begin_refresh();
  strip(4, 2, 0xffff);
  driver->end_refresh();
  complete();
  uint16_t video[] = {0x1234, 0x2345};
  ASSERT_TRUE(driver->draw_rgb565_transformed(request(video, 2, 1), sizeof(video), 1, 4, 2, 1));
  complete();
  ASSERT_TRUE(driver->copy_frame_buffer_rgb565(image.data(), image.size()));
  for (int y = 0; y < 8; ++y) {
    for (int x = 0; x < 4; ++x) {
      auto expected = y < 3 ? 0xf800 : y == 3 ? 0x07e0 : y < 6 ? 0xffff : 0x001f;
      if (y == 4 && (x == 1 || x == 2))
        expected = video[x - 1];
      uint16_t actual;
      std::memcpy(&actual, image.data() + (y * 4 + x) * 2, 2);
      EXPECT_EQ(actual, expected);
    }
  }
  driver->begin_refresh();
  driver->end_refresh();
  EXPECT_EQ(mipi_test_sdk::draw_calls, 3u);
}

TEST_F(MipiOwned, OldAndSingleCompletionCannotReleaseAnActiveBuffer) {
  auto rig = new_owned(true);
  const uint16_t pixels[6]{1, 2, 3, 4, 5, 6};
  mipi_test_sdk::frame_complete(rig.panel);
  mipi_test_sdk::frame_complete(rig.panel);
  ASSERT_TRUE(rig.driver->draw_rgb565_transformed(request(pixels), sizeof(pixels), 0, 0, 3, 2));
  mipi_test_sdk::frame_complete(rig.panel);
  EXPECT_FALSE(rig.driver->draw_rgb565_transformed(request(pixels), sizeof(pixels), 1, 0, 3, 2));
  EXPECT_TRUE(rig.driver->is_failed());
  EXPECT_EQ(mipi_test_sdk::ppa_calls, 1u);
  EXPECT_EQ(mipi_test_sdk::draw_calls, 1u);
}

TEST_F(MipiOwned, FragmentedRefreshRetainsUntouchedPixelsAndScalarCanvas) {
  auto rig = new_owned(true);
  auto *driver = rig.driver;
  std::array<uint16_t, 32> pixels{};
  pixels.fill(0x5678);
  driver->draw_pixels_at(0, 0, 8, 4, reinterpret_cast<uint8_t *>(pixels.data()),
                         display::COLOR_BITNESS_565, false);
  mipi_test_sdk::frame_complete(rig.panel);
  mipi_test_sdk::frame_complete(rig.panel);
  driver->begin_refresh();
  const uint16_t marker = 0xaaaa;
  for (int i = 0; i < 20; ++i)
    ASSERT_TRUE(driver->draw_rgb565_transformed(request(&marker, 1, 1), 2, i % 8, i / 8, 1, 1));
  driver->draw_pixel_at(7, 3, Color(255, 0, 0));
  driver->update();
  driver->end_refresh();
  mipi_test_sdk::frame_complete(rig.panel);
  ASSERT_TRUE(driver->copy_frame_buffer_rgb565(reinterpret_cast<uint8_t *>(pixels.data()), sizeof(pixels)));
  for (int i = 0; i < 32; ++i)
    EXPECT_EQ(pixels[i], i < 20 ? marker : i == 31 ? 0xf800 : 0x5678);
  EXPECT_EQ(mipi_test_sdk::draw_calls, 2u);
}

class MipiOutputRotation
    : public MipiOwned,
      public ::testing::WithParamInterface<display::DisplayRotation> {};
TEST_P(MipiOutputRotation, ReadbackAddsOnlyTheRequestedClockwiseRotation) {
  auto actual = new_owned();
  actual.driver->set_rotation(display::DISPLAY_ROTATION_270_DEGREES);
  const bool quarter = GetParam() == display::DISPLAY_ROTATION_90_DEGREES ||
                       GetParam() == display::DISPLAY_ROTATION_270_DEGREES;
  auto *reference = new MipiDsi(quarter ? 8 : 4, quarter ? 4 : 8,
                                display::COLOR_BITNESS_565, 16);
  reference->set_auto_clear(false);
  reference->set_writer([](display::Display &) {});
  reference->setup();
  auto *expected = mipi_test_sdk::last_panel;
  reference->set_rotation(GetParam());
  const Color colors[]{Color(255, 0, 0), Color(0, 255, 0),
                       Color(0, 0, 255), Color(255, 255, 255),
                       Color(0, 0, 0),   Color(255, 0, 255)};
  for (unsigned y = 0; y < 8; y++)
    for (unsigned x = 0; x < 4; x++) {
      const auto color = colors[(x + 3 * y + 2 * x * y) % 6];
      actual.driver->draw_pixel_at(x, y, color);
      reference->draw_pixel_at(x, y, color);
    }
  actual.driver->update();
  reference->update();
  std::array<uint8_t, 64> target{};
  ASSERT_TRUE(actual.driver->copy_frame_buffer_rgb565(
      target.data(), target.size(), GetParam()));
  EXPECT_TRUE(
      std::equal(target.begin(), target.end(), expected->memory.begin()));
}
INSTANTIATE_TEST_SUITE_P(
    RequestedRotation, MipiOutputRotation,
    ::testing::Values(display::DISPLAY_ROTATION_0_DEGREES,
                      display::DISPLAY_ROTATION_90_DEGREES,
                      display::DISPLAY_ROTATION_180_DEGREES,
                      display::DISPLAY_ROTATION_270_DEGREES));
} // namespace esphome::mipi_dsi::testing
#endif
