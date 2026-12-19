"""Verify the display-only photo feature from ESPHome packages to the caller view."""

import os
from pathlib import Path
import subprocess
import sys

from esphome import yaml_util
import pytest

from tests.test_package_composition import ROOT, device_config

pytestmark = [pytest.mark.architecture, pytest.mark.timeout(180)]

ROUND = "waveshare-s3-touch-lcd-1.85c-box-v2-voip"
P4 = "waveshare-p4-touch-videophone-jpeg"


@pytest.mark.parametrize("profile,features,expected", [
    (ROUND, ["voip", "directory", "display", "contact_photos"], True),
    (P4, ["voip", "directory", "display", "video", "contact_photos"], True),
    (P4, ["voip", "directory", "display", "video"], True),
    (ROUND, ["voip", "display", "contact_photos"], True),
    (ROUND, ["voip", "display"], True),
    (ROUND, ["voip", "directory", "contact_photos"], False),
    # A shared feature list can mention a display on hardware without one.
    ("generic-s3-voip", ["voip", "directory", "display", "contact_photos"], False),
])
def test_call_photo_needs_an_actual_phone_display(tmp_path, profile, features, expected):
    config = device_config(tmp_path, features, f"yamls/voip-only/single-bus/{profile}.yaml")
    result = subprocess.run([sys.executable, "-m", "esphome", "config", "--no-defaults", str(config)],
                            text=True, capture_output=True, timeout=160)
    assert result.returncode == 0, result.stdout + result.stderr
    expanded = tmp_path / "expanded.yaml"
    expanded.write_text(result.stdout)
    document = yaml_util.load_yaml(expanded)
    ldap = expected and "directory" in features and "contact_photos" in features
    assert document.get("ldap_directory", {}).get("contact_photos") is (True if ldap else None)
    assert document["voip_stack"].get("caller_images") is (True if expected else None)
    assert ("call_photo" in document) is expected
    assert ("caller_photo" in result.stdout) is expected
    controls = [s for s in document.get("switch", ()) if s.get("id") == "receive_caller_images"]
    assert len(controls) == int(expected)
    assert ("ui_receive_caller_images_sw" in result.stdout) is expected
    if expected:
        assert controls[0]["restore_mode"] == "RESTORE_DEFAULT_ON"
        assert controls[0]["name"] == "Receive caller images"
        assert document["call_photo"]["receive_switch_id"] == "receive_caller_images"
        assert document["call_photo"]["peer_labels"] == (["videophone_peer_label"] if profile == P4 else [
            "call_ringing_in_peer_label", "call_ringing_out_peer_label", "call_in_call_peer_label"])
        assert "online_image" not in document
        assert "http_request" not in document


@pytest.mark.parametrize("origin", [
    "https://pictures.example.org:8443", "http://user@pictures.example.org", "https://pictures.example.org/file",
])
def test_call_photo_external_directory_origin(tmp_path, origin):
    config = device_config(tmp_path, ["voip", "directory", "display", "contact_photos"],
                           f"yamls/voip-only/single-bus/{ROUND}.yaml",
                           overrides={"contact_photo_origin": origin})
    with config.open("a") as profile:
        profile.write("ldap_directory:\n  account_id: lab\n  managed_by_ha: false\n  host: ldap.example.org\n")
    result = subprocess.run([sys.executable, "-m", "esphome", "config", "--no-defaults", str(config)],
                            text=True, capture_output=True, timeout=160)
    if "@" in origin or "/file" in origin:
        assert result.returncode and "only a host and optional port" in result.stdout + result.stderr
        return
    assert result.returncode == 0, result.stdout + result.stderr
    expanded = tmp_path / "expanded.yaml"
    expanded.write_text(result.stdout)
    document = yaml_util.load_yaml(expanded)
    assert document["call_photo"]["origin"] == origin
    assert document["ldap_directory"]["account_id"] == "lab"
    assert document["ldap_directory"]["managed_by_ha"] is False
    assert document["ldap_directory"]["contact_photos"] is True


@pytest.mark.parametrize("ldap", [False, True])
def test_call_photo_compiles_the_lvgl_rgb565_transform_even_without_ldap(tmp_path, ldap):
    """The S3 display swaps bytes. Scaling a normal RGB565 source also needs RGB565A8 in LVGL 9.6."""
    features = ["voip", "display"] + (["directory", "contact_photos"] if ldap else [])
    config = device_config(tmp_path, features, f"yamls/voip-only/single-bus/{ROUND}.yaml")
    document = yaml_util.load_yaml(config)
    document["esphome"] = {"build_path": str(tmp_path / "build")}
    config.write_text(yaml_util.dump(document))
    result = subprocess.run([sys.executable, "-m", "esphome", "compile", "--only-generate", str(config)],
                            text=True, capture_output=True, timeout=160)
    assert result.returncode == 0, result.stdout + result.stderr
    src = tmp_path / "build/src"
    lv_conf = (src / "lv_conf.h").read_text()
    assert "#define LV_COLOR_FORMAT_DEFAULT LV_COLOR_FORMAT_RGB565_SWAPPED" in lv_conf
    assert "#define LV_DRAW_SW_SUPPORT_RGB565A8 1" in lv_conf
    defines = (src / "esphome/core/defines.h").read_text()
    assert "USE_ESPHOME_VOIP_CALLER_IMAGES" in defines
    assert ("USE_ESPHOME_VOIP_CONTACT_PHOTO" in defines) is ldap
    assert (src / "esphome/components/call_photo/call_photo.cpp").is_file()
    assert (src / "esphome/components/phone_client/worker.cpp").is_file()


@pytest.mark.parametrize("version", ["voip-only-afe", "full-afe"])
def test_experimental_v1_can_render_a_caller_before_ldap_is_enabled(tmp_path, version):
    profile = ("yamls/experimental/waveshare-s3-touch-lcd-1.85c/"
               f"waveshare-s3-touch-lcd-1.85c-box-{version}.yaml")
    config = device_config(tmp_path, ["voip", "display"], profile)
    document = yaml_util.load_yaml(config)
    document["esphome"] = {"build_path": str(tmp_path / "build")}
    config.write_text(yaml_util.dump(document))
    result = subprocess.run([sys.executable, "-m", "esphome", "compile", "--only-generate", str(config)],
                            text=True, capture_output=True, timeout=160)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Could not resolve substitution" not in result.stderr
    src = tmp_path / "build/src"
    lv_conf = (src / "lv_conf.h").read_text()
    assert "#define LV_USE_IMAGE 1" in lv_conf
    assert "#define LV_DRAW_SW_SUPPORT_RGB565A8 1" in lv_conf
    generated = (src / "main.cpp").read_text()
    assert "caller_photo->set_receive_switch(receive_caller_images)" in generated
    assert "receive_caller_images->add_on_state_callback(reflect)" in generated
    assert generated.count("ui_receive_caller_images_sw = lv_switch_create(") == 1
    if version == "voip-only-afe":
        assert "caller_photo->add_peer_label(call_peer_label)" in generated
        assert "caller_image_options->obj" in generated
    else:
        assert "caller_photo->add_peer_label(call_ringing_in_peer_label)" in generated


@pytest.mark.parametrize("processor", ["aec", "afe"])
def test_experimental_box3_display_driver_has_no_call_page(tmp_path, processor):
    profile = f"yamls/experimental/esp32-s3-box-3/esp32-s3-box-3-full-{processor}.yaml"
    config = device_config(tmp_path, ["voip", "display", "directory", "contact_photos"], profile)
    result = subprocess.run([sys.executable, "-m", "esphome", "config", "--no-defaults", str(config)],
                            text=True, capture_output=True, timeout=160)
    assert result.returncode == 0, result.stdout + result.stderr
    expanded = tmp_path / "expanded.yaml"
    expanded.write_text(result.stdout)
    document = yaml_util.load_yaml(expanded)
    assert "display" in document and "lvgl" not in document
    assert "call_photo" not in document and "receive_caller_images" not in result.stdout
    assert "caller_images" not in document["voip_stack"]
    assert "contact_photos" not in document["ldap_directory"]


@pytest.mark.parametrize("ldap", [False, True])
def test_call_photo_runtime(tmp_path, ldap):
    """Run the actual worker and callbacks against the IDF HTTP parser and bounded host fixtures."""
    roots = [Path(os.environ["IDF_PATH"])] if "IDF_PATH" in os.environ else []
    roots.extend(sorted((Path.home() / ".cache/esphome/idf/frameworks").glob("*"), reverse=True))
    parser = next((base / "components/http_parser" for base in roots
                   if (base / "components/http_parser/http_parser.c").is_file()), None)
    if parser is None:
        pytest.skip("Set IDF_PATH to run the portrait HTTP tests with ESP-IDF's http_parser")
    stack = Path(os.environ.get("VOIP_STACK_REPO", ROOT.parent / "esphome-voip-stack"))
    for header in ("esphome/components/phone_client/worker.h", "esphome/components/voip_stack/voip_stack.h",
                   "esphome/components/lvgl_visibility/lvgl_visibility.h", "esphome/core/defines.h",
                   "esphome/components/switch/switch.h", "jpeg_decoder.h", "esp_heap_caps.h", "lvgl_private.h"):
        path = tmp_path / header
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    obj = tmp_path / "parser.o"
    binary = tmp_path / "call-photo"
    subprocess.run([os.environ.get("CC", "cc"), "-c", parser / "http_parser.c", "-o", obj], check=True)
    subprocess.run([
        os.environ.get("CXX", "c++"), "-std=c++17", "-Wall", "-Wextra", "-Werror",
        *([] if ldap else ["-DSIP_ONLY"]), "-I", tmp_path, "-I", ROOT, "-I", stack, "-I", parser,
        ROOT / "tests/fixtures/call_photo/runtime.cpp",
        stack / "esphome/components/phone_client/net_stream.cpp", obj, "-o", binary,
    ], check=True)
    subprocess.run([binary], check=True, cwd=tmp_path)
