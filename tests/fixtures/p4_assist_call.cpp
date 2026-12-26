// Compile the native P4 presentation lambdas against real LVGL screens and groups.
#include "lvgl.h"
#include <algorithm>
#include <array>
#include <cassert>
#include <cstring>
#include <string>

#define id(x) x
PROFILE_CONSTANTS
constexpr bool portrait = IS_PORTRAIT;

namespace wifi {
struct WiFi { bool is_connected() const { return true; } } connected;
auto *global_wifi_component = &connected;
}
struct Runtime {
  bool responding = false;
  bool is_activity_active(const char *name) const { return responding && !strcmp(name, "va_responding"); }
} runtime;
struct Phone {
  std::string state = "idle", digits;
  bool is_idle() const { return state == "idle"; }
  bool is_active() const { return !is_idle(); }
  bool is_in_call() const { return state == "in_call"; }
  bool can_send_dtmf() const { return is_in_call(); }
  std::string get_state_str() const { return state; }
  std::string get_active_peer_name() const { return "Nest"; }
  void send_dtmf(char digit) { digits += digit; }
} phone;
struct Model {
  bool is_enabled() const { return false; }
  std::string get_wake_word() const { return ""; }
};
struct Wake { std::array<Model *, 0> get_wake_words() const { return {}; } } mww;
struct Control { bool state = false; } mute, speaker_mute, dnd_switch;
struct Text { std::string state; void publish_state(std::string value) { state = value; } } text_response, text_request;
struct Adapter {
  void operator()() {}
  void execute() {}
  void pause() {}
  void stop() {}
  void refresh() {}
} sync_avatar, apply_media_artwork, apply_main_layout, ai_animation_loop, idle_anim,
  contacts_list_view, ui_call_ended, update_call_idle_labels, update_ic_idle_labels;
struct Mood {
  int *src{};
  int *get_src() const { return src; }
  void set_src(int *next) { src = next; }
} mood_bg;
int neutral, happy, angry;
auto *mood_neutral = &neutral, *mood_happy = &happy, *mood_angry = &angry;
int ui_state, voice_assistant_phase, current_mode, previous_mode, runtime_visual_source;
bool runtime_response_text_ready, runtime_ui_call_session_active, call_ended_active, voip_keypad_visible;
std::string runtime_rendered_page, peer_name, voip_dial_buffer;
std::array<int, 12> main_layout{};
struct Page { lv_obj_t *obj; } main_screen, settings, offline, disconnected, alarm, keypad;
auto *main_page = &main_screen, *settings_p4_page = &settings, *no_wifi_page = &offline, *no_ha_page = &disconnected,
     *timer_finished_page = &alarm, *sip_in_call_keypad_page = &keypad;
lv_obj_t *weather_tile, *voip_tile, *top_tileview, *va_idle_group, *va_listening_group, *va_thinking_group,
    *va_replying_group, *va_error_group, *va_muted_group, *call_idle_group, *call_in_call_group, *call_ended_group,
    *call_ringing_in_group, *call_ringing_out_group, *call_keypad_group, *quick_mic_mute_btn, *quick_speaker_mute_btn,
    *quick_dnd_btn, *call_keypad_action_button, *thinking_text_label, *replying_text_label, *va_wake_word_label,
    *call_ringing_in_peer_label, *call_ringing_out_peer_label, *call_in_call_peer_label, *call_ringing_out_status_label,
    *call_keypad_action_label, *call_keypad_value_label, *quick_mic_mute_label, *quick_speaker_mute_label,
    *quick_dnd_label, *call_ended_peer_label, *call_ended_reason_label;

// The host LVGL fixture omits the portrait tileview widget.
#undef lv_obj_set_tile_id
void lv_obj_set_tile_id(lv_obj_t *view, int x, int y, int) {
  assert(view == top_tileview && x == 1 && y == 0);
}
void draw();
struct Draw { void execute() { draw(); } void operator()() { draw(); } } draw_display;
// LVGL 9.6 deprecates the generic flag functions supported by both 9.5 and 9.6.
#pragma GCC diagnostic push
#pragma GCC diagnostic warning "-Wdeprecated-declarations"
PROFILE_ACTIONS

bool visible(lv_obj_t *group) { return !lv_obj_has_flag(group, LV_OBJ_FLAG_HIDDEN); }
#pragma GCC diagnostic pop
void render(int value) { ui_state = value; render_ui_state(); }
bool keypad_visible() {
  return portrait ? lv_screen_active() == keypad.obj : voip_keypad_visible && visible(call_keypad_group);
}
int main() {
  lv_init();
  auto *display = lv_display_create(160, 96);
  lv_display_set_default(display);
  main_screen.obj = lv_screen_active();
  keypad.obj = lv_obj_create(nullptr);
  for (auto **obj : {&weather_tile, &voip_tile, &top_tileview, &va_idle_group, &va_listening_group,
                     &va_thinking_group, &va_replying_group, &va_error_group, &va_muted_group, &call_idle_group,
                     &call_in_call_group, &call_ended_group, &call_ringing_in_group, &call_ringing_out_group,
                     &call_keypad_group, &quick_mic_mute_btn, &quick_speaker_mute_btn, &quick_dnd_btn,
                     &call_keypad_action_button})
    *obj = lv_obj_create(main_screen.obj);
  for (auto **label : {&thinking_text_label, &replying_text_label, &va_wake_word_label, &call_ringing_in_peer_label,
                       &call_ringing_out_peer_label, &call_in_call_peer_label, &call_ringing_out_status_label,
                       &call_keypad_action_label, &call_keypad_value_label, &quick_mic_mute_label,
                       &quick_speaker_mute_label, &quick_dnd_label, &call_ended_peer_label, &call_ended_reason_label})
    *label = lv_label_create(main_screen.obj);
  for (int initial : {0, 1}) for (bool content_first : {false, true}) {
    current_mode = initial;
    render(state_idle);
    phone.state = "in_call";
    ui_call_started();
    render(state_voip_in_call);
    assert(visible(call_in_call_group) && runtime_ui_call_session_active);
    render(state_listening);
    assert(visible(va_listening_group));
    render(state_thinking);
    assert(visible(va_thinking_group));
    runtime.responding = true;
    render(state_responding);
    tts_started(":-) Reply");
    assert(visible(va_replying_group) && !strcmp(lv_label_get_text(replying_text_label), "Reply"));
    // A higher-priority ringing display must not dispose of a live response.
    render(state_voip_ringing);
    assert(voice_assistant_phase == voice_assist_replying_phase_id);
    assert(runtime_response_text_ready && text_response.state == "Reply");
    render(state_responding);
    runtime.responding = false;
    if (content_first) va_ended();
    render(state_voip_in_call);
    if (!content_first) va_ended();
    assert(!visible(va_replying_group) && visible(va_idle_group));
    assert(voice_assistant_phase == voice_assist_idle_phase_id && text_response.state.empty());
    assert(visible(call_in_call_group) && !strcmp(lv_label_get_text(call_in_call_peer_label), "Nest"));
    assert(previous_mode == initial && runtime_ui_call_session_active);
    open_keypad();
    assert(keypad_visible());
    runtime.responding = true;
    render(state_responding);
    tts_started("Second reply");
    runtime.responding = false;
    render(state_voip_in_call);
    va_ended();
    assert(keypad_visible() && voice_assistant_phase == voice_assist_idle_phase_id);
    phone.digits.clear();
    key(0); key(10); key(11);
    assert(phone.digits == "10#");
    close_keypad();
    assert(!keypad_visible() && lv_screen_active() == main_screen.obj && visible(call_in_call_group));
    assert(visible(va_idle_group) && !visible(va_replying_group));
    open_keypad();
    phone.state = "idle";
    hangup("Nest", content_first ? "remote_hangup" : "local_hangup");
    render(state_idle);
    assert(!keypad_visible() && lv_screen_active() == main_screen.obj && visible(call_ended_group));
    assert(!runtime_ui_call_session_active && current_mode == initial);
    expire_notice();
    assert(visible(call_idle_group) && !visible(call_ended_group));
  }
  lv_display_delete(display);
  lv_deinit();
}
