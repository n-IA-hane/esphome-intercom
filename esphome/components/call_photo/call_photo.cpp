// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

#include "call_photo.h"
#include <jpeg_decoder.h>
// LVGL 9 declares lv_image_cache_drop only here. Invalidate the borrowed source before releasing its pixels.
#include <lvgl_private.h>

namespace esphome::call_photo {

static constexpr int SIDE = 256;
static constexpr size_t PIXEL_BYTES = SIDE * SIDE * 2;

CallPhoto::Buffer CallPhoto::buffer_(size_t bytes) {
  // A missing portrait is preferable to consuming the RAM needed for audio or Wi-Fi.
  return Buffer(static_cast<uint8_t *>(heap_caps_malloc(bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT)));
}

void CallPhoto::setup() {
  if (!this->setup_worker_("call_photo")) return;
  // LVGL can draw the next page before ESPHome runs loop(). Move the existing
  // image during the load event, including when the old screen is still active.
  for (size_t i = 0; this->count_ > 1 && i < this->count_; ++i) {
    auto *screen = lv_obj_get_screen(this->labels_[i]);
    bool bound = false;
    for (size_t j = 0; j < i; ++j) bound |= lv_obj_get_screen(this->labels_[j]) == screen;
    if (bound) continue;
    lv_obj_add_event_cb(screen, [](lv_event_t *event) {
      auto *self = static_cast<CallPhoto *>(lv_event_get_user_data(event));
      if (self->visible_) self->update_(lv_event_get_target_obj(event));
    }, LV_EVENT_SCREEN_LOAD_START, this);
  }
  this->receive_->add_on_state_callback([this](bool enabled) {
    if (enabled) this->request();
    else this->retire_();
  });
}

void CallPhoto::retire_() {
  if (this->url_.empty()) return;
  this->lock_();
  ++this->generation_;
  this->queued_ = {};
  this->result_.reset();
  this->unlock_();
  this->stream_.interrupt();
  this->url_.clear();
  this->restore_status_();
  if (this->image_ != nullptr) {
    lv_obj_delete(this->image_);
    this->image_ = nullptr;
    lv_image_cache_drop(&this->descriptor_);
    this->descriptor_.data = nullptr;
  }
  this->visible_.reset();
}

void CallPhoto::loop() {
  this->disable_loop();
  if (this->is_failed()) return;
  this->update_(nullptr);
}

void CallPhoto::update_(lv_obj_t *loading_screen) {
  if (this->boundary_) {
    this->boundary_ = false;
    this->retire_();
  }
  if (!this->receive_->state || !this->phone_->is_active() || this->phone_->is_video_active())
    return this->retire_();
  lv_obj_t *label = nullptr;
  for (size_t i = 0; i < this->count_; ++i) {
    auto *candidate = this->labels_[i];
    if (loading_screen != nullptr) {
      if (lv_obj_get_screen(candidate) != loading_screen) continue;
      auto *part = candidate;
      while (part && !lv_obj_is_hidden(part)) part = lv_obj_get_parent(part);
      if (part) continue;
    } else if (!this->visibility_->is_visible(candidate)) {
      continue;
    }
    label = candidate;
    break;
  }
  // Both screens are deliberately hidden from visibility consumers during
  // navigation. Keep an in-flight download until the next screen is known.
  if (!label && !loading_screen && this->visibility_->is_transitioning()) return;
  if (!label) return this->retire_();
  std::string_view url, peer, account;
  std::string origin = this->origin_;
#ifdef USE_ESPHOME_VOIP_CALLER_IMAGES
  // An explicit picture on the active incoming call takes precedence over directory data.
  url = this->phone_->get_incoming_photo_url();
  if (!url.empty()) {
    const auto &host = this->phone_->get_incoming_photo_host();
    if (host.empty()) return this->retire_();
    if (origin.empty()) origin = "http://" + host + ":8123";
    if (url.size() <= origin.size() || !person_photo_path(url.substr(origin.size()))) return this->retire_();
  }
#endif
#ifdef USE_ESPHOME_VOIP_CONTACT_PHOTO
  if (url.empty()) {
    const auto *contact = this->phone_->get_active_peer_contact();
    if (!contact || contact->origin != voip_stack::ContactOrigin::LDAP || contact->photo_url.empty())
      return this->retire_();
    url = {contact->photo_url.data(), contact->photo_url.size()};
    peer = contact->stable_id();
    account = this->phone_->get_contact_account_view(*contact);
#ifdef USE_ESPHOME_VOIP_REGISTRATION
    if (origin.empty()) {
      voip_stack::SipAccountSnapshot line;
      if (!this->phone_->get_account_snapshot(std::string(account), &line) || line.config.registrar.empty())
        return this->retire_();
      origin = "http://" + line.config.registrar + ":8123";
    }
#endif
  }
#endif
  if (url.empty()) return this->retire_();

  // Check again on completion. The visible page, dialog, directory or account may all have changed.
  if (url != this->url_ || peer != this->peer_ || account != this->account_ ||
      origin != this->current_origin_) {
    this->retire_();
    if (loading_screen) return this->request();
    Request request;
    if (!make_request(url, origin, request)) return;
    this->url_.assign(url);
    this->peer_.assign(peer);
    this->account_.assign(account);
    this->current_origin_ = std::move(origin);
    this->lock_();
    this->queued_ = std::move(request);
    this->unlock_();
    this->wake_worker_();
    return;
  }
  this->lock_();
  if (this->result_) this->visible_ = std::move(this->result_);
  this->unlock_();
  if (this->visible_) this->show_(label);
}

void CallPhoto::worker_run_() {
  this->lock_();
  const uint32_t generation = this->generation_.load();
  Request request = std::move(this->queued_);
  this->queued_ = {};
  this->unlock_();
  auto current = [this, generation]() {
    return !this->shutdown_.load() && this->generation_.load() == generation;
  };
  if (request.wire.empty() || !current()) return;
  // Keep the JPEG header reader's last marker lookahead within the allocation.
  constexpr size_t padding = 16;
  auto jpeg = buffer_(MAX_JPEG + padding);
  if (!jpeg) return;
  const auto deadline = phone_client::monotonic_ms() + TIMEOUT_MS;
  size_t size = 0;
  if (this->stream_.connect(request.host, request.port, TIMEOUT_MS, request.tls))
    size = receive_photo(this->stream_, request, jpeg.get(), deadline, current);
  this->stream_.close();
  if (!current() || size < 4 || jpeg.get()[0] != 0xff || jpeg.get()[1] != 0xd8 ||
      jpeg.get()[size - 2] != 0xff || jpeg.get()[size - 1] != 0xd9) return;
  std::memset(jpeg.get() + size, 0, padding);

  esp_jpeg_image_cfg_t cfg{};
  cfg.indata = jpeg.get();
  cfg.indata_size = size;
  cfg.out_format = JPEG_IMAGE_FORMAT_RGB565;
  esp_jpeg_image_output_t info{};
  auto fits = [&info]() { return info.width == SIDE && info.height == SIDE && info.output_len == PIXEL_BYTES; };
  if (esp_jpeg_get_image_info(&cfg, &info) != ESP_OK || !fits() || !current()) return;
  auto pixels = buffer_(PIXEL_BYTES);
  if (!pixels) return;
  cfg.outbuf = pixels.get();
  cfg.outbuf_size = PIXEL_BYTES;
  if (esp_jpeg_decode(&cfg, &info) != ESP_OK || !fits()) return;
  this->lock_();
  if (current()) this->result_ = std::move(pixels);
  this->unlock_();
  if (current()) this->notify_main_();
}

void CallPhoto::restore_status_() {
  if (!this->status_) return;
  lv_obj_set_style_text_color(this->status_, this->status_color_, LV_PART_MAIN);
  this->status_ = nullptr;
}

void CallPhoto::show_(lv_obj_t *label) {
  // Reuse the same decoded square from ringing to answer. LVGL clips and scales it directly
  // into its draw buffer, so even a large screen needs no panel-sized copy.
  auto *parent = lv_obj_get_parent(label);
  if (this->image_ && lv_obj_get_parent(this->image_) == parent) return;
  this->restore_status_();
  if (!this->image_) {
    this->image_ = lv_image_create(parent);
    lv_obj_set_floating(this->image_, true);
    lv_obj_set_clickable(this->image_, false);
    lv_obj_set_scrollable(this->image_, false);
    // Cover rounds to whole pixels. Overscan keeps the last row and column inside the image.
    lv_obj_set_size(this->image_, lv_pct(101), lv_pct(101));
    lv_obj_set_style_image_recolor(this->image_, lv_color_black(), LV_PART_MAIN);
    lv_obj_set_style_image_recolor_opa(this->image_, LV_OPA_50, LV_PART_MAIN);
    auto &image = this->descriptor_;
    image.header.magic = LV_IMAGE_HEADER_MAGIC;
    image.header.cf = LV_COLOR_FORMAT_RGB565;
    image.header.w = image.header.h = SIDE;
    image.header.stride = SIDE * 2;
    image.data_size = PIXEL_BYTES;
    image.data = this->visible_.get();
    lv_image_set_src(this->image_, &image);
  } else {
    lv_obj_set_parent(this->image_, parent);
  }
  lv_obj_center(this->image_);
  lv_image_set_inner_align(this->image_, LV_IMAGE_ALIGN_COVER);
  lv_obj_move_to_index(this->image_, 0);
  // The round in-call pages use a blue status on green. Keep the text readable on dark photos.
  for (uint32_t i = 0; i < lv_obj_get_child_count(parent); ++i) {
    auto *part = lv_obj_get_child(parent, i);
    if (part == label || !lv_obj_check_type(part, &lv_label_class)) continue;
    const auto color = lv_obj_get_style_text_color(part, LV_PART_MAIN);
    if (!lv_color_eq(color, lv_color_hex(0x0000ff))) continue;
    this->status_ = part;
    this->status_color_ = color;
    lv_obj_set_style_text_color(part, lv_color_hex(0xd9f3ff), LV_PART_MAIN);
    break;
  }
}

}  // namespace esphome::call_photo
