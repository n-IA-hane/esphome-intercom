"""Execute composed TTS publication, text callback and renderer on real LVGL."""

from pathlib import Path
import subprocess

import pytest

from tests.native_profile import action_id, by_id, nodes, profile
from tests.test_lvgl_round_text_runtime import ROOT, round_text_binary as round_text_binary

pytestmark = [pytest.mark.diagnostic_reference, pytest.mark.integration, pytest.mark.timeout(180)]
PROFILES = [
    "full-experience/single-bus/spotpear-ball-v2-full-afe.yaml",
    "full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml",
    "experimental/waveshare-s3-touch-lcd-1.85c/waveshare-s3-touch-lcd-1.85c-box-full-afe.yaml",
]


def _text_actions(actions):
    result = []
    for action in actions:
        if "lambda" in action:
            result.append(action["lambda"])
        elif "globals.set" in action:
            setting = action["globals.set"]
            result.append(setting["id"] + "=" + str(setting["value"]) + ";")
        elif "if" in action:
            branch = action["if"]
            result.append("if ([&]() {" + branch["condition"]["lambda"] + "}()) {" +
                          _text_actions(branch["then"]) + "}")
        elif action_id(action, "script.execute") == "update_replying_text":
            result.append("show_page();")
        elif action_id(action, "script.execute") == "reply_pagination_timer":
            result.append("reply_pagination_timer.execute();")
        elif action_id(action, "script.stop") == "reply_pagination_timer":
            result.append("reply_pagination_timer.stop();")
    return "\n".join(result)


@pytest.mark.parametrize("relative", PROFILES)
def test_actual_tts_route_visibility_pagination_and_allocation_failure(round_text_binary, tmp_path, relative):
    config = profile(relative)
    scripts = {item["id"]: item for item in config["script"]}
    sensor = by_id(config["text_sensor"], "text_response")
    callback = next(item["lambda"] for item in nodes(sensor["on_value"]) if "lambda" in item)
    render = next(item["lambda"] for item in scripts["update_replying_text"]["then"] if "lambda" in item)
    tts = _text_actions(scripts["ui_tts_started"]["then"])
    pagination = _text_actions(scripts["reply_pagination_timer"]["then"])
    visibility = next(item["lambda"] for item in nodes(config["lvgl_visibility"]["on_change"])
                      if "reply_pagination_timer" in item.get("lambda", ""))
    constants = "\n".join(f"constexpr int {key}={value};" for key, value in config["substitutions"].items()
                            if key.startswith(("ui_state_", "voice_assist_")))
    source = tmp_path / "caller.cpp"
    source.write_text(f'''
#define main round_text_fixture_main
#include "{ROOT / 'tests/fixtures/lvgl_round_text/runtime.cpp'}"
#undef main
#include <functional>
#define id(name) name
struct MediaClip {{}};
struct ClipPlayer {{
 const MediaClip *source;
 const MediaClip *get_src() const {{return source;}}
 void set_src(const MediaClip *clip) {{source=clip;}}
}};
struct CallerAdapter {{
 RoundText &core; const lv_font_t *font;
 void bind_reply(lv_obj_t *const *rows, lv_obj_t *counter) {{ core.bind_reply(rows,counter); }}
 void set_reply_font(const lv_font_t *value) {{ font=value; }}
 template<typename Width> bool set_reply(const std::string &value, const Width *widths, size_t count=10) {{
   return core.set_reply(value.data(),value.size(),font,widths,count);
 }}
 size_t total_pages() const {{ return core.total_pages(); }}
 bool show_reply(size_t page) {{ return core.show_reply(page); }}
}};
struct Sensor {{ std::function<void(const std::string &)> callback;
 void publish_state(const std::string &value) {{ callback(value); }} }};
struct Visibility {{ bool visible=true; bool is_visible(lv_obj_t *) const {{ return visible; }} }};
{constants}
int main() {{
 Scene scene; scene.chords.fill(40);
 CallerAdapter round_text{{scene.text,scene.font}};
 auto &chord_widths_cache=scene.chords;
 auto *reply_line_0=scene.reply[0];
 scene.text.prepare_layout(scene.font,scene.font,scene.chords.data(),scene.chords.size());
 int reply_page_index=0,reply_total_pages=1,current_mode=0;
 int voice_assistant_phase=voice_assist_replying_phase_id,ui_state=ui_state_va_replying;
 int runtime_visual_source=0; bool runtime_response_text_ready=false;
 Visibility display_visibility;
 struct Power {{
   bool state=true;
   void stop() {{}}
   Power &turn_on() {{return *this;}}
   Power &set_brightness(float) {{return *this;}}
   Power &set_publish(bool) {{return *this;}}
   Power &set_save(bool) {{return *this;}}
   void perform() {{}}
 }};
 [[maybe_unused]] Power battery_saver,backlight_timer,backlight;
 MediaClip neutral,happy,angry;
 ClipPlayer mood_bg{{&neutral}};
 struct Sync {{ void execute() {{}} }} sync_avatar;
 (void)sync_avatar;
 auto *mood_neutral=&neutral,*mood_happy=&happy,*mood_angry=&angry;
 Sensor text_response;
 text_response.callback=[&](const std::string &x) {{{callback}}};
 auto show_page=[&]() {{{render}}};
 struct Timer {{
   bool running=false;
   bool is_running() const {{ return running; }}
   void execute() {{ running=true; }}
   void stop() {{ running=false; }}
 }} reply_pagination_timer;
 auto tts=[&](const std::string &text) {{{tts}}};
 auto pager=[&]() {{{pagination}}};
 struct Update {{ std::function<void()> execute; }} update_replying_text{{show_page}};
 [[maybe_unused]] Sync update_voicemail_status;
 auto on_visibility=[&]() {{{visibility}}};
 // TTS may populate the buffer before the runtime commits the replying screen.
 scene.text.clear();
 voice_assistant_phase=voice_assist_listening_phase_id;
 text_response.publish_state("...");
 voice_assistant_phase=voice_assist_replying_phase_id;
 on_visibility();
 assert(scene.visible()[0].empty());
 ui_state=ui_state_va_thinking; voice_assistant_phase=voice_assist_thinking_phase_id;
 display_visibility.visible=false;
 tts("OK");
 assert(runtime_response_text_ready && reply_total_pages==1 && scene.visible()[0].empty());
 assert(!reply_pagination_timer.is_running());
 ui_state=ui_state_va_replying; voice_assistant_phase=voice_assist_replying_phase_id;
 display_visibility.visible=true; on_visibility();
 assert(scene.visible()[0]=="OK" && !reply_pagination_timer.is_running());
 // Streaming intent progress can open the same screen before TTS supplies text.
 scene.text.clear();
 runtime_response_text_ready=false;
 on_visibility();
 assert(scene.visible()[0].empty());
 tts(":-) OK");
 assert(scene.visible()[0]=="OK" && mood_bg.get_src()==mood_happy);
 assert(!reply_pagination_timer.is_running());
 tts("Yes");
 assert(scene.visible()[0]=="Yes");
 std::string previous;
 for (unsigned i=0;i<30;++i) previous += "word"+std::to_string(i)+" ";
 tts(previous);
 assert(reply_pagination_timer.is_running());
 tts("OK");
 assert(scene.visible()[0]=="OK" && !reply_pagination_timer.is_running());
 text_response.publish_state(previous);
 on_visibility();
 assert(reply_pagination_timer.is_running());
 display_visibility.visible=false; on_visibility();
 assert(!reply_pagination_timer.is_running());
 display_visibility.visible=true; on_visibility();
 assert(reply_pagination_timer.is_running());
 assert(reply_total_pages>1); reply_page_index=1; show_page();
 const auto visible=scene.visible();
 const size_t bytes=scene.allocations.bytes();
 for (size_t failure : {{0,1}}) {{
   scene.allocations.fail_at=scene.allocations.calls+failure;
   tts(std::string(10000,'W'));
   assert(reply_page_index==1);
   assert(scene.visible()==visible);
   assert(scene.allocations.bytes()==bytes);
 }}
 scene.allocations.fail_at=SIZE_MAX;
 std::string next;
 for (unsigned i=0;i<10;++i) next += "small ";
 for (unsigned i=0;i<10;++i) next += std::string(600,'W')+" ";
 text_response.publish_state(next); show_page();
 assert(reply_page_index==0 && reply_total_pages==2);
 const auto page_zero=scene.visible();
 const size_t page_bytes=scene.allocations.bytes();
 for (size_t failure=0;failure<10;++failure) {{
   scene.allocations.fail_at=scene.allocations.calls+failure;
   pager();
   assert(reply_page_index==0 && scene.visible()==page_zero);
   assert(scene.allocations.bytes()==page_bytes);
 }}
 scene.allocations.fail_at=SIZE_MAX; pager(); assert(reply_page_index==1);
 (void)runtime_visual_source; (void)runtime_response_text_ready;
}}
''')
    library = round_text_binary.parent / "lvgl/lib/liblvgl.a"
    # Use the exact matching LVGL headers and config already qualified by this fixture.
    import os
    lvgl_source = Path(os.environ["LVGL_HOST_SOURCE"])
    executable = tmp_path / "caller"
    command = ["g++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-UNDEBUG",
               "-DUSE_LVGL_ROUND_TEXT_DEBUG=1", "-DLV_KCONFIG_IGNORE", "-DLV_LVGL_H_INCLUDE_SIMPLE",
               f'-DLV_CONF_PATH="{ROOT / "tests/fixtures/lvgl_round_text/lv_conf.h"}"',
               f'-I{lvgl_source}', f'-I{ROOT / "tests/fixtures/lvgl_round_text/stubs"}',
               f'-I{ROOT / "esphome/components/lvgl_round_text"}', str(source), str(library), "-lm", "-o", str(executable)]
    if round_text_binary.parent.name.endswith("arabic"):
        command.append("-DROUND_TEXT_ARABIC=1")
    compiled = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    run = subprocess.run([str(executable)], capture_output=True, text=True, timeout=10)
    assert run.returncode == 0, run.stdout + run.stderr
