// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

#include "phone_list_view.h"
#ifdef USE_LDAP_DIRECTORY_BROWSE
#include "esphome/components/ldap_directory/ldap_directory.h"
#endif

namespace esphome::phone_list_view {

#ifdef USE_LDAP_DIRECTORY_BROWSE
namespace {

// Quick calls and BLF pickup use 0 and 1. An LDAP id can equal a label or
// navigation key, so identity alone must never choose the action.
enum BrowseAction : uint8_t { OPEN_BOOK = 2, CLOSE_BOOK, PREVIOUS_PAGE, NEXT_PAGE, RETRY_PAGE, CALL_ENTRY, CALL_PREFERRED, SHOW_CHOICES, SHOW_QUICK_CHOICES, BACK_TO_PAGE, FIRST_CHOICE };
using voip_stack::ContactKind;
constexpr auto BOOK_ICON = "\U000F05D2";
constexpr auto STAR_ICON = "\U000F04CE";
constexpr auto LEFT_ICON = "\U000F0141";
constexpr auto RIGHT_ICON = "\U000F0142";

struct NumberStyle {
  const char *icon;
  const char *label;
};

NumberStyle number_style(std::string_view label) {
  if (label == "cell") return {"\U000F011C", "Mobile"};
  if (label == "work") return {"\U000F00D6", "Work"};
  if (label == "home") return {"\U000F02DC", "Home"};
  if (label == "fax") return {"\U000F0212", "Fax"};
  if (label == "SIP") return {contact_icon(ContactKind::SIP_ACCOUNT), "SIP"};
  return {"\U000F03F2", "Other"};
}

uint32_t page_size(const ldap_directory::LdapDirectory &directory) {
  if (directory.browse_busy() || directory.browse_error()) return 2;
  return 1 + directory.browse_has_previous() + std::max<size_t>(directory.browse_count(), 1) +
         directory.browse_has_next();
}

void render_directory(const ldap_directory::LdapDirectory &directory, uint32_t index, RowData &row) {
  auto command = [&row](BrowseAction action, const char *id, const char *name, const char *icon) {
    row.action = action;
    row.set_id(id);
    row.set_name(name);
    row.set_leading(icon);
    row.color = 0x7DD3FC;
  };
  if (!directory.browsing()) {
    command(OPEN_BOOK, "open", "Phonebook", BOOK_ICON);
    row.set_trailing(RIGHT_ICON);
    return;
  }
  row.set_scope(directory.browse_scope());
  if (index == 0) {
    command(CLOSE_BOOK, "back", "Quick dial", LEFT_ICON);
    return;
  }
  if (directory.browse_busy()) {
    row.set_name("Loading...");
    row.enabled = false;
    return;
  }
  if (directory.browse_error()) {
    command(RETRY_PAGE, "retry", "Try again", RIGHT_ICON);
    row.set_detail("Unavailable");
    return;
  }
  --index;
  if (directory.browse_has_previous()) {
    if (index == 0) {
      command(PREVIOUS_PAGE, "previous", "Previous page", LEFT_ICON);
      return;
    }
    --index;
  }
  if (directory.browse_count() == 0 && index == 0) {
    row.set_name("No entries");
    row.enabled = false;
  } else if (index >= directory.browse_count()) {
    if (directory.browse_has_next()) command(NEXT_PAGE, "next", "Next page", RIGHT_ICON);
  } else if (const auto *contact = directory.browse_contact(index)) {
    row.action = CALL_ENTRY;
    row.set_id(contact->stable_id());
    row.set_name(contact->name);
    const auto count = directory.choice_count(index);
    // A grouped LDAP contact has a contact DN even when it owns a SIP line.
    auto kind = contact->kind;
    for (size_t i = 0; kind == ContactKind::CONTACT && i < count; ++i) {
      if (directory.choice(index, i).account) kind = ContactKind::SIP_ACCOUNT;
    }
    row.set_leading(contact_icon(kind));
    if (count > 1) {
      const auto preferred = directory.preferred_choice(index);
      row.set_trailing(RIGHT_ICON);
      if (preferred != SIZE_MAX) {
        row.action = CALL_PREFERRED;
        const auto route = directory.choice(index, preferred);
        if (route.account && !route.label.empty()) row.set_detail(route.label);
        else if (route.account && route.user == std::string_view(row.name.data())) row.set_detail("SIP");
        else row.set_detail(route.user);
      } else {
        row.set_detail("Choose a number");
      }
    } else {
      row.set_detail(contact->number);
    }
  }
}

}  // namespace

void PhoneListView::set_directory(ldap_directory::LdapDirectory *directory) {
  this->directory_ = directory;
  directory->set_navigation([this](int step) { return this->navigate_(step); });
}

uint32_t PhoneListView::directory_rows_() const {
  if (this->choice_row_ != UINT8_MAX) return 1 + this->directory_->choice_count(this->choice_row_);
  return page_size(*this->directory_);
}

void PhoneListView::render_directory_(uint32_t index, RowData &row) const {
  const auto &directory = *this->directory_;
  row.highlighted = index == this->focus_;
  if (this->choice_row_ == UINT8_MAX) {
    render_directory(directory, index, row);
    return;
  }
  const auto *person = directory.browse_contact(this->choice_row_);
  if (person == nullptr) return;
  row.set_id(person->stable_id());
  row.set_scope(directory.browse_scope());
  if (!index) {
    row.action = BACK_TO_PAGE;
    row.set_name(person->name);
    row.set_detail("Choose a number");
    row.set_leading(LEFT_ICON);
    return;
  }
  const auto choice = directory.choice(this->choice_row_, index - 1);
  row.action = FIRST_CHOICE + index - 1;
  const auto style = number_style(choice.account ? std::string_view("SIP") : choice.label);
  row.set_leading(style.icon);
  row.set_trailing(directory.preferred_choice(this->choice_row_) == index - 1 ? STAR_ICON : "\U000F03F2");
  row.set_name(choice.user);
  if (choice.account && !choice.label.empty()) {
    row.set_name(std::string(choice.user) + " (" + std::string(choice.label) + ")");
  }
  row.set_detail(style.label);
}

bool PhoneListView::navigate_(int step) {
  if (!this->directory_->browsing() || !this->visible_()) return false;
  if (this->directory_->browse_busy()) return true;
  const auto count = this->directory_rows_();
  if (step || this->focus_ == UINT8_MAX) {
    if (this->focus_ == UINT8_MAX) this->focus_ = step < 0 ? count - 1 : 0;
    else this->focus_ = (this->focus_ + int(count) + step) % count;
    this->reset_scroll_ = true;
    this->refresh();
  } else {
    RowData row;
    this->render_directory_(this->focus_, row);
    // Hardware navigation has no long press. Keep every destination reachable.
    if (row.action == CALL_PREFERRED) row.action = SHOW_CHOICES;
    if (row.enabled && row.id[0]) this->select_directory(row.id.data(), row.action, row.scope.data());
  }
  return true;
}

void PhoneListView::request_directory_refresh() {
  const bool quick = this->directory_ && this->directory_->quick_choices_open();
  this->choice_row_ = quick ? 0 : UINT8_MAX;
  this->focus_ = quick ? 1 : UINT8_MAX;
  // Only entering, leaving or changing a page starts at the top. A change
  // to the quick dial header keeps the existing contact as the scroll anchor.
  if (this->browsing_ || (this->directory_ != nullptr && this->directory_->browsing())) this->reset_scroll_ = true;
  this->request_refresh();
}

bool PhoneListView::select_directory(std::string_view id, uint8_t action, std::string_view scope) {
  auto *directory = this->directory_;
  if (action < OPEN_BOOK) return directory != nullptr && directory->browsing();
  if (directory == nullptr) return true;
  if (!directory->browsing()) {
    if (action == OPEN_BOOK && directory->browse_available()) directory->browse_open();
    else if (action == SHOW_QUICK_CHOICES) directory->open_quick_choices(id, scope);
    return true;
  }
  if (scope != directory->browse_scope()) return true;
  if (this->choice_row_ != UINT8_MAX) {
    const auto *person = directory->browse_contact(this->choice_row_);
    if (person == nullptr || person->stable_id() != id) return true;
    if (action == BACK_TO_PAGE) {
      if (directory->quick_choices_open()) {
        directory->browse_close();
        return true;
      }
      this->focus_ = 1 + directory->browse_has_previous() + this->choice_row_;
      this->choice_row_ = UINT8_MAX;
      this->reset_scroll_ = true;
      this->refresh();
    } else if (action >= FIRST_CHOICE) {
      directory->browse_call(id, scope, action - FIRST_CHOICE);
    }
    return true;
  }
  if (action == CLOSE_BOOK) directory->browse_close();
  else if (!directory->browse_busy()) {
    if (action == RETRY_PAGE && directory->browse_error()) directory->browse_open();
    else if (action == PREVIOUS_PAGE && directory->browse_has_previous()) directory->browse_previous();
    else if (action == NEXT_PAGE && directory->browse_has_next()) directory->browse_next();
    else if ((action == CALL_ENTRY || action == CALL_PREFERRED || action == SHOW_CHOICES) && !directory->browse_error()) {
      for (size_t i = 0; i < directory->browse_count(); ++i) {
        if (directory->browse_contact(i)->stable_id() != id) continue;
        const auto preferred = directory->preferred_choice(i);
        if (directory->choice_count(i) < 2) {
          if (action == CALL_ENTRY) directory->browse_call(id, scope);
        } else if (action == CALL_PREFERRED && preferred != SIZE_MAX) {
          directory->browse_call(id, scope, preferred);
        } else {
          this->choice_row_ = i;
          this->focus_ = 1;
          this->reset_scroll_ = true;
          this->refresh();
        }
        break;
      }
    }
  }
  return true;
}
#endif

void PhoneListView::setup() {
  this->disable_loop();
  if (this->parent_ == nullptr || !this->count_ || !this->render_) { this->mark_failed(); return; }
  static_assert(std::is_trivially_destructible<Slot>::value, "Pool records must remain POD-like");
  const bool ordered = bool(this->group_) && bool(this->key_);
  const size_t pool_bytes = sizeof(Slot) * this->capacity_;
  const size_t bytes = pool_bytes + (ordered ? sizeof(Projection) : 0);
#ifdef USE_ESP32
  auto *pool = static_cast<Slot *>(heap_caps_malloc(bytes,
      MALLOC_CAP_8BIT | (this->buffer_in_psram_ ? MALLOC_CAP_SPIRAM : MALLOC_CAP_INTERNAL)));
#else
  auto *pool = static_cast<Slot *>(std::malloc(bytes));
#endif
  if (pool != nullptr)
    for (size_t i = 0; i < this->capacity_; ++i) new (&pool[i]) Slot();
  this->slots_.reset(pool);
  if (!this->slots_) { this->mark_failed(); return; }
  if (ordered) this->projection_ = new (reinterpret_cast<uint8_t *>(pool) + pool_bytes) Projection();
  this->screen_ = lv_obj_get_screen(this->parent_);
  lv_obj_remove_flag(this->parent_, LV_OBJ_FLAG_SCROLL_ELASTIC);
  this->spacer_ = lv_obj_create(this->parent_);
  lv_obj_remove_style_all(this->spacer_);
  lv_obj_set_width(this->spacer_, 1);
  lv_obj_remove_flag(this->spacer_, static_cast<lv_obj_flag_t>(LV_OBJ_FLAG_CLICKABLE | LV_OBJ_FLAG_SCROLLABLE));
  for (size_t i = 0; i < this->capacity_; ++i) {
    auto &slot = this->slots_[i];
    slot.owner = this;
    slot.button = lv_button_create(this->parent_);
    lv_obj_set_width(slot.button, LV_PCT(100));
    lv_obj_set_height(slot.button, this->row_height_ - 3);
    lv_obj_set_style_bg_color(slot.button, lv_color_hex(0x202020), 0);
    lv_obj_set_style_border_width(slot.button, 0, 0);
    lv_obj_set_style_shadow_width(slot.button, 0, 0);
    lv_obj_set_style_radius(slot.button, 8, 0);
    lv_obj_set_style_pad_all(slot.button, 7, 0);
    lv_obj_remove_flag(slot.button, static_cast<lv_obj_flag_t>(LV_OBJ_FLAG_SCROLLABLE | LV_OBJ_FLAG_SCROLL_ON_FOCUS));
    lv_obj_add_event_cb(slot.button, row_event_, LV_EVENT_PRESSED, &slot);
    lv_obj_add_event_cb(slot.button, row_event_, LV_EVENT_PRESSING, &slot);
    lv_obj_add_event_cb(slot.button, row_event_, LV_EVENT_PRESS_LOST, &slot);
    lv_obj_add_event_cb(slot.button, row_event_, LV_EVENT_SHORT_CLICKED, &slot);
#ifdef USE_LDAP_DIRECTORY_BROWSE
    lv_obj_add_event_cb(slot.button, row_event_, LV_EVENT_LONG_PRESSED, &slot);
#endif
    slot.leading = lv_label_create(slot.button);
    slot.name = lv_label_create(slot.button);
    slot.detail = lv_label_create(slot.button);
    slot.trailing = lv_label_create(slot.button);
    lv_obj_set_style_text_font(slot.name, this->text_font_, 0);
    lv_obj_set_style_text_font(slot.detail, this->text_font_, 0);
    lv_obj_set_style_text_font(slot.leading, this->icon_font_, 0);
    lv_obj_set_style_text_font(slot.trailing, this->icon_font_, 0);
    const int line_height = lv_font_get_line_height(this->text_font_);
    const int vertical_padding = std::clamp((int(this->row_height_) - 3 - 2 * line_height - 3) / 2, 0, 7);
    lv_obj_set_style_pad_top(slot.button, vertical_padding, 0);
    lv_obj_set_style_pad_bottom(slot.button, vertical_padding, 0);
    lv_obj_set_height(slot.name, line_height);
    lv_obj_set_height(slot.detail, line_height);
    // Static buffers retain their full text. LVGL's DOT mode requires its own
    // mutable text allocation; a fixed one-line clip avoids row growth and
    // keeps name and metadata separate without allocation during scrolling.
    lv_label_set_long_mode(slot.name, LV_LABEL_LONG_CLIP);
    lv_label_set_long_mode(slot.detail, LV_LABEL_LONG_CLIP);
    lv_obj_set_style_text_color(slot.name, lv_color_hex(0xF1F5F9), 0);
    lv_obj_set_style_text_color(slot.detail, lv_color_hex(0xA3A3A3), 0);
  }
  // Creating a focusable LVGL child can synchronously update its parent's
  // layout. Publish the callbacks only after every pooled row exists.
  this->empty_ = lv_label_create(this->parent_);
  lv_obj_set_style_text_font(this->empty_, this->text_font_, 0);
  lv_obj_set_style_text_color(this->empty_, lv_color_hex(0xA3A3A3), 0);
  lv_label_set_text_static(this->empty_, this->empty_text_.c_str());
  lv_obj_align(this->empty_, LV_ALIGN_TOP_MID, 0, 12);
  lv_obj_add_event_cb(this->parent_, parent_event_, LV_EVENT_SCROLL, this);
  lv_obj_add_event_cb(this->parent_, parent_event_, LV_EVENT_SIZE_CHANGED, this);
  lv_obj_add_event_cb(this->screen_, page_event_, LV_EVENT_SCREEN_LOADED, this);
  lv_obj_add_event_cb(this->screen_, page_event_, LV_EVENT_SCREEN_UNLOADED, this);
  this->refresh();
}

bool PhoneListView::visible_() const {
  if (this->screen_ == nullptr || lv_display_get_screen_active(lv_obj_get_display(this->parent_)) != this->screen_) return false;
  for (auto *object = this->parent_; object != nullptr; object = lv_obj_get_parent(object))
    if (lv_obj_has_flag(object, LV_OBJ_FLAG_HIDDEN)) return false;
  return true;
}

int PhoneListView::compare_names_(std::string_view a, std::string_view b) {
  // Locale-independent UTF-8 byte order, with ASCII case folded without a copy.
  const auto fold = [](uint8_t ch) { return ch >= 'A' && ch <= 'Z' ? ch + ('a' - 'A') : ch; };
  for (size_t i = 0, end = std::min(a.size(), b.size()); i < end; ++i) {
    const auto left = fold(static_cast<uint8_t>(a[i])), right = fold(static_cast<uint8_t>(b[i]));
    if (left != right) return left < right ? -1 : 1;
  }
  return a.size() < b.size() ? -1 : a.size() > b.size() ? 1 : 0;
}

int32_t PhoneListView::rebuild_order_(uint32_t count, int32_t scroll) {
  // The visible pool retains the old identity even when the source replaced its
  // vector. Resolve this borrowed anchor before painting overwrites any slot.
  std::string_view anchor;
  std::string_view anchor_scope;
  const int32_t top = scroll / this->row_height_ * this->row_height_;
  for (size_t i = 0; i < this->capacity_; ++i) {
    const auto &slot = this->slots_[i];
    if (slot.generation != 0 && !lv_obj_has_flag(slot.button, LV_OBJ_FLAG_HIDDEN) &&
        lv_obj_get_style_y(slot.button, LV_PART_MAIN) == top) {
#ifdef USE_LDAP_DIRECTORY_BROWSE
      if (this->directory_ != nullptr && slot.row.action >= OPEN_BOOK) break;
#endif
      anchor = slot.row.id.data();
      anchor_scope = slot.row.scope.data();
      break;
    }
  }
  this->ordered_count_ = 0;
  if (count > MAX_ORDER_ROWS) return scroll;  // Keep every row visible if a generic source exceeds the bounded projection.
  for (uint32_t i = 0; i < count; ++i) {
    this->projection_->indices[i] = i;
    this->projection_->groups[i] = this->group_(i);
  }
  std::sort(this->projection_->indices.begin(), this->projection_->indices.begin() + count,
            [this](uint8_t a, uint8_t b) {
    if (this->projection_->groups[a] != this->projection_->groups[b])
      return this->projection_->groups[a] < this->projection_->groups[b];
    const auto left = this->key_(a), right = this->key_(b);
    const int names = compare_names_(left.name, right.name);
    if (names != 0) return names < 0;
    return left.id != right.id ? left.id < right.id : left.scope < right.scope;
  });
  this->ordered_count_ = count;
  if (!anchor.empty())
    for (uint32_t i = 0; i < count; ++i)
      if (const auto key = this->key_(this->projection_->indices[i]); key.id == anchor && key.scope == anchor_scope) {
#ifdef USE_LDAP_DIRECTORY_BROWSE
        if (this->quick_header_) ++i;
#endif
        return i * this->row_height_ + scroll % this->row_height_;
      }
  return scroll;
}

void PhoneListView::refresh_() {
  if (this->slots_ == nullptr || this->repainting_) return;
  if (!this->visible_()) { this->stop_blink_(); return; }
  this->repainting_ = true;
  uint32_t count = this->count_();
  int32_t scroll = std::max<int32_t>(0, lv_obj_get_scroll_y(this->parent_));
#ifdef USE_LDAP_DIRECTORY_BROWSE
  // Only actual quick contacts occupy the 64 ordering slots. A directory
  // page arrives in server order and never participates in BLF polling.
  this->browsing_ = this->directory_ != nullptr && this->directory_->browsing();
  const bool had_header = this->quick_header_;
  this->quick_header_ = this->directory_ != nullptr && !this->browsing_ && this->directory_->browse_available();
  if (this->browsing_) count = 0;
  const bool reset_scroll = this->reset_scroll_ || (scroll == 0 && !had_header && this->quick_header_);
  this->reset_scroll_ = false;
#endif
  const bool reorder = this->projection_ != nullptr && (this->order_dirty_ || count != this->ordered_count_);
  // A callback may request another update while painting. Consume only the
  // pending update that led here, so that request survives to the next loop.
  this->order_dirty_ = false;
  if (reorder) scroll = this->rebuild_order_(count, scroll);
#ifdef USE_LDAP_DIRECTORY_BROWSE
  if (reset_scroll) scroll = this->focus_ == UINT8_MAX ? 0 :
      std::max<int32_t>(0, (this->focus_ + 1) * this->row_height_ - lv_obj_get_content_height(this->parent_));
  if (this->browsing_) count = this->directory_rows_();
  else if (this->quick_header_) ++count;
#endif
  if (count == 0) lv_obj_remove_flag(this->empty_, LV_OBJ_FLAG_HIDDEN);
  else lv_obj_add_flag(this->empty_, LV_OBJ_FLAG_HIDDEN);
  lv_obj_set_height(this->spacer_, std::max<uint32_t>(1, count * this->row_height_));
  lv_obj_update_layout(this->parent_);
  const int32_t limit = std::max<int32_t>(0, int32_t(count * this->row_height_) - lv_obj_get_content_height(this->parent_));
  scroll = std::min(scroll, limit);
  if (lv_obj_get_scroll_y(this->parent_) != scroll) lv_obj_scroll_to_y(this->parent_, scroll, LV_ANIM_OFF);
  const uint32_t visible = (scroll % this->row_height_ + std::max<int32_t>(1, lv_obj_get_content_height(this->parent_)) +
                            this->row_height_ - 1) / this->row_height_;
  uint32_t first = scroll / this->row_height_;
  // Keep a row above only when the existing pool can still cover the viewport.
  if (first > 0 && visible < this->capacity_) --first;
  for (size_t i = 0; i < this->capacity_; ++i) {
    auto &slot = this->slots_[i];
    if (first + i >= count) {
      lv_anim_delete(slot.trailing, blink_);
      lv_obj_add_flag(slot.button, LV_OBJ_FLAG_HIDDEN);
    } else {
      this->paint_(slot, first + i);
    }
  }
  // A list can consume a drag even at its boundary. Restrict its directions
  // to actual content so an outward swipe reaches the screen's existing
  // navigation gesture, while drags inside the list still scroll normally.
  lv_obj_update_layout(this->parent_);
  lv_obj_set_scroll_dir(this->parent_, static_cast<lv_dir_t>(
      (lv_obj_get_scroll_top(this->parent_) > 0 ? LV_DIR_TOP : LV_DIR_NONE) |
      (lv_obj_get_scroll_bottom(this->parent_) > 0 ? LV_DIR_BOTTOM : LV_DIR_NONE)));
  this->repainting_ = false;
}

void PhoneListView::paint_(Slot &slot, uint32_t index) {
  RowData next;
  uint32_t source = index;
#ifdef USE_LDAP_DIRECTORY_BROWSE
  if (this->browsing_ || (this->quick_header_ && index == 0)) {
    this->render_directory_(index, next);
  } else {
    if (this->quick_header_) --source;
#endif
    this->render_(this->ordered_count_ != 0 ? this->projection_->indices[source] : source, next);
#ifdef USE_LDAP_DIRECTORY_BROWSE
  }
#endif
  if (next.id[0] == '\0') next.enabled = false;
  const bool first_paint = slot.generation == 0;
  if (slot.row.id != next.id || slot.row.scope != next.scope || slot.row.action != next.action) ++slot.generation;
  const bool changed = first_paint || slot.row.id != next.id || slot.row.scope != next.scope || slot.row.name != next.name || slot.row.detail != next.detail ||
                       slot.row.leading != next.leading || slot.row.trailing != next.trailing;
  const bool color_changed = first_paint || slot.row.color != next.color;
  const bool highlight_changed = first_paint || slot.row.highlighted != next.highlighted;
  const bool enabled_changed = first_paint || slot.row.enabled != next.enabled;
  const bool blink_changed = slot.row.blink != next.blink || slot.row.color != next.color;
  slot.row = next;
  const int32_t row_y = index * this->row_height_;
  if (lv_obj_get_style_x(slot.button, LV_PART_MAIN) != 0 || lv_obj_get_style_y(slot.button, LV_PART_MAIN) != row_y)
    lv_obj_set_pos(slot.button, 0, row_y);
  lv_obj_clear_flag(slot.button, LV_OBJ_FLAG_HIDDEN);
  if (changed) {
    lv_label_set_text_static(slot.leading, slot.row.leading.data());
    lv_label_set_text_static(slot.name, slot.row.name.data());
    lv_label_set_text_static(slot.detail, slot.row.detail.data());
    lv_label_set_text_static(slot.trailing, slot.row.trailing.data());
  }
  const int32_t width = lv_obj_get_content_width(this->parent_);
  const int32_t text_width = std::max<int32_t>(24, width - 76);
  // LVGL refreshes style and label layout even when a setter repeats its value.
  // Reuse the row's existing snapshot and geometry instead of invalidating it.
  if (changed || lv_obj_get_style_width(slot.name, LV_PART_MAIN) != text_width) {
    lv_obj_set_width(slot.name, text_width);
    lv_obj_set_width(slot.detail, text_width);
    lv_obj_align(slot.leading, LV_ALIGN_LEFT_MID, 0, 0);
    lv_obj_align(slot.trailing, LV_ALIGN_RIGHT_MID, 0, 0);
    if (slot.row.detail[0] && 2 * lv_font_get_line_height(this->text_font_) <= this->row_height_ - 3) {
      lv_obj_align(slot.name, LV_ALIGN_TOP_LEFT, 30, 0);
      lv_obj_align(slot.detail, LV_ALIGN_BOTTOM_LEFT, 30, 0);
      lv_obj_clear_flag(slot.detail, LV_OBJ_FLAG_HIDDEN);
    } else {
      lv_obj_align(slot.name, LV_ALIGN_LEFT_MID, 30, 0);
      lv_obj_add_flag(slot.detail, LV_OBJ_FLAG_HIDDEN);
    }
  }
  if (color_changed) {
    lv_obj_set_style_text_color(slot.leading, lv_color_hex(slot.row.color), 0);
    lv_obj_set_style_text_color(slot.name, lv_color_hex(slot.row.color), 0);
    lv_obj_set_style_text_color(slot.detail, lv_color_hex(slot.row.color), 0);
    lv_obj_set_style_text_color(slot.trailing, lv_color_hex(slot.row.color), 0);
  }
  if (highlight_changed)
    lv_obj_set_style_bg_color(slot.button, lv_color_hex(slot.row.highlighted ? 0x303030 : 0x202020), 0);
  if (enabled_changed)
    lv_obj_set_style_opa(slot.button, slot.row.enabled ? LV_OPA_COVER : LV_OPA_50, 0);
  if (blink_changed || !slot.row.blink) {
    lv_anim_delete(slot.trailing, blink_);
    lv_obj_set_style_opa(slot.trailing, LV_OPA_COVER, 0);
  }
  if (slot.row.blink && lv_anim_get(slot.trailing, blink_) == nullptr) {
    lv_anim_t animation;
    lv_anim_init(&animation);
    lv_anim_set_var(&animation, slot.trailing);
    lv_anim_set_exec_cb(&animation, blink_);
    lv_anim_set_values(&animation, 80, LV_OPA_COVER);
    lv_anim_set_duration(&animation, 600);
    lv_anim_set_playback_duration(&animation, 600);
    lv_anim_set_repeat_count(&animation, LV_ANIM_REPEAT_INFINITE);
    lv_anim_start(&animation);
  }
}

void PhoneListView::stop_blink_() {
  if (!this->slots_) return;
  for (size_t i = 0; i < this->capacity_; ++i) lv_anim_delete(this->slots_[i].trailing, blink_);
}

void PhoneListView::blink_(void *object, int32_t value) { lv_obj_set_style_opa(static_cast<lv_obj_t *>(object), value, 0); }

void PhoneListView::row_event_(lv_event_t *event) {
  auto &slot = *static_cast<Slot *>(lv_event_get_user_data(event));
  const auto code = lv_event_get_code(event);
  auto *input = lv_event_get_indev(event);
  if (code == LV_EVENT_PRESSED) {
    slot.pressed_generation = slot.generation;
    slot.press_armed = true;
    if (input != nullptr) lv_indev_get_point(input, &slot.pressed_point);
  } else if (code == LV_EVENT_PRESSING && input != nullptr && lv_indev_get_type(input) == LV_INDEV_TYPE_POINTER) {
    lv_point_t point;
    lv_indev_get_point(input, &point);
    // LVGL 9.5 exposes a setter but no getter for its scroll limit. Use the
    // same 10px default as its pointer driver, without accessing private state.
    constexpr int32_t limit = 10;
    // SHORT_CLICKED only excludes actual scrolling. A drag at a boundary or
    // across a short list can still produce it, even though no tap occurred.
    if (std::abs(point.x - slot.pressed_point.x) > limit || std::abs(point.y - slot.pressed_point.y) > limit)
      slot.press_armed = false;
  } else if (code == LV_EVENT_PRESS_LOST) {
    slot.press_armed = false;
  } else if (code == LV_EVENT_SHORT_CLICKED || code == LV_EVENT_LONG_PRESSED) {
    const bool select = slot.press_armed && slot.row.enabled && slot.row.id[0] &&
                        slot.pressed_generation == slot.generation;
    slot.press_armed = false;
    // Trigger arguments own the validated row before any action can repaint it.
    if (!select) return;
    auto action = slot.row.action;
#ifdef USE_LDAP_DIRECTORY_BROWSE
    if (code == LV_EVENT_LONG_PRESSED) {
      if (action < OPEN_BOOK && slot.owner->quick_header_) action = SHOW_QUICK_CHOICES;
      else if (action == CALL_ENTRY || action == CALL_PREFERRED) action = SHOW_CHOICES;
      else return;
    }
#endif
    slot.owner->selected_.trigger(slot.row.id.data(), action, slot.row.scope.data());
  }
}

void PhoneListView::parent_event_(lv_event_t *event) {
  static_cast<PhoneListView *>(lv_event_get_user_data(event))->refresh_();
}

void PhoneListView::page_event_(lv_event_t *event) {
  auto *self = static_cast<PhoneListView *>(lv_event_get_user_data(event));
  if (lv_event_get_code(event) == LV_EVENT_SCREEN_UNLOADED) {
    self->stop_blink_();
#ifdef USE_LDAP_DIRECTORY_BROWSE
    if (self->directory_ != nullptr && self->directory_->browsing()) self->directory_->browse_close();
#endif
  } else self->refresh();
}

}  // namespace esphome::phone_list_view
