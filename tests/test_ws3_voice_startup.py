"""Check the WS3 HTTPS startup window on the exact packaged actions."""

from pathlib import Path
import subprocess

from esphome import yaml_util


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages/features/presentation/devices/waveshare_v2_voice.yaml"


def test_ws3_share_loop_time_only_once_per_https_response(tmp_path):
    doc = yaml_util.load_yaml(PACKAGE)
    va = doc["voice_assistant"]
    script = doc["script"][0]
    assert script["mode"] == "single"
    branch = script["then"][0]["if"]
    up, delay, down = branch["then"]
    assert delay["delay"] == "1200ms"

    def body(action):
        return str(action["lambda"])

    source = tmp_path / "response.cpp"
    source.write_text(f"""
#include <cassert>
#include <string>
#define id(name) name
static int priority = 1;
static bool ws3_response_started = false;
static int launches = 0;
int uxTaskPriorityGet(void *) {{return priority;}}
void vTaskPrioritySet(void *, int value) {{priority=value;}}
struct Window {{
  bool pending = false;
  void execute() {{
    if (pending) return;
    if ([&]() {{ {body(branch['condition'])} }}()) {{
        {body(up)}
        pending = true;
        ++launches;
    }}
  }}
  void finish() {{
    if (!pending) return;
    {body(down)}
    pending=false;
  }}
}} ws3_share_loop_time;
void start() {{ {body(va['on_start'][0])} }}
void progress(const std::string &x) {{ {body(va['on_intent_progress'][0])} }}
void end(const std::string &x) {{ {body(va['on_tts_end'][0])} }}
int main() {{
 start(); progress(""); end("http://local/speech");
 assert(priority==1 && launches==0);
 start(); progress(""); progress("https://local/a");
 assert(priority==2 && launches==1);
 ws3_share_loop_time.finish(); end("https://local/a");
 assert(priority==1 && launches==1);
 start(); end("https://local/b");
 assert(priority==2 && launches==2);
 start(); progress("https://local/c");
 assert(launches==2);
 priority=3; ws3_share_loop_time.finish(); assert(priority==3);
 start(); end("https://local/d"); assert(launches==2 && priority==3);
}}
""")
    exe = tmp_path / "response"
    subprocess.run(["g++", "-std=c++17", "-Wall", "-Wextra", "-Werror",
                    str(source), "-o", str(exe)], check=True)
    subprocess.run([str(exe)], check=True)
