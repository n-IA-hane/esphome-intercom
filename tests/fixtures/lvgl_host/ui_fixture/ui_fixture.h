#pragma once

#include "esphome/core/component.h"
#include "esphome/core/automation.h"
#include "esphome/core/helpers.h"
#ifdef USE_ESPHOME_VOIP_REGISTRATION
#include "esphome/components/voip_stack/sip_account_view.h"
#endif
#ifdef USE_MEDIA_PLAYER
#include "esphome/components/media_player/media_player.h"
#endif
#include "lvgl_pointer_probe.h"
#include <string_view>

namespace esphome::wifi {
struct FixtureNetwork {
  bool connected{true};
  bool is_connected() const { return connected; }
  int wifi_rssi() const { return -40; }
};
inline FixtureNetwork fixture_network;
inline FixtureNetwork *global_wifi_component = &fixture_network;
}  // namespace esphome::wifi

namespace esphome::ui_fixture {

// Only the GIF playback boundary is needed by the production page transition.
struct UiIdleAnimation {
  uint32_t stops{0};
  void stop() { ++this->stops; }
};

inline uint32_t voip_action_writes{0};
inline uint32_t dial_requests{0};
inline uint32_t stop_requests{0};
inline std::string last_dial_target;
class UiPhone {
 public:
  bool idle{true};
  bool ringing{false};
  bool calling{false};
  bool in_call{false};
  std::string peer_name{"Casa"};
  std::string selected_name{"Other contact"};
  std::string get_active_peer_name() const { return this->peer_name; }
  std::string get_current_destination() const { return this->selected_name; }
  bool is_idle() const { return this->idle; }
  bool is_active() const { return !this->idle; }
  bool is_ringing() const { return this->ringing; }
  bool is_calling() const { return this->calling; }
  bool is_in_call() const { return this->in_call; }
  bool can_send_dtmf() const { return this->in_call; }
  bool send_dtmf(char) {
    if (!this->can_send_dtmf()) return false;
    ++voip_action_writes;
    return true;
  }
  void call_toggle() { ++voip_action_writes; }
  void stop() {
    if (!this->is_active()) return;
    ++stop_requests;
    ++voip_action_writes;
    this->idle = true;
    this->ringing = this->calling = this->in_call = false;
  }
  bool call_mailbox() { ++voip_action_writes; return true; }

#ifdef USE_ESPHOME_VOIP_REGISTRATION
  // The host records requests separately from the phone's authoritative callback.
  uint32_t selection_requests{0};
  std::string requested_line;
  bool set_preferred_line(const std::string &id) {
    ++selection_requests;
    requested_line = id;
    return true;
  }
  size_t get_account_summaries(voip_stack::SipAccountSummaries &out) const {
    out = lines_;
    return line_count_;
  }
  template<typename F> void add_on_account_changed_callback(F &&callback) {
    account_changed_.add(std::forward<F>(callback));
  }
  void publish_accounts(std::initializer_list<voip_stack::SipAccountSummary> lines) {
    assert(lines.size() <= lines_.size());
    lines_ = {};
    line_count_ = lines.size();
    std::copy(lines.begin(), lines.end(), lines_.begin());
    account_changed_.call("");
  }

 protected:
  size_t line_count_{2};
  voip_stack::SipAccountSummaries lines_{{
      {"ha", "Test", true, voip_stack::RegistrationState::REGISTERED, 200, true},
      {"office", "Daniele", false, voip_stack::RegistrationState::FAILED, 0},
  }};
  CallbackManager<void(const std::string &)> account_changed_;
#endif
};

// The UI consumes renderer readiness, not decoder or RTP internals.
class UiVideo {
 public:
  bool remote_frame{false};
  bool has_remote_frame() const { return this->remote_frame; }
};

class UiVoiceAssistant {
 public:
  bool running{false};
  bool continuous{false};
  bool is_running() const { return this->running; }
  bool is_continuous() const { return this->continuous; }
};

class UiRuntime {
 public:
  bool timer_ringing{false};
  bool no_ha{false};
  bool is_activity_active(std::string_view name) const {
    return (name == "timer_ringing" && timer_ringing) || (name == "no_ha" && no_ha);
  }
};

template<typename... Ts> class UiDialAction : public Action<Ts...> {
 public:
  TEMPLATABLE_VALUE(std::string, target)
  void play(const Ts &...x) override {
    ++dial_requests;
    last_dial_target = this->target_.value(x...);
  }
};
template<typename... Ts> class UiVoipAction : public Action<Ts...> {
 public:
  void play(const Ts &...) override { ++voip_action_writes; }
};
template<typename... Ts> class UiStopAction : public Action<Ts...>, public Parented<UiPhone> {
 public:
  void play(const Ts &...) override { this->parent_->stop(); }
};

// A data owner for exercising the public media-player UI contract. It has no
// audio, SIP, HA or transport implementation and never opens a device.
#ifdef USE_MEDIA_PLAYER
class UiPlayer : public Component, public media_player::MediaPlayer {
 public:
  uint32_t writes{0};
  bool accept_writes{true};
  media_player::MediaPlayerTraits get_traits() override { return {}; }
  void setup() override {
    this->state = media_player::MEDIA_PLAYER_STATE_IDLE;
    this->volume = 1.0f;
    this->publish_state();
  }

 protected:
  void control(const media_player::MediaPlayerCall &call) override {
    ++this->writes;
    if (this->accept_writes && call.get_volume().has_value())
      this->volume = *call.get_volume();
    this->publish_state();
  }
};

#endif  // USE_MEDIA_PLAYER

}  // namespace esphome::ui_fixture
