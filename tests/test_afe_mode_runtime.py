"""Run the shipped WS3 selector and single script on ESPHome's host scheduler."""
import os
import subprocess
import sys

import pytest
from esphome import yaml_util
from esphome.core import Lambda

from tests.native_profile import by_id, profile


pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.timeout(180)]


def _host_actions(value):
    if isinstance(value, list):
        return [_host_actions(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "lambda" in value:
        return {"lambda": Lambda(value["lambda"].replace("id(afe_processor)", "processor"))}
    if "voice_assistant.is_running" in value:
        return {"lambda": Lambda('return scenario=="assist";')}
    if "voip_stack.is_idle" in value:
        return {"lambda": Lambda('return scenario=="idle";')}
    if "esp_afe.set_mode" in value:
        mode = value["esp_afe.set_mode"]["mode"]
        return {"lambda": Lambda("processor.request([&](){ " + mode + " }());")}
    if "esp_audio_stack.is_idle" in value or "switch.is_off" in value:
        return {"lambda": Lambda("return true;")}
    if "script.execute" in value and isinstance(value["script.execute"], dict):
        action = value["script.execute"]
        return {"script.execute": {**action, "requested_mode": Lambda(action["requested_mode"])}}
    if any(key.startswith(("esp_audio_stack.", "micro_wake_word.", "script.execute")) for key in value):
        return {"lambda": Lambda("++processor.lifecycle_actions;")}
    return {key: _host_actions(child) for key, child in value.items()}


@pytest.fixture(scope="module")
def afe_binary(tmp_path_factory):
    work = tmp_path_factory.mktemp("afe-controls-host")
    device = profile("full-experience/single-bus/waveshare-s3-full-afe.yaml")
    control = by_id(device["select"], "aec_mode_select")
    script = by_id(device["script"], "apply_afe_mode")
    # Keep a pending mode private until the worker commits or rolls it back.
    (work / "worker.h").write_text(r'''
#include <cstdlib>
#include <string>
const std::string scenario = std::getenv("AFE_SCENARIO");
struct Worker {
  int lifecycle_actions{}, requests{};
  std::string current{"sr_high_perf"}, pending;
  bool is_reconfigure_idle() const { return pending.empty(); }
  bool get_last_reconfigure_ok() const { return scenario != "rollback"; }
  std::string get_mode_name() const {
    if (!is_reconfigure_idle()) std::exit(44);
    return current;
  }
  void request(std::string mode) { ++requests; pending = mode; }
  void complete() {
    if (!pending.empty() && get_last_reconfigure_ok()) current = pending;
    pending.clear();
  }
} processor;
''')
    request = Lambda("id(aec_mode_select).make_call().set_index(0).perform();")
    check = Lambda(r'''
const bool rejected = scenario == "assist";
const auto expected = rejected || scenario == "rollback" ? "sr_high_perf" : "sr_low_cost";
std::exit(processor.requests == (rejected ? 0 : 1) &&
          processor.lifecycle_actions == (scenario == "idle" ? 4 : 0) &&
          id(aec_mode_select).current_option() == expected ? 0 : 42);
''')
    document = {
        "esphome": {"name": "afe-controls-host", "build_path": str(work / "build"),
                    "includes": ["worker.h"], "on_boot": {"priority": -100, "then": [
                        {"lambda": request}, {"delay": "20ms"},
                        {"lambda": Lambda('if (scenario=="rapid") { ' + request.value + ' }')},
                        {"if": {"condition": {"lambda": Lambda('return scenario=="late";')},
                                "then": [{"delay": "21s"}]}},
                        {"delay": "60ms"}, {"lambda": Lambda("processor.complete();")},
                        {"delay": "450ms"}, {"lambda": check}]}},
        "host": {}, "logger": {"level": "ERROR", "boot_log_level": "ERROR"},
        "globals": [{"id": "init_in_progress", "type": "bool", "initial_value": "false"}],
        "select": [_host_actions(control)], "script": [_host_actions(script)],
    }
    config = work / "device.yaml"
    config.write_text(yaml_util.dump(document))
    built = subprocess.run([sys.executable, "-m", "esphome", "compile", str(config)],
                           capture_output=True, text=True, timeout=150)
    assert built.returncode == 0, built.stdout + built.stderr
    binaries = [path for name in ("program", "firmware.elf") for path in work.rglob(name)
                if path.is_file() and os.access(path, os.X_OK)]
    assert len(binaries) == 1, binaries
    return binaries[0]


@pytest.mark.parametrize("scenario", ["call", "rapid", "rollback", "assist", "idle", "late"])
def test_mode_switch_keeps_call_audio_owned_by_voip(afe_binary, scenario):
    result = subprocess.run([str(afe_binary)], env={**os.environ, "AFE_SCENARIO": scenario},
                            capture_output=True, text=True, timeout=26)
    assert result.returncode == 0, result.stdout + result.stderr
