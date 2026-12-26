"""P4's actual quick-control writer keeps local styles without repeat writes."""

import os
import subprocess

from esphome import yaml_util
import pytest

from tests.test_lvgl_round_text_runtime import ROOT, round_text_binary as round_text_binary


pytestmark = [pytest.mark.diagnostic_reference, pytest.mark.integration, pytest.mark.timeout(180)]


def _helper(source, name):
    start = source.index("auto " + name)
    return source[start:source.index("\n};", start) + 3]


def test_p4_controls_preserve_local_ownership_across_theme_updates(round_text_binary, tmp_path):
    config = yaml_util.load_yaml(ROOT / "packages/features/presentation/devices/waveshare-p4-full-landscape.yaml")
    actual = str(config["defaults"]["_p4_draw_actions"][0]["lambda"])
    code = r'''
#include "lvgl.h"
#include <array>
#include <cassert>
#include <cstring>
unsigned style_writes=0;
void record_background(lv_obj_t *o,lv_color_t v,lv_style_selector_t s){++style_writes;lv_obj_set_style_bg_color(o,v,s);}
void record_border(lv_obj_t *o,lv_color_t v,lv_style_selector_t s){++style_writes;lv_obj_set_style_border_color(o,v,s);}
void record_foreground(lv_obj_t *o,lv_color_t v,lv_style_selector_t s){++style_writes;lv_obj_set_style_text_color(o,v,s);}
void record_width(lv_obj_t *o,int32_t v,lv_style_selector_t s){++style_writes;lv_obj_set_style_border_width(o,v,s);}
#define lv_obj_set_style_bg_color record_background
#define lv_obj_set_style_border_color record_border
#define lv_obj_set_style_text_color record_foreground
#define lv_obj_set_style_border_width record_width
int main(){
 lv_init();auto *display=lv_display_create(160,96);lv_display_set_default(display);
 std::array<uint8_t,320> pixels{};lv_display_set_color_format(display,LV_COLOR_FORMAT_RGB565);
 lv_display_set_buffers(display,pixels.data(),nullptr,pixels.size(),LV_DISPLAY_RENDER_MODE_PARTIAL);
 lv_display_set_flush_cb(display,[](lv_display_t*d,const lv_area_t*,uint8_t*){lv_display_flush_ready(d);});
 auto *button=lv_obj_create(lv_screen_active());auto *label=lv_label_create(button);
 LABEL_WRITER
 QUICK_WRITER
 for(bool active:{false,true,false,true}){
  set_quick_button(button,label,active,0xB91C1C,0x44251D,"On","Off");
  assert(lv_color_to_int(lv_obj_get_style_bg_color(button,LV_PART_MAIN))==(active?0xB91C1C:0x44251D));
  assert(lv_obj_get_style_border_width(button,LV_PART_MAIN)==(active?2:0));
  assert(std::strcmp(lv_label_get_text(label),active?"On":"Off")==0);
  const auto before=style_writes;
  for(unsigned i=0;i<100;++i)set_quick_button(button,label,active,0xB91C1C,0x44251D,"On","Off");
  assert(style_writes==before);
 }
 lv_style_t theme;lv_style_init(&theme);lv_style_set_text_color(&theme,lv_color_hex(0xFFFFFF));
 lv_obj_remove_local_style_prop(label,LV_STYLE_TEXT_COLOR,LV_PART_MAIN);
 lv_obj_add_style(label,&theme,LV_PART_MAIN);
 set_quick_button(button,label,false,0xB91C1C,0x44251D,"On","Off");
 lv_style_set_text_color(&theme,lv_color_hex(0));lv_obj_report_style_change(&theme);
 assert(lv_color_to_int(lv_obj_get_style_text_color(label,LV_PART_MAIN))==0xFFFFFF);
 lv_display_delete(display);lv_style_reset(&theme);lv_deinit();
}
'''.replace("LABEL_WRITER", _helper(actual, "set_label")).replace(
        "QUICK_WRITER", _helper(actual, "set_quick_button"))
    _run_p4_fixture(code, round_text_binary, tmp_path)


def _run_p4_fixture(code, round_text_binary, tmp_path):
    source = tmp_path / "controls.cpp"
    source.write_text(code)
    executable = tmp_path / "controls"
    command = ["g++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-UNDEBUG",
               "-DLV_KCONFIG_IGNORE", f'-DLV_CONF_PATH="{ROOT / "tests/fixtures/lvgl_round_text/lv_conf.h"}"',
               "-I" + os.environ["LVGL_HOST_SOURCE"], str(source),
               str(round_text_binary.parent / "lvgl/lib/liblvgl.a"), "-lm", "-o", str(executable)]
    if round_text_binary.parent.name.endswith("arabic"):
        command.append("-DROUND_TEXT_ARABIC=1")
    compiled = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    result = subprocess.run([str(executable)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr



def test_idle_settings_exit_dismisses_the_call_result_after_the_screen_switch(round_text_binary, tmp_path):
    config = yaml_util.load_yaml(ROOT / "packages/features/presentation/p4_settings_sync.yaml")
    bind = str(config["defaults"]["_p4_contacts_on_settings_exit"][0]["lambda"])
    code = r'''
#include "lvgl.h"
#include <array>
#include <cassert>

#define id(name) name
struct Page { lv_obj_t *obj; };
Page home, options;
auto *main_page = &home;
auto *settings_p4_page = &options;
struct Phone { bool idle = true; bool is_idle() const { return idle; } } phone;
bool call_ended_active = false;
struct EndScript { int stops = 0; void stop() { ++stops; } } ui_call_ended;
struct DrawScript {
  int draws = 0;
  void execute() {
    assert(lv_screen_active() == home.obj);
    assert(!call_ended_active);
    ++draws;
  }
} draw_display;

void advance(unsigned milliseconds) {
  for (unsigned tick = 0; tick < milliseconds; ++tick) {
    lv_tick_inc(1);
    lv_timer_handler();
  }
}

int main() {
  lv_init();
  auto *display = lv_display_create(160, 96);
  lv_display_set_default(display);
  std::array<unsigned char, 3200> pixels{};
  lv_display_set_color_format(display, LV_COLOR_FORMAT_RGB565);
  lv_display_set_buffers(display, pixels.data(), nullptr, pixels.size(), LV_DISPLAY_RENDER_MODE_PARTIAL);
  lv_display_set_flush_cb(display, [](lv_display_t *d, const lv_area_t *, uint8_t *) { lv_display_flush_ready(d); });
  home.obj = lv_screen_active();
  options.obj = lv_obj_create(nullptr);
  auto *other = lv_obj_create(nullptr);
  REGISTER_EXIT
  int visits = 0;
  for (bool pending : {true, false}) {
    lv_screen_load(options.obj);
    call_ended_active = pending;
    lv_screen_load_anim(home.obj, LV_SCREEN_LOAD_ANIM_MOVE_BOTTOM, 250, 0, false);
    advance(100);
    assert(draw_display.draws == visits && ui_call_ended.stops == visits);
    advance(250);
    ++visits;
    assert(draw_display.draws == visits && ui_call_ended.stops == visits && !call_ended_active);
  }
  lv_screen_load(options.obj);
  call_ended_active = true;
  lv_screen_load(other);
  assert(ui_call_ended.stops == visits && draw_display.draws == visits && call_ended_active);
  lv_screen_load(options.obj);
  phone.idle = false;
  lv_screen_load(home.obj);
  assert(ui_call_ended.stops == visits && draw_display.draws == visits && call_ended_active);
  lv_display_delete(display);
  lv_deinit();
}
'''.replace("REGISTER_EXIT", bind)
    _run_p4_fixture(code, round_text_binary, tmp_path)


def _p4_actions(actions):
    """Run the composed scripts with LVGL widgets and synchronous ESPHome actions."""
    import json
    from tests.native_profile import action_id

    lines = []
    for action in actions:
        (kind, value), = action.items()
        if kind == "lambda":
            lines.append("[&]() {\n" + value + "\n}();")
        elif kind == "script.execute":
            lines.append(action_id(action, kind) + "();")
        elif kind == "script.stop":
            lines.append(action_id(action, kind) + ".stop();")
        elif kind == "if":
            lines.append("if ([&]() {" + value["condition"]["lambda"] + "}()) {\n"
                         + _p4_actions(value["then"]) + "\n}")
        elif kind == "globals.set":
            lines.append(value["id"] + " = " + value["value"] + ";")
        elif kind == "text_sensor.template.publish":
            lines.append(value["id"] + ".publish_state(" + json.dumps(value["state"]) + ");")
        elif kind == "lvgl.page.show":
            lines.append("lv_screen_load(" + action_id(action, kind) + "->obj);")
        elif kind == "lvgl.label.update":
            text = value["text"]
            expression = "[&]() {" + text + "}().c_str()" if "return " in text else json.dumps(text)
            lines.append(f'lv_label_set_text({value["id"]}, {expression});')
        else:
            raise AssertionError(action)
    return "\n".join(lines)


@pytest.mark.parametrize("layout", ["portrait", "landscape-videophone-jpeg"])
def test_assist_reply_drains_to_the_same_p4_call_and_keypad(round_text_binary, tmp_path, layout):
    from tests.native_profile import nodes, profile

    config = profile(f"full-experience/single-bus/waveshare-p4-touch-full-afe-{layout}.yaml")
    scripts = {item["id"]: item["then"] for item in config["script"]}
    display = config["runtime_controller"]["policies"]["display_status"]
    assert display["output"] == "ui_state" and display["on_change"] == [{"script.execute": "render_ui_state"}]
    constants = "\n".join(f"constexpr int state_{name}={value};" for name, value in display["values"].items())
    constants += "\n" + "\n".join(f"constexpr int {key}={value};" for key, value in config["substitutions"].items()
                                if key.startswith("voice_assist_"))
    portrait = layout == "portrait"
    keypad = "sip_in_call_keypad_matrix" if portrait else "call_keypad_matrix"
    buttons, = (row["on_click"] for row in nodes(config["lvgl"]) if row.get("id") == keypad and "on_click" in row)
    end = scripts["ui_call_ended"]
    assert end[-2] == {"delay": "4s"}
    bodies = {
        "runtime_project_ui_phase()": scripts["runtime_project_ui_phase"],
        "set_idle_or_mute_phase()": scripts["set_idle_or_mute_phase"],
        "clear_replying_text()": scripts["clear_replying_text"],
        "draw()": scripts["draw_display"][:1],
        "render_ui_state()": scripts["render_ui_state"],
        "runtime_ui_call_begin()": scripts["runtime_ui_call_begin"],
        "runtime_ui_call_end()": scripts["runtime_ui_call_end"],
        "ui_call_started()": scripts["ui_call_started"],
        "tts_started(std::string text)": scripts["ui_tts_started"],
        "va_ended()": scripts["ui_va_end"],
        "open_keypad()": scripts["open_sip_in_call_keypad" if portrait else "show_voip_keypad"],
        "close_keypad()": scripts["close_sip_in_call_keypad" if portrait else "hide_voip_keypad"],
        "key(unsigned x)": buttons,
        "hangup(std::string peer, std::string reason)": end[:-2],
        "expire_notice()": end[-1:],
    }
    source = (ROOT / "tests/fixtures/p4_assist_call.cpp").read_text()
    functions = "\n".join("void " + signature + " {\n" + _p4_actions(actions) + "\n}"
                          for signature, actions in bodies.items())
    code = source.replace("PROFILE_CONSTANTS", constants).replace("PROFILE_ACTIONS", functions)
    _run_p4_fixture(code.replace("IS_PORTRAIT", str(portrait).lower()), round_text_binary, tmp_path)
