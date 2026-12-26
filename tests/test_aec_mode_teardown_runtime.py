"""Run shipped AEC controls on ESPHome's real host automation scheduler.

Hardware stop is deliberately asynchronous, as ESPAudioStack::stop is. The
fixture can complete teardown later or leave it pending past the wait timeout.
The scheduler, wait/condition actions and source package action lists are real.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest
from esphome import yaml_util
from esphome.core import Lambda
import yaml

from tests.native_profile import PackageLoader, by_id, profile


pytestmark = [pytest.mark.integration, pytest.mark.slow]

ROOT = Path(__file__).resolve().parents[1]
PACKAGES = (
    "features/voip/devices/generic-s3-phone-single.yaml",
    "features/voip/devices/generic-s3-phone-dual.yaml",
    "features/voip/devices/waveshare-s3-phone.yaml",
    "features/voip/devices/spotpear-ball-v2-phone.yaml",
    "features/audio_controls/aec_mode.yaml",
)


def _hardware_boundary(value):
    if isinstance(value, list):
        return [_hardware_boundary(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "esp_audio_stack.is_idle" in value:
        return {"lambda": Lambda("return id(audio_idle);")}
    if "voice_assistant.is_running" in value:
        return {"lambda": Lambda('return std::strcmp(std::getenv("AEC_TEARDOWN"),"assist")==0;')}
    if "voip_stack.is_idle" in value:
        return {"lambda": Lambda('return !id(in_call);')}
    if "lambda" in value and "init_in_progress" in value["lambda"]:
        return {"lambda": Lambda("return false;")}
    if "switch.is_off" in value:
        return {"lambda": Lambda("return true;")}
    if any(key.startswith(("micro_wake_word.", "script.execute")) for key in value):
        return {"lambda": Lambda("id(unsafe_reconfigure) |= id(in_call);")}
    if "esp_audio_stack.stop" in value:
        return {"lambda": Lambda("id(unsafe_reconfigure) |= id(in_call); id(stop_requested)=true; id(audio_idle)=false; id(stopped_at)=millis();")}
    if "esp_aec.set_mode" in value:
        return {"lambda": Lambda("id(unsafe_reconfigure) |= !id(in_call) && !id(audio_idle); ++id(reconfigurations);")}
    if "esp_audio_stack.start" in value:
        return {"lambda": Lambda("++id(start_requests); id(audio_idle)=false; id(stop_requested)=false;")}
    if "logger.log" in value or "lambda" in value:
        return {"lambda": Lambda("(void)0;")}
    return {key: _hardware_boundary(item) for key, item in value.items()}


@pytest.fixture(scope="module")
def aec_control_binary(tmp_path_factory):
    work = tmp_path_factory.mktemp("aec-controls-host")
    controls = []
    for index, relative in enumerate(PACKAGES):
        document = yaml.load((ROOT / "packages" / relative).read_text(), Loader=PackageLoader)
        if relative == "features/audio_controls/aec_mode.yaml":
            document = profile("full-experience/single-bus/generic-s3-full-aec.yaml")
        actions = by_id(document["select"], "aec_mode_select")["set_action"]
        controls.append({"platform": "template", "id": f"control_{index}",
                         "name": f"Control {index}", "optimistic": False,
                         "options": ["mode-a", "mode-b"], "set_action": _hardware_boundary(actions)})
    dispatch = "switch(std::atoi(std::getenv(\"AEC_CONTROL\"))){" + "".join(
        f"case {index}: id(control_{index}).make_call().set_index(index).perform(); break;"
        for index in range(len(PACKAGES))
    ) + "}"
    check = r'''
const bool stalled=std::strcmp(std::getenv("AEC_TEARDOWN"),"stalled")==0;
const bool assist=std::strcmp(std::getenv("AEC_TEARDOWN"),"assist")==0;
const int requests=std::atoi(std::getenv("AEC_REQUESTS"));
std::printf("unsafe=%d reconfigurations=%d start_requests=%d idle=%d\n",
 int(id(unsafe_reconfigure)),id(reconfigurations),id(start_requests),int(id(audio_idle)));
std::exit(!id(unsafe_reconfigure) && id(reconfigurations)==((stalled || assist)?0:1) &&
          id(start_requests)==(id(in_call)?0:requests) ? 0 : 42);
'''
    document = {
        "esphome": {"name": "aec-controls-host", "build_path": str(work / "build"),
                    "includes": ["<cstdio>", "<cstdlib>", "<cstring>"],
                    "on_boot": {"priority": -100, "then": [
                        {"lambda": Lambda('id(in_call)=std::strcmp(std::getenv("AEC_TEARDOWN"),"call")==0 || '
                                          'std::strcmp(std::getenv("AEC_TEARDOWN"),"assist")==0;'
                                          "const size_t index=0;" + dispatch)},
                        {"if": {"condition": {"lambda": Lambda("return id(in_call);")},
                                "then": [{"lambda": Lambda(check)}]}},
                        {"delay": "20ms"},
                        {"lambda": Lambda('if(std::atoi(std::getenv("AEC_REQUESTS"))==2){'
                                          "const size_t index=1;" + dispatch + "}")},
                        {"delay": "2500ms"}, {"lambda": Lambda(check)}]}},
        "host": {}, "logger": {"level": "ERROR", "boot_log_level": "ERROR"},
        "globals": [{"id": name, "type": kind, "initial_value": initial} for name, kind, initial in (
            ("in_call", "bool", "false"), ("audio_idle", "bool", "false"), ("stop_requested", "bool", "false"),
            ("stopped_at", "uint32_t", "0"), ("unsafe_reconfigure", "bool", "false"),
            ("reconfigurations", "int", "0"), ("start_requests", "int", "0"))],
        "select": controls,
        "interval": [{"interval": "20ms", "then": [{"lambda": Lambda(r'''
if (id(stop_requested) && std::strcmp(std::getenv("AEC_TEARDOWN"),"stalled")!=0 &&
    millis()-id(stopped_at)>=80) id(audio_idle)=true;
''')}]}],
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


@pytest.mark.parametrize("package", range(len(PACKAGES)), ids=[Path(path).stem for path in PACKAGES])
@pytest.mark.parametrize("teardown", ["completed", "stalled"])
@pytest.mark.parametrize("requests", [1, 2], ids=["single", "rapid-changes"])
@pytest.mark.timeout(180)
def test_aec_reconfiguration_waits_for_teardown_and_skips_it_after_timeout(aec_control_binary, package, teardown, requests):
    result = subprocess.run([str(aec_control_binary)],
                            env={**os.environ, "AEC_CONTROL": str(package), "AEC_TEARDOWN": teardown,
                                 "AEC_REQUESTS": str(requests)},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("package", range(len(PACKAGES)), ids=[Path(path).stem for path in PACKAGES])
@pytest.mark.timeout(180)
def test_standalone_aec_changes_in_call_without_stopping_audio(aec_control_binary, package):
    scenarios = ["call", "assist"] if PACKAGES[package].endswith("/aec_mode.yaml") else ["call"]
    for scenario in scenarios:
        result = subprocess.run([str(aec_control_binary)],
                                env={**os.environ, "AEC_CONTROL": str(package), "AEC_TEARDOWN": scenario,
                                     "AEC_REQUESTS": "1"},
                                capture_output=True, text=True, timeout=5)
        assert result.returncode == 0, result.stdout + result.stderr
