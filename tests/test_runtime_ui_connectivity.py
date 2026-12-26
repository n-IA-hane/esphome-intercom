"""Run the production UI/connectivity lambdas against lifecycle regressions.

Only ESPHome/LVGL adapters are replaced. Decision bodies are loaded from the
shipped packages, so these checks cannot pass against a separate target model.
"""

from pathlib import Path
import re
import subprocess

import pytest
import yaml

from tests.native_profile import profile as native_profile, action_id
from tests.runtime_observer_fixture import runtime_root, source_event_body


ROOT = Path(__file__).resolve().parents[1]
PROFILES = (
    "full-experience/single-bus/spotpear-ball-v2-full-afe.yaml",
    "full-experience/single-bus/waveshare-p4-touch-full-afe-portrait.yaml",
    "full-experience/single-bus/waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml",
    "experimental/waveshare-s3-touch-lcd-1.85c/waveshare-s3-touch-lcd-1.85c-box-full-afe.yaml",
)


class PackageLoader(yaml.SafeLoader):
    pass


def _tagged(loader, _tag, node):
    if isinstance(node, yaml.ScalarNode):
        return loader.construct_scalar(node)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    return loader.construct_mapping(node)


PackageLoader.add_multi_constructor("!", _tagged)


def _load(relative):
    return yaml.load((ROOT / relative).read_text(), Loader=PackageLoader)


def _scripts(package):
    return {item["id"]: item for item in package["script"]}


@pytest.fixture(scope="module")
def regression_binary(tmp_path_factory):
    projection = _scripts(_load("packages/features/presentation/phase.yaml"))
    projection |= _scripts(_load("packages/features/voip/presentation/lifecycle.yaml"))
    connectivity = _load("packages/runtime/ha_connectivity.yaml")
    assert connectivity["runtime_controller"]["observe"]["api"] is True
    assert "script" not in connectivity and connectivity["api"] == {}
    voip_callbacks = _load("packages/voip/full_runtime_callbacks.yaml")["voip_stack"]
    substitutions = _load("packages/runtime/presentation_globals.yaml")["substitutions"]
    substitutions |= _load("yamls/" + PROFILES[0])["substitutions"]

    def expand(source):
        return re.sub(r"\$\{([^}]+)\}", lambda match: substitutions[match[1]], source)

    phase = expand(projection["runtime_project_ui_phase"]["then"][0]["lambda"])
    begin = projection["runtime_ui_call_begin"]["then"]
    assert begin[0] == {"script.stop": "ui_call_ended"}
    end = projection["runtime_ui_call_end"]["then"][0]["lambda"]
    terminal_guards = {}
    for callback in ("on_hangup", "on_call_failed"):
        guarded = voip_callbacks[callback][0]["if"]
        assert guarded["then"][0]["script.execute"]["id"] == "ui_call_ended"
        # The package now uses the native condition instead of a YAML lambda.
        assert guarded["condition"] == {"not": {"voip_stack.is_active": None}}
        terminal_guards[callback] = "return !phone.is_active();"

    constants = "\n".join(
        f"constexpr int {key} = {value};"
        for key, value in substitutions.items()
        if key.startswith("ui_state_") or key.startswith("voice_assist_")
    )
    source = '#include "' + str(runtime_root() / "tests/fixtures/api/api_server.h") + '"\n'
    source += r"""
#include <cassert>
#include <cstdint>
#include <cstring>
#include <functional>
#include <string>
#include <vector>
#define USE_RUNTIME_CONTROLLER_API
#define id(name) name
namespace api=esphome::api;
api::APIServer api_server;
int ui_state=0, voice_assistant_phase=0, current_mode=0, previous_mode=0;
int runtime_visual_source=0;
bool runtime_response_text_ready=false, runtime_ui_call_session_active=false;
bool call_ended_active=false;
struct Switch { bool state=false; } mute;
struct Phone { bool active=false; bool is_active() const { return active; } } phone;
struct Script {
  int starts=0, stops=0; bool running=false;
  void execute() { ++starts; running=true; }
  void stop() { ++stops; running=false; }
  bool is_running() const { return running; }
};
Script apply_media_artwork, ui_call_ended, runtime_reconcile_ha_presence;
struct Runtime {
  std::vector<std::string> events;
  bool is_activity_active(const char *) const { return false; }
  void event(const char *name) { events.emplace_back(name); }
  void observe_event(const char *name) { event(name); }
} runtime;
std::function<void()> ha_timeout;
struct RuntimeNetworkObservers {
 Runtime *runtime_=&runtime; uint16_t api_clients_=0;
 void source_event(const char *, const std::string &);
 void publish_api_presence_();
 void cancel_timeout(const char *) { runtime_reconcile_ha_presence.stop(); }
 void set_timeout(const char *, unsigned ms, std::function<void()> fn) {
   assert(ms==250);ha_timeout=fn;runtime_reconcile_ha_presence.execute();
 }
} observer;
auto &g_ha_api_clients=observer.api_clients_;
struct MediaClip {} neutral;
MediaClip *mood_neutral=&neutral;
struct ClipPlayer {
  const MediaClip *source=nullptr;
  const MediaClip *get_src() const { return source; }
  void set_src(const MediaClip *value) { source=value; }
} mood_bg;
Script sync_avatar;
"""
    source += source_event_body()
    source += constants
    source += "\nvoid project() {\n" + phase + "\n}\n"
    source += (
        "void call_begin() { ui_call_ended.stop();\n" + begin[1]["lambda"] + "\n}\n"
    )
    source += "void call_end() {\n" + end + "\n}\n"
    source += (
        'void update_ha(std::string client_info, bool connected) { '
        'if (connected) { api_server.accept(client_info)->authenticated=true; } '
        'else { for (const auto &client : api_server.active_clients()) { '
        'if (client->name_==client_info) { api_server.remove(client.get()); break; } } } '
        'observer.source_event(connected ? "api_connected" : "api_disconnected", client_info); }\n'
    )
    for callback, guard in terminal_guards.items():
        source += f"bool accept_{callback}() {{\n{guard}\n}}\n"
    source += r"""
void expire_ha_grace() {
  if (!runtime_reconcile_ha_presence.running) return;
  runtime_reconcile_ha_presence.running=false;
  ha_timeout();
}
int main(int argc, char **argv) {
  assert(argc==2);
  api::global_api_server=&api_server;
  const std::string test=argv[1];
  if (test=="projection") {
    // Completion and reconnect project their current snapshot, even when the
    // previous local phase was replying. No media-state reconstruction here.
    ui_state=ui_state_va_replying; project();
    assert(voice_assistant_phase==voice_assist_replying_phase_id);
    ui_state=ui_state_idle; runtime_response_text_ready=true; project();
    assert(voice_assistant_phase==voice_assist_idle_phase_id);
    assert(!runtime_response_text_ready && mood_bg.get_src()==mood_neutral);
    ui_state=ui_state_no_va; project();
    assert(voice_assistant_phase==voice_assist_not_ready_phase_id);
    ui_state=ui_state_va_listening; current_mode=1; project();
    assert(voice_assistant_phase==voice_assist_listening_phase_id && current_mode==0);
    ui_state=ui_state_va_thinking; project();
    assert(voice_assistant_phase==voice_assist_thinking_phase_id);
    // A cleanup/projection request cannot turn a new listening/thinking turn idle.
    project(); assert(voice_assistant_phase==voice_assist_thinking_phase_id);
    ui_state=ui_state_spk_muted; project();
    assert(voice_assistant_phase==voice_assist_idle_phase_id);
    ui_state=ui_state_media; project();
    assert(apply_media_artwork.starts==1);
    mute.state=true; project();
    assert(voice_assistant_phase==voice_assist_muted_phase_id);
  } else if (test=="call") {
    current_mode=0; previous_mode=1; call_ended_active=true; ui_call_ended.running=true;
    call_begin(); assert(previous_mode==0 && current_mode==1);
    assert(!call_ended_active && !ui_call_ended.running);
    // Calling -> remote ringing -> in call must preserve the original mode.
    call_begin(); call_begin(); assert(previous_mode==0);
    call_end(); assert(current_mode==0 && !runtime_ui_call_session_active);
    call_ended_active=true; ui_call_ended.running=true;
    // New call invalidates the old delayed overlay; a user-selected call mode
    // also survives the next call's completion.
    current_mode=1; call_begin(); assert(previous_mode==1 && !call_ended_active);
    assert(!ui_call_ended.running);
    call_end(); call_end(); assert(current_mode==1);
  } else if (test=="ha") {
    update_ha("ESPHome Logs 2026.9",true);
    update_ha("ESPHome Dashboard",true);
    update_ha("ESPHome Web",true);
    update_ha("",true);
    assert(g_ha_api_clients==0 && runtime.events.empty());
    update_ha("Home Assistant 2026.9",true);
    update_ha("Home Assistant secondary",true);
    assert(g_ha_api_clients==2 && runtime.events.back()=="ha_connected");
    update_ha("Home Assistant 2026.9",false); expire_ha_grace();
    assert(g_ha_api_clients==1 && runtime.events.back()=="ha_connected");
    // The log client is still connected; the final HA disconnect must win.
    update_ha("Home Assistant secondary",false); expire_ha_grace();
    assert(g_ha_api_clients==0 && runtime.events.back()=="ha_disconnected");
    const auto before=runtime.events.size();
    update_ha("ESPHome Logs 2026.9",false); expire_ha_grace();
    assert(runtime.events.size()==before);
    update_ha("Home Assistant 2026.9",true);
    update_ha("Home Assistant 2026.9",false);
    update_ha("Home Assistant 2026.9",true); expire_ha_grace();
    assert(g_ha_api_clients==1 && runtime.events.back()=="ha_connected");
  } else if (test=="late_call_end") {
    current_mode=0; call_begin(); phone.active=true;
    // An old deferred hangup/failure must not restore mode or create an Ended
    // overlay after the next call has become active.
    if (accept_on_hangup()) call_end();
    if (accept_on_call_failed()) call_end();
    assert(current_mode==1 && runtime_ui_call_session_active);
    phone.active=false;
    assert(accept_on_hangup() && accept_on_call_failed());
    call_end(); assert(current_mode==0 && !runtime_ui_call_session_active);
  } else { return 2; }
}
"""
    work = tmp_path_factory.mktemp("runtime_ui_connectivity")
    cpp = work / "regressions.cpp"
    cpp.write_text(source)
    binary = work / "regressions"
    subprocess.run(
        [
            "g++",
            "-std=c++17",
            "-Wall",
            "-Wextra",
            "-Werror",
            str(cpp),
            "-o",
            str(binary),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return binary


@pytest.mark.parametrize("scenario", ["projection", "call", "ha", "late_call_end"])
def test_runtime_lifecycle_regressions(regression_binary, scenario):
    subprocess.run(
        [str(regression_binary), scenario], check=True, capture_output=True, text=True
    )


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.timeout(240)
def test_lvgl_profiles_delegate_semantics_to_common_adapter(profile):
    config = native_profile("yamls/" + profile)
    scripts = _scripts(config)
    assert "runtime_project_ui_phase" in scripts
    assert action_id(scripts["render_ui_state"]["then"][0], "script.execute") == "runtime_project_ui_phase"
    assert action_id(scripts["ui_call_started"]["then"][0], "script.execute") == "runtime_ui_call_begin"
    assert action_id(scripts["ui_call_ended"]["then"][0], "script.execute") == "runtime_ui_call_end"

    # Hooks may update response content, but no board automation may assign a
    # semantic VA phase or resurrect MWW from a screen redraw.
    actions = yaml.safe_dump([script for script in config["script"] if script["id"] != "runtime_project_ui_phase"])
    assert not re.search(r"id\(voice_assistant_phase\)\s*=(?!=)", actions)
    assert not re.search(r"globals\.set:\n\s+id: voice_assistant_phase", actions)
    assert "start_mww_when_ready" not in yaml.safe_dump(scripts["draw_display"])
    assert "api::global_api_server->is_connected()" not in yaml.safe_dump(
        scripts["draw_display"]
    )
    alias = scripts["set_idle_or_mute_phase"]["then"]
    assert len(alias) == 1
    assert action_id(alias[0], "script.execute") == "runtime_project_ui_phase"


@pytest.mark.parametrize("profile", [
    PROFILES[0],
    "full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml",
], ids=["spotpear-240", "ws3-360"])
@pytest.mark.timeout(240)
def test_round_assist_returns_to_the_connected_call(profile, tmp_path):
    """Run each composed phase, call lifecycle and page selector, including redraws."""
    config = native_profile(profile)
    scripts = _scripts(config)
    render = scripts["render_ui_state"]["then"]
    assert action_id(render[0], "script.execute") == "runtime_project_ui_phase"
    assert action_id(render[-1], "script.execute") == "draw_display"
    project = scripts["runtime_project_ui_phase"]["then"][0]["lambda"]
    phone_step = "\n".join(step["lambda"] for step in render[1:-1] if "lambda" in step)
    draw = scripts["draw_display"]["then"][0]["lambda"]
    # Stop at the actual LVGL handoff. No animation, SPI or widget mocks
    # participate in the board's decision about which page to display.
    draw = draw[:draw.index("id(runtime_rendered_page) = page_name;")]
    idle_hook, = (step["lambda"] for step in config["voice_assistant"]["on_idle"] if "lambda" in step)
    pages = sorted(set(re.findall(r"id\((\w+_page)\)->obj", draw)))
    begin = scripts["runtime_ui_call_begin"]["then"][1]["lambda"]
    end = scripts["runtime_ui_call_end"]["then"][0]["lambda"]
    close_keypad = scripts["ui_call_ended"]["then"][1]["lambda"]
    cleanup = scripts["ui_va_end"]["then"][0]["globals.set"]
    assert cleanup["id"] == "runtime_response_text_ready"
    constants = "\n".join(f"constexpr int {key} = {value};" for key, value in config["substitutions"].items()
                          if key.startswith(("ui_state_", "voice_assist_")))
    source = r"""
#include <cassert>
#include <string>
#include <vector>
#define id(name) name
struct lv_obj_t { lv_obj_t *obj=this; };
lv_obj_t *active_screen=nullptr;
lv_obj_t *lv_disp_get_scr_act(void *) {return active_screen;}
struct Voice {
  bool running=false;
  bool is_running() const {return running;}
  bool is_continuous() const {return false;}
} va;
struct DrawDisplay {
  void execute();
  void operator()() { execute(); }
} draw_display;
struct Phone {
  bool active=false;
  bool is_active() const { return active; }
  bool is_in_call() const { return active; }
  bool is_calling() const { return false; }
  bool is_ringing() const { return false; }
} phone;
struct Runtime {
  bool responding=false;
  bool is_activity_active(const std::string &name) const { return responding && name=="va_responding"; }
} runtime;
namespace wifi { struct Wifi { bool is_connected() const {return true;} } network, *global_wifi_component=&network; }
struct Video {bool has_remote_frame() const {return false;}} s3_video;
struct Switch {bool state=false;} mute;
struct Script {void execute() {}} sync_avatar,apply_media_artwork;
struct Clip {int *get_src() const {return nullptr;} void set_src(int *) {}} mood_bg;
int neutral=1,*mood_neutral=&neutral;
int ui_state=0, voice_assistant_phase=0, current_mode=0, previous_mode=0, runtime_visual_source=0;
bool runtime_response_text_ready=false, runtime_ui_call_session_active=false, call_ended_active=false;
bool settings_active=false, init_in_progress=false, voip_dialer_active=false;
int g_settings_index=0;
std::vector<lv_obj_t *> g_settings_pages;
std::string displayed;
"""
    source += constants + "\n"
    source += "\n".join(f"lv_obj_t {page}_obj, *{page}=&{page}_obj;" for page in pages)
    source += "\nvoid DrawDisplay::execute() {\n" + draw + "\nactive_screen=target; displayed=page_name;\n}\n"
    source += "void va_idle() { va.running=false;\n" + idle_hook + "\n}\n"
    source += "void render(int value) { ui_state=value;\n" + project + "\n" + phone_step + "\ndraw_display(); }\n"
    source += f"void ui_va_end() {{ runtime_response_text_ready={cleanup['value']}; }}\n"
    source += "void start_call() {\n" + begin + "\n}\nvoid end_call() {\n" + end + "\n" + close_keypad + "\n}\n"
    source += r"""
int main() {
  for (int initial : {0, 1}) for (bool muted : {false,true}) {
    mute.state=false;
    phone.active=true;
    current_mode=0;
    // A runtime event can precede the deferred call callback.
    render(ui_state_idle);
    render(ui_state_call_in_call);
    assert(!runtime_ui_call_session_active && displayed=="idle");
    current_mode=initial;
    start_call();
    render(ui_state_call_in_call); assert(displayed=="call_in_call");
    render(ui_state_va_listening); assert(displayed=="listening");
    render(ui_state_va_thinking); assert(displayed=="thinking");
    runtime.responding=true;
    runtime_response_text_ready=true;
    render(ui_state_va_replying); assert(displayed=="replying");
    draw_display(); assert(displayed=="replying" && current_mode==0);
    // The player can finish before Assist starts the next listening turn.
    // The intervening call policy and unrelated redraws must never expose
    // the in-call page while the existing conversation is still running.
    runtime.responding=false;
    va.running=true;
    ui_va_end();
    render(ui_state_call_in_call);
    assert(displayed=="replying");
    draw_display(); assert(displayed=="replying");
    render(ui_state_mww_recent); assert(displayed=="listening");
    render(ui_state_va_listening); assert(displayed=="listening");
    render(ui_state_va_thinking); assert(displayed=="thinking");
    runtime.responding=true;
    render(ui_state_va_replying); assert(displayed=="replying");
    runtime.responding=false;
    ui_va_end();
    render(ui_state_call_in_call); assert(displayed=="replying");
    va_idle(); assert(displayed=="call_in_call");
    render(ui_state_va_listening);
    runtime.responding=true;
    render(ui_state_va_replying);
    // The response drains without another on_in_call callback.
    runtime.responding=false;
    ui_va_end();
    draw_display(); assert(displayed=="replying" && current_mode==0);
    mute.state=muted;
    render(ui_state_call_in_call);
    assert(displayed=="call_in_call" && current_mode==1 && previous_mode==initial);
    assert(voice_assistant_phase==(muted ? voice_assist_muted_phase_id : voice_assist_idle_phase_id));
    assert(!runtime_response_text_ready);
    voip_dialer_active=true;
    render(ui_state_call_in_call); assert(displayed=="call_dialer");
    render(ui_state_va_listening);
    runtime.responding=true;
    render(ui_state_va_replying); assert(displayed=="replying");
    va.running=true;
    runtime.responding=false;
    render(ui_state_call_in_call); assert(displayed=="replying");
    va_idle(); assert(displayed=="call_dialer");
    phone.active=false;
    end_call();
    render(ui_state_idle);
    assert(!runtime_ui_call_session_active && current_mode==initial);
    assert(displayed==(initial ? "call_idle" : muted ? "muted" : "idle"));
  }
}
"""
    cpp = tmp_path / "round_call.cpp"
    cpp.write_text(source)
    binary = tmp_path / "round_call"
    subprocess.run(["g++", "-std=c++17", "-Wall", "-Wextra", "-Werror", str(cpp), "-o", str(binary)], check=True)
    subprocess.run([binary], check=True)
