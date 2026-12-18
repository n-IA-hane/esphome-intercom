"""Run production cancellation methods and relevant loop branches on the host."""

from pathlib import Path
import os
import subprocess

import pytest

from tests.test_voice_assistant_idle_runtime import block


ROOT = Path(__file__).resolve().parents[1]
CASES = (
    "queued_url_finishes_without_playback_timeout",
    "stop_microphone_keeps_response_owner_until_both_channels_stop",
    "stopping_microphone_keeps_response_owner",
    "playing_waits_for_player_completion",
    "repeated_stop_does_not_duplicate_completion",
    "streaming_tts_still_signals_home_assistant",
    "missing_player_does_not_finish_unowned_response",
    "idle_callback_restart_keeps_new_desired_state",
    "refused_stop_recovers_after_local_idle",
    "run_end_retires_unsent_stop",
    "unsubscribe_retires_unsent_stop_before_reconnect",
    "restart_waits_for_retry_and_run_end",
    "missing_run_end_cannot_stall_restart",
    "local_end_timeout_keeps_unsent_stop",
    "repeated_tts_cancel_retries_a_single_stop",
    "unblocked_mic_stop_allows_immediate_restart",
)


def cancellation_program():
    component = ROOT / "esphome/components/voice_assistant"
    cpp = (component / "voice_assistant.cpp").read_text()
    header = (component / "voice_assistant.h").read_text()
    methods = [
        block(cpp, signature)
        for signature in (
            "void VoiceAssistant::request_stop() {",
            "void VoiceAssistant::cancel_response_() {",
            "bool VoiceAssistant::try_send_stop_() {",
            "void VoiceAssistant::signal_stop_() {",
            "void VoiceAssistant::set_state_(State state) {",
            "void VoiceAssistant::set_state_(State state, State desired_state) {",
            "void VoiceAssistant::set_state_after_mic_stop_(State state) {",
            "void VoiceAssistant::end_session_() {",
            "void VoiceAssistant::end_run_() {",
            "void VoiceAssistant::request_start(bool continuous, bool silence_detection) {",
        )
    ]
    # Only the optional wake word audio build uses subscription flags.
    methods.extend((
        '#pragma GCC diagnostic push\n#pragma GCC diagnostic ignored "-Wunused-parameter"',
        block(cpp, "void VoiceAssistant::client_subscription("),
        "#pragma GCC diagnostic pop",
    ))
    branches = "\n".join(
        f"case State::{state}: " + block(cpp, f"case State::{state}: {{", False)
        for state in ("IDLE", "START_MICROPHONE", "STARTING_MICROPHONE", "START_PIPELINE",
                      "STOP_MICROPHONE", "STOPPING_MICROPHONE", "STREAMING_RESPONSE", "RESPONSE_FINISHED")
    )
    loop = block(cpp, "void VoiceAssistant::loop() {", False)
    before_switch = loop[1:loop.index("  switch (this->state_)")]
    run_end = block(cpp, "case api::enums::VOICE_ASSISTANT_RUN_END: {", False)
    enums = "\n".join(block(header, f"enum class {name}") + ";" for name in ("State", "MediaPlayerResponseState", "StopDelivery"))
    return r'''
#include <cstdint>
#include <cstring>
#include <functional>
#include <iostream>
#include <string>
#include <vector>
#define USE_MEDIA_PLAYER
#define ESP_LOGD(...) discard_log(__VA_ARGS__)
#define ESP_LOGE(...) discard_log(__VA_ARGS__)
#define ESP_LOGW(...) discard_log(__VA_ARGS__)
#define ESP_LOGI(...) discard_log(__VA_ARGS__)
#define LOG_STR(x) (x)
#define API_LOG_MSG_DROPPED(...) discard_log(__VA_ARGS__)
#define LOG_STR_ARG(x) (x)
template<typename... Args> void discard_log(Args&&...) {}
constexpr const char *TAG = "voice_assistant";
constexpr uint32_t RUN_END_TIMEOUT_ID=5, RUN_END_TIMEOUT_MS=2000;
constexpr uint32_t RESET_CONVERSATION_TIMEOUT_ID=0;
constexpr uint32_t PLAYBACK_TIMEOUT_ID=1, PLAYBACK_STALL_TIMEOUT_MS=5000;
''' + enums + r'''
struct StateStrings { static const char *get_log_str(State) { return "state"; } };
struct Clock { uint32_t now=0; uint32_t get_loop_component_start_time() { return now; } } App;
using StringRef=std::string;
namespace socket { constexpr unsigned SOCKADDR_STR_LEN=64; }
struct Client;
namespace api {
using APIConnection=Client;
namespace enums { constexpr unsigned VOICE_ASSISTANT_REQUEST_USE_WAKE_WORD=1,VOICE_ASSISTANT_REQUEST_USE_VAD=2; }
struct VoiceAssistantAudioSettings { int noise_suppression_level=0,auto_gain=0; float volume_multiplier=1; };
struct VoiceAssistantRequest {
  bool start=true; std::string conversation_id,wake_word_phrase; unsigned flags=0; VoiceAssistantAudioSettings audio_settings;
};
struct VoiceAssistantAnnounceFinished { bool success = false; };
}
namespace media_player { constexpr int MEDIA_PLAYER_COMMAND_STOP=1; }
struct Client {
  unsigned attempts=0,stops=0,starts=0,finishes=0;
  bool blocked=false;
  const char *get_name(){return "HA";}
  const char *get_peername_to(char *){return "HA";}
  bool send_message(const api::VoiceAssistantRequest &msg) {
    if(msg.start) {++starts; return true;}
    ++attempts;
    if(blocked) return false;
    ++stops; return true;
  }
  bool send_message(const api::VoiceAssistantAnnounceFinished &msg) { finishes += msg.success; return true; }
};
struct Player {
  unsigned stops=0;
  struct Call {
    Player *owner; int command=0; bool announcement=false;
    Call &set_command(int value) { command=value; return *this; }
    Call &set_announcement(bool value) { announcement=value; return *this; }
    void perform() { if (announcement && command==media_player::MEDIA_PLAYER_COMMAND_STOP) ++owner->stops; }
  };
  Call make_call() { return {this}; }
};
struct Mic {
  bool running=true, stopped=false;
  bool is_running() { return running; }
  bool is_stopped() { return stopped; }
  void start() { running=true;stopped=false; }
  void stop() { running=false; }
};
struct Trigger {
  unsigned count=0; std::function<void()> callback;
  void trigger() { ++count; if(callback) callback(); }
  void trigger(const char *,const char *) { ++count; }
};
struct VoiceAssistant {
  State state_=State::STREAMING_RESPONSE, desired_state_=State::STREAMING_RESPONSE;
  MediaPlayerResponseState media_player_response_state_=MediaPlayerResponseState::URL_SENT;
  bool continuous_=false, continue_conversation_=false, silence_detection_=false;
  bool end_pending_=false, run_active_=false, started_streaming_tts_=false;
  StopDelivery stop_delivery_=StopDelivery::NONE;
  uint32_t retried_stop_at_=0;
  bool use_wake_word_=false;
  int noise_suppression_level_=0,auto_gain_=0;
  float volume_multiplier_=1;
  uint32_t conversation_timeout_=0;
  std::string conversation_id_,wake_word_;
  uint8_t dest_addr_[16]{};
  Player player; Player *media_player_=&player;
  Client client; Client *api_client_=&client;
  Mic mic, mic2; Mic *mic_source_=&mic, *mic_source2_=nullptr;
  Trigger idle_trigger_,end_trigger_,error_trigger_,client_disconnected_trigger_,client_connected_trigger_;
  bool playback_timeout_active=true;
  unsigned watchdogs=0;
  std::vector<std::function<void()>> deferred;
  void request_stop(); void cancel_response_(); void signal_stop_(); bool try_send_stop_();
  void set_state_(State state); void set_state_(State state, State desired_state);
  void set_state_after_mic_stop_(State state); void end_session_();
  void request_start(bool continuous, bool silence_detection);
  void client_subscription(Client *,bool,uint32_t);
  void end_run_();
  bool allocate_buffers_(){return true;}
  bool status_has_error(){return false;}
  void status_clear_error(){}
  void status_set_error(const char *){}
  void deallocate_buffers_(){}
  void clear_buffers_(){}
  void reset_conversation_id(){}
  template<class F> void defer(F callback) { deferred.push_back(callback); }
  template<class F> void set_timeout(uint32_t, uint32_t, F) {}
  void cancel_timeout(uint32_t id) { if(id==PLAYBACK_TIMEOUT_ID) playback_timeout_active=false; }
  void start_playback_timeout_(uint32_t) { ++watchdogs; }
  void run_end(){ switch(0){ case 0: ''' + run_end + r''' } }
  void loop() { ''' + before_switch + r''' switch(state_) {
''' + branches + r'''
    default: break;
  } }
};
''' + "\n".join(methods) + r'''
int main() {
  unsigned failed=0;
  auto check=[&](const char *name, bool ok) { std::cout<<(ok?"PASS ":"FAIL ")<<name<<"\n"; failed+=!ok; };
  {
    VoiceAssistant va; va.request_stop(); va.loop(); va.loop();
    check("queued_url_finishes_without_playback_timeout",va.state_==State::IDLE &&
          va.media_player_response_state_==MediaPlayerResponseState::IDLE &&
          !va.playback_timeout_active && va.client.finishes==1 && va.player.stops==1 && va.idle_trigger_.count==1);
  }
  {
    VoiceAssistant va; va.state_=State::STOP_MICROPHONE; va.mic_source2_=&va.mic2;
    va.request_stop(); va.loop();
    bool waiting=va.state_==State::STOPPING_MICROPHONE && va.desired_state_==State::STREAMING_RESPONSE &&
                 va.client.finishes==0 && va.idle_trigger_.count==0;
    va.mic.stopped=true; va.loop(); waiting &= va.state_==State::STOPPING_MICROPHONE;
    va.mic2.stopped=true; va.loop(); va.loop(); va.loop();
    check("stop_microphone_keeps_response_owner_until_both_channels_stop",waiting &&
          va.state_==State::IDLE && va.client.finishes==1 && !va.playback_timeout_active && va.idle_trigger_.count==1);
  }
  {
    VoiceAssistant va; va.state_=State::STOPPING_MICROPHONE; va.request_stop(); va.loop();
    bool waiting=va.state_==State::STOPPING_MICROPHONE && va.desired_state_==State::STREAMING_RESPONSE;
    va.mic.stopped=true; va.loop(); va.loop(); va.loop();
    check("stopping_microphone_keeps_response_owner",waiting && va.state_==State::IDLE &&
          va.client.finishes==1 && !va.playback_timeout_active);
  }
  {
    VoiceAssistant va; va.media_player_response_state_=MediaPlayerResponseState::PLAYING;
    va.request_stop(); va.loop();
    bool waiting=va.state_==State::STREAMING_RESPONSE && va.client.finishes==0 && va.watchdogs==1;
    // The player boundary reports completion after its asynchronous STOP.
    va.media_player_response_state_=MediaPlayerResponseState::FINISHED; va.loop(); va.loop();
    check("playing_waits_for_player_completion",waiting && va.state_==State::IDLE && va.client.finishes==1);
  }
  {
    VoiceAssistant va; va.request_stop(); va.request_stop(); va.loop(); va.loop(); va.request_stop(); va.loop();
    check("repeated_stop_does_not_duplicate_completion",va.client.finishes==1 && va.idle_trigger_.count==1);
  }
  {
    VoiceAssistant va; va.started_streaming_tts_=true; va.request_stop();
    bool stopped=va.client.stops==1; va.loop(); va.loop();
    check("streaming_tts_still_signals_home_assistant",stopped && va.client.finishes==1 && va.state_==State::IDLE);
  }
  {
    VoiceAssistant va; va.media_player_=nullptr; va.cancel_response_();
    check("missing_player_does_not_finish_unowned_response",va.media_player_response_state_==MediaPlayerResponseState::URL_SENT &&
          va.player.stops==0 && va.client.finishes==0 && va.client.stops==0);
  }
  {
    VoiceAssistant va; va.idle_trigger_.callback=[&]() { va.request_start(false,true); };
    va.request_stop(); va.loop(); va.loop();
    check("idle_callback_restart_keeps_new_desired_state",va.state_==State::START_MICROPHONE &&
          va.desired_state_==State::START_PIPELINE && va.client.finishes==1 && va.idle_trigger_.count==1);
  }
  auto listening=[](VoiceAssistant &va) {
    va.state_=va.desired_state_=State::STREAMING_MICROPHONE;
    va.run_active_=va.end_pending_=true;
    va.client.blocked=true;
    va.request_stop();
    va.loop();va.mic.stopped=true;va.loop();
  };
  {
    VoiceAssistant va; listening(va);
    const bool local_idle=va.state_==State::IDLE && !va.mic.running && va.idle_trigger_.count==1;
    va.request_stop();va.loop();
    const auto waiting=va.client.attempts;
    va.client.blocked=false;va.loop();va.loop();va.loop();
    check("refused_stop_recovers_after_local_idle",local_idle && waiting==4 && va.client.stops==1 &&
          va.client.attempts==waiting+1 && va.idle_trigger_.count==1);
  }
  {
    VoiceAssistant va; listening(va); va.run_end();
    va.client.blocked=false;va.loop();va.loop();
    check("run_end_retires_unsent_stop",va.client.stops==0 && !va.run_active_);
  }
  {
    VoiceAssistant va; listening(va);
    va.client_subscription(&va.client,false,0);
    va.client.blocked=false;
    // The allocator may reuse the API connection's address.
    va.client_subscription(&va.client,true,0);
    va.request_start(false,true);va.loop();va.loop();va.loop();
    check("unsubscribe_retires_unsent_stop_before_reconnect",va.client.stops==0 && va.client.starts==1);
  }
  for(bool ended:{true,false}) {
    VoiceAssistant va;
    va.idle_trigger_.callback=[&]() {va.request_start(false,true);};
    listening(va);
    App.now=UINT32_MAX-900;
    for(unsigned i=0;i<5;++i)va.loop();
    const bool blocked=va.client.starts==0 && va.client.stops==0 && !va.mic.running;
    va.client.blocked=false;va.loop();
    for(unsigned i=0;i<5;++i)va.loop();
    const bool sent=va.client.stops==1 && va.client.starts==0;
    if(ended)va.run_end();
    else App.now+=RUN_END_TIMEOUT_MS;
    for(unsigned i=0;i<5;++i)va.loop();
    check(ended?"restart_waits_for_retry_and_run_end":"missing_run_end_cannot_stall_restart",
          blocked && sent && va.client.stops==1 && va.client.starts==1 &&
          va.state_==State::STARTING_PIPELINE && va.idle_trigger_.count==1);
  }
  {
    VoiceAssistant va; listening(va);
    App.now+=RUN_END_TIMEOUT_MS;
    va.end_session_();  // Local on_end timer elapsed without an actual RUN_END.
    va.loop();va.client.blocked=false;va.loop();va.run_end();va.loop();
    check("local_end_timeout_keeps_unsent_stop",va.client.stops==1 && va.deferred.size()==1);
  }
  {
    VoiceAssistant va; va.started_streaming_tts_=true;
    va.client.blocked=true;va.request_stop();va.request_stop();
    const bool coalesced=va.client.attempts==1;
    va.loop();va.loop();va.client.blocked=false;va.loop();va.loop();
    check("repeated_tts_cancel_retries_a_single_stop",coalesced && va.client.stops==1 &&
          va.state_==State::IDLE && va.idle_trigger_.count==1);
  }
  {
    VoiceAssistant va;
    va.state_=va.desired_state_=State::STREAMING_MICROPHONE;
    va.idle_trigger_.callback=[&]() {va.request_start(false,true);};
    va.request_stop();va.loop();va.mic.stopped=true;va.loop();
    va.loop();va.loop();va.loop();
    check("unblocked_mic_stop_allows_immediate_restart",va.client.attempts==1 && va.client.stops==1 &&
          va.client.starts==1 && va.state_==State::STARTING_PIPELINE);
  }
  return failed?1:0;
}
'''


@pytest.fixture(scope="module")
def cancellation_results(tmp_path_factory):
    directory = tmp_path_factory.mktemp("voice-assistant-cancel")
    source = directory / "cancellation.cpp"
    binary = directory / "cancellation"
    source.write_text(cancellation_program())
    compiled = subprocess.run(
        ["c++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-O1",
         "-fsanitize=address,undefined", "-fno-omit-frame-pointer", str(source), "-o", str(binary)],
        capture_output=True, text=True, timeout=60,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    result = subprocess.run(
        [str(binary)], capture_output=True, text=True,
        env={**os.environ, "ASAN_OPTIONS": "detect_leaks=0"}, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == len(CASES), result.stdout
    return lines


@pytest.mark.parametrize("case", CASES)
def test_voice_assistant_cancel_response(cancellation_results, case):
    assert "PASS " + case in cancellation_results
