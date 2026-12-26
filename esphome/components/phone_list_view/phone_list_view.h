// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

#pragma once

#include "contact_icons.h"
#include "esphome/core/automation.h"
#include "esphome/core/component.h"
#include "esphome/components/lvgl/lvgl_esphome.h"
#include <algorithm>
#include <array>
#include <cstring>
#include <cstdint>
#include <string>
#include <functional>
#include <string_view>
#include <memory>
#include <cstdlib>
#include <new>
#include <type_traits>
#ifdef USE_ESP32
#include <esp_heap_caps.h>
#endif

#ifdef USE_LDAP_DIRECTORY_BROWSE
namespace esphome::ldap_directory { class LdapDirectory; }
#endif

namespace esphome::phone_list_view {

struct RowData {
  std::array<char, 161> id{};
  std::array<char, 33> scope{};
  std::array<char, 129> name{};
  std::array<char, 129> detail{};
  std::array<char, 9> leading{};
  std::array<char, 9> trailing{};
  uint32_t color{0xCBD5E1};
  uint8_t action{0};
  bool enabled{true};
  bool blink{false};
  bool highlighted{false};

  template<size_t N> static void text(std::array<char, N> &out, std::string_view value) {
    size_t size = std::min(value.size(), N - 1);
    // Visible text may be clipped, but must remain valid UTF-8.
    if (size < value.size())
      while (size > 0 && (static_cast<uint8_t>(value[size]) & 0xC0) == 0x80) --size;
    if (size != 0) std::memcpy(out.data(), value.data(), size);
    out[size] = '\0';
  }
  void set_id(std::string_view value) {
    if (value.size() >= this->id.size()) { this->enabled = false; return; }
    text(this->id, value);
  }
  void set_scope(std::string_view value) {
    if (value.size() >= this->scope.size()) { this->enabled = false; return; }
    text(this->scope, value);
  }
  void set_name(std::string_view value) { text(this->name, value); }
  void set_detail(std::string_view value) { text(this->detail, value); }
  void set_leading(std::string_view value) { text(this->leading, value); }
  void set_trailing(std::string_view value) { text(this->trailing, value); }
};

// Borrowed main-loop views. Ordering never copies the source contact or its text.
struct RowKey {
  std::string_view name;
  std::string_view id;
  std::string_view scope{};
};

class PhoneListView : public Component {
 public:
  void set_parent_widget(lv_obj_t *value) { this->parent_ = value; }
  void set_row_height(uint16_t value) { this->row_height_ = value; }
  uint16_t get_row_height() const { return this->row_height_; }
  void set_visible_rows(uint8_t value) { this->capacity_ = value; }
  void set_buffer_in_psram(bool value) { this->buffer_in_psram_ = value; }
  void set_empty_text(const std::string &value) { this->empty_text_ = value; }
  void set_count_callback(std::function<uint32_t()> callback) { this->count_ = std::move(callback); }
  void set_render_callback(std::function<void(uint32_t, RowData &)> callback) { this->render_ = std::move(callback); }
  void set_group_callback(std::function<uint8_t(uint32_t)> callback) { this->group_ = std::move(callback); }
  void set_key_callback(std::function<RowKey(uint32_t)> callback) { this->key_ = std::move(callback); }
  void set_text_font(const lv_font_t *font) { this->text_font_ = font; }
  void set_icon_font(const lv_font_t *font) { this->icon_font_ = font; }
#if defined(USE_FONT) && defined(USE_LVGL_FONT)
  void set_text_font(const font::Font *font) { this->text_font_ = font->get_lv_font(); }
  void set_icon_font(const font::Font *font) { this->icon_font_ = font->get_lv_font(); }
#endif
  Trigger<std::string, uint8_t, std::string> *get_select_trigger() { return &this->selected_; }
  void setup() override;
  void refresh() { this->order_dirty_ = true; this->refresh_(); }
  void request_refresh() { if (!this->is_failed()) this->enable_loop_soon_any_context(); }
#ifdef USE_LDAP_DIRECTORY_BROWSE
  void set_directory(ldap_directory::LdapDirectory *directory);
  void request_directory_refresh();
  bool select_directory(std::string_view id, uint8_t action, std::string_view scope);
#else
  // The same display profile can use an external LDAP server. Navigation
  // then falls through to the existing local list, with no browser state.
  template<class Provider> void set_directory(Provider *) {}
  bool select_directory(std::string_view, uint8_t, std::string_view) const { return false; }
#endif
  void loop() override {
    this->disable_loop();
    this->order_dirty_ = true;
    this->refresh_();
  }
  float get_setup_priority() const override { return setup_priority::LATE - 1; }

 protected:
  static constexpr size_t MAX_ORDER_ROWS = 64;
  struct Projection {
    std::array<uint8_t, MAX_ORDER_ROWS> indices{};
    std::array<uint8_t, MAX_ORDER_ROWS> groups{};
  };
  static_assert(sizeof(Projection) == 128, "Contact ordering must stay within its 128-byte budget");
  struct Slot {
    PhoneListView *owner{nullptr};
    lv_obj_t *button{nullptr}, *leading{nullptr}, *name{nullptr}, *detail{nullptr}, *trailing{nullptr};
    RowData row{};
    uint32_t generation{0}, pressed_generation{0};
    lv_point_t pressed_point{};
    bool press_armed{false};
  };
  static void row_event_(lv_event_t *event);
  static void parent_event_(lv_event_t *event);
  static void page_event_(lv_event_t *event);
  static void blink_(void *object, int32_t value);
  static int compare_names_(std::string_view a, std::string_view b);
  void refresh_();
  int32_t rebuild_order_(uint32_t count, int32_t scroll);
  void stop_blink_();
  bool visible_() const;
  void paint_(Slot &slot, uint32_t index);
#ifdef USE_LDAP_DIRECTORY_BROWSE
  ldap_directory::LdapDirectory *directory_{nullptr};
  uint8_t choice_row_{UINT8_MAX}, focus_{UINT8_MAX};
  bool navigate_(int step);
  uint32_t directory_rows_() const;
  void render_directory_(uint32_t index, RowData &row) const;
  bool quick_header_{false}, browsing_{false}, reset_scroll_{false};
#endif
  lv_obj_t *parent_{nullptr}, *spacer_{nullptr}, *screen_{nullptr}, *empty_{nullptr};
  std::string empty_text_{"No entries"};
  const lv_font_t *text_font_{LV_FONT_DEFAULT}, *icon_font_{LV_FONT_DEFAULT};
  uint16_t row_height_{48};
  uint8_t capacity_{8};
  bool repainting_{false}, buffer_in_psram_{true}, order_dirty_{true};
  uint8_t ordered_count_{0};
  Projection *projection_{nullptr};  // Tail of the existing row-pool allocation.
  struct SlotDeleter {
    void operator()(Slot *value) const {
#ifdef USE_ESP32
      heap_caps_free(value);
#else
      std::free(value);
#endif
    }
  };
  std::unique_ptr<Slot[], SlotDeleter> slots_;
  std::function<uint32_t()> count_;
  std::function<void(uint32_t, RowData &)> render_;
  std::function<uint8_t(uint32_t)> group_;
  std::function<RowKey(uint32_t)> key_;
  Trigger<std::string, uint8_t, std::string> selected_;
};

template<typename... Ts> class RefreshAction : public Action<Ts...>, public Parented<PhoneListView> {
 public:
  void play(const Ts &...x) override { this->parent_->refresh(); }
};

}  // namespace esphome::phone_list_view
