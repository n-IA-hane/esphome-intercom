"""Exercise the actual mixer write from the generated YAML with a nonblocking sink."""
from pathlib import Path
import subprocess

from tests.native_profile import PackageLoader
import yaml


def test_feedback_samples(tmp_path):
    package = Path(__file__).parents[1] / "packages/features/shared/feedback.yaml"
    script = yaml.load(package.read_text(), Loader=PackageLoader)["script"][0]
    actions = script["then"][0]["if"]["then"]
    assert script["mode"] == "restart"
    assert actions[1]["wait_until"]["timeout"] == "100ms"
    write = actions[-1]["lambda"]
    write = write[write.index("static constexpr auto samples"):]
    source = tmp_path / "cue.cpp"
    source.write_text(r"""
#include <algorithm>
#include <array>
#include <cassert>
#include <cstdint>
#include <cstddef>
#define ESP_LOGW(...) assert(false)
struct Mixer {
  const int16_t *samples{};
  size_t count{};
  size_t play(const uint8_t *data, size_t bytes, int ticks) {
    assert(ticks == 0);
    samples = reinterpret_cast<const int16_t *>(data);
    count = bytes / 2;
    return bytes;
  }
};
void play(bool call, Mixer &port) {
""" + write + r"""
}
int main() {
  Mixer wake, answer;
  play(false, wake);
  play(true, answer);
  assert(wake.count == 48000 * 60 / 1000);
  assert(answer.count == 48000 * 96 / 1000);
  assert(wake.samples == answer.samples);
  for (auto part : {wake, Mixer{answer.samples + wake.count, answer.count - wake.count}}) {
    auto begin = part.samples;
    auto end = begin + part.count;
    assert(*begin == 0 && end[-1] == 0);
    int peak = *std::max_element(begin, end);
    assert(peak > 5000 && peak < 6000);
    assert(*std::min_element(begin, end) >= -6000);
  }
}
""")
    binary = tmp_path / "cue"
    subprocess.run(["c++", "-std=c++17", str(source), "-o", str(binary)], check=True)
    subprocess.run([str(binary)], check=True)


def test_standalone_display_answer_cue():
    from tests.native_profile import profile

    for name in ("spotpear-ball-v2", "waveshare-s3-touch-lcd-1.85c-box-v2"):
        device = profile(f"voip-only/single-bus/{name}-voip.yaml")
        controls = {item.get("id"): item for item in device["switch"]}
        assert controls["auto_answer_sound"]["restore_mode"] == "RESTORE_DEFAULT_OFF"
        assert "wake_word_sound" not in controls
        assert "ui_auto_answer_sound_sw" in str(device["lvgl"])
        callback = str(device["voip_stack"]["on_in_call"])
        assert "was_auto_answered()" in callback and "play_feedback" in callback
        assert "ui_call_started" in callback
