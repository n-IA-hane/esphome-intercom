// From https://github.com/n-IA-hane/esphome-intercom
// If my work has helped you, please consider a donation.
// Your support helps me maintain this project and build new ones.
// https://github.com/sponsors/n-IA-hane

#pragma once

#include "esphome/components/lvgl_visibility/lvgl_visibility.h"
#include "esphome/components/phone_client/worker.h"
#include "esphome/components/switch/switch.h"
#include "esphome/components/voip_stack/voip_stack.h"
#include "photo_http.h"
#include <esp_heap_caps.h>
#include <memory>

namespace esphome::call_photo {

class CallPhoto : public phone_client::WorkerComponent {
 public:
  void set_phone(voip_stack::VoipStack *phone) { this->phone_ = phone; }
  void set_receive_switch(switch_::Switch *owner) { this->receive_ = owner; }
  void set_visibility(lvgl_visibility::LvglVisibility *visibility) { this->visibility_ = visibility; }
  void set_origin(const std::string &origin) { this->origin_ = origin; }
  void add_peer_label(lv_obj_t *label) { this->labels_[this->count_++] = label; }
  float get_setup_priority() const override { return setup_priority::LATE - 1; }
  void setup() override;
  void loop() override;
  void request(bool boundary = false) {
    this->boundary_ |= boundary;
    this->enable_loop();
  }

 protected:
  struct Release {
    void operator()(uint8_t *data) const { heap_caps_free(data); }
  };
  using Buffer = std::unique_ptr<uint8_t, Release>;
  static Buffer buffer_(size_t bytes);
  void worker_run_() override;
  void update_(lv_obj_t *loading_screen);
  void retire_();
  void show_(lv_obj_t *label);
  void restore_status_();

  // Only the main loop borrows a contact or touches LVGL. Every job owns its input.
  voip_stack::VoipStack *phone_{nullptr};
  switch_::Switch *receive_{nullptr};
  lvgl_visibility::LvglVisibility *visibility_{nullptr};
  lv_obj_t *labels_[3]{}, *image_{nullptr};
  lv_obj_t *status_{nullptr};
  lv_color_t status_color_{};
  size_t count_{0};
  lv_image_dsc_t descriptor_{};
  bool boundary_{false};
  std::string origin_, current_origin_, account_, peer_, url_;
  Buffer visible_;
  // Protected by the worker mutex. Superseding a job replaces it instead of building a queue.
  Request queued_;
  Buffer result_;
};

}  // namespace esphome::call_photo
