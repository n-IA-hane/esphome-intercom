"""Compare the phone and browser tone plans without sharing playback engines."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.architecture
@pytest.mark.skipif(not shutil.which("node"), reason="Node.js unavailable")
def test_esp_and_browser_use_the_same_frequencies_and_cadences(tmp_path):
    browser = ROOT / "custom_components/voip_stack/frontend/ringtone.js"
    script = browser.read_text() + "\nconsole.log(JSON.stringify({ITU, ...Object.fromEntries(PROGRESS_PLANS)}));"
    plans = json.loads(subprocess.check_output(
        ["node", "--input-type=module"], input=script, text=True, timeout=10))
    firmware = Path(os.environ.get("VOIP_STACK_REPO", ROOT.parent / "esphome-voip-stack"))
    cases = []
    for country, plan in plans.items():
        for kind in ("ringback", "busy", "congestion"):
            hz, durations = plan[kind]
            # Terminal indications end at the second pulse on both clients.
            if kind != "ringback":
                durations = (durations + durations)[:3]
            fields = hz + [0] * (2 - len(hz)) + durations + [0] * (4 - len(durations))
            cases.append(f'check(ToneCountry::PLAN_{country}, ProgressTone::{kind.upper()}, '
                         f'{{{", ".join(map(str, fields))}}});')
    source = tmp_path / "compare.cpp"
    source.write_text("""
#include "esphome/components/voip_stack/call_progress_tones.h"
#include <cassert>
using namespace esphome::voip_stack;
void check(ToneCountry country, ProgressTone tone, TonePattern expected) {
  const auto pattern = progress_pattern(country, tone);
  assert(pattern.hz == expected.hz && pattern.second_hz == expected.second_hz);
  assert(pattern.on_ms == expected.on_ms && pattern.off_ms == expected.off_ms);
  if (tone == ProgressTone::RINGBACK) {
    assert(pattern.next_on_ms == expected.next_on_ms && pattern.next_off_ms == expected.next_off_ms);
  } else {
    assert(pattern.terminal_ms() == expected.terminal_ms());
  }
}
int main() {
""" + "\n".join(cases) + "\n}\n")
    binary = tmp_path / "compare"
    subprocess.run(["g++", "-std=c++17", "-I", str(firmware), str(source), "-o", str(binary)],
                   check=True, timeout=30)
    subprocess.run([binary], check=True, timeout=5)
