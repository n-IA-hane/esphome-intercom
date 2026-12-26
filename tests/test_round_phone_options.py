"""Round phones keep board navigation while sharing the LVGL Options controls."""

import pytest

from tests.native_profile import by_id, nodes, profile, text
from tools.render_lvgl import overlay_policy

pytestmark = [pytest.mark.architecture, pytest.mark.timeout(180)]


def options_page(device, sections):
    pages = device["lvgl"]["pages"]
    options, = [page for page in pages if page["id"].startswith("settings_")]
    assert options["id"] == "settings_continuous_page"
    status = overlay_policy(device)
    assert "target != id(settings_continuous_page)->obj" in status
    for label in ("top_clock_label", "top_battery_label"):
        assert f"lv_obj_set_hidden(id({label}), true)" in status
        assert f"lv_obj_set_hidden(id({label}), false)" in status
    wrapper = by_id(options, "settings_page_wrapper")
    assert wrapper["scrollable"] and "settings_close" in text(options["on_swipe_down"])
    buttons = {row["button"]["id"] for row in wrapper["widgets"] if "button" in row}
    assert buttons == {f"settings_{section}_button" for section in sections}
    if "accounts" in sections:
        accounts = by_id(options, "settings_accounts_controls")
        assert [label["label"]["id"] for label in accounts["widgets"]] == ["ui_sip_accounts"]
        assert "get_account_summaries(" in text(by_id(device["script"], "settings_sync_accounts"))
    assert "settings_sync" not in text(device.get("interval", []))
    assert by_id(options, "ui_aec_mode_dd")["options"] == by_id(device["select"], "aec_mode_select")["options"]
    return options


@pytest.mark.parametrize(("board", "hardware_gain"), [
    ("spotpear-ball-v2", False),
    ("waveshare-s3-touch-lcd-1.85c-box-v2", True),
])
def test_standalone_round_options_share_controls_without_assist_or_playback(board, hardware_gain):
    device = profile(f"voip-only/single-bus/{board}-voip.yaml")
    pages = device["lvgl"]["pages"]
    options = options_page(device, {"audio", "voip", "accounts", "power"})
    # Contacts and the keypad keep their original, opposite entry gestures.
    scripts = {script["id"]: script["then"] for script in device["script"]}
    assert by_id(pages, "call_idle_page")["on_swipe_down"] == [{"script.execute": "call_to_va"}]
    assert by_id(pages, "call_dialer_page")["on_swipe_up"] == [{"script.execute": "call_to_settings"}]
    for action in ("call_to_va", "call_to_settings"):
        assert scripts[action] == [{"script.execute": "settings_open"}]
    assert "voip_dialer_active" not in text(scripts["settings_close"])
    assert "target != id(call_dialer_page)->obj" in overlay_policy(device)

    controls = {item["id"]: item for item in nodes(options) if item.get("id", "").startswith("ui_")}
    assert {"ui_wake_word_sw", "ui_playback_vol_slider", "ui_sendspin_pairing_label"}.isdisjoint(controls)
    assert ("ui_input_gain_slider" in controls) is hardware_gain
    assert ("ui_reference_gain_slider" in controls) is hardware_gain
    registrations = text([entry for entry in device["esphome"]["on_boot"] if "settings_sync_widgets" in text(entry)])
    for widget, owner in (
        ("ui_speaker_vol_slider", "master_volume"), ("ui_mic_vol_slider", "mic_gain"),
        ("ui_speaker_mute_sw", "speaker_mute"), ("ui_mic_mute_sw", "mute"),
        ("ui_aec_sw", "aec_switch"), ("ui_aec_mode_dd", "aec_mode_select"),
        ("ui_auto_answer_sw", "auto_answer_switch"), ("ui_auto_answer_sound_sw", "auto_answer_sound"),
        ("ui_dnd_sw", "dnd_switch"), ("ui_receive_caller_images_sw", "receive_caller_images"),
        ("ui_screen_dim_after_slider", "screen_dim_after"),
        ("ui_screen_dim_percent_slider", "screen_dim_percent"),
        ("ui_screen_timeout_slider", "screen_timeout"),
    ):
        event = "on_release" if widget.endswith("_slider") else "on_change"
        assert owner in text(controls[widget][event])
        assert registrations.count(f"id({owner}).add_on_state_callback") == 1


@pytest.mark.parametrize("with_phone", [True, False])
def test_v1_full_preserves_its_direct_swipe_from_assist_to_contacts_or_options(with_phone):
    settings = {} if with_phone else {"firmware_features": ("voice", "wake_word", "display")}
    device = profile("experimental/waveshare-s3-touch-lcd-1.85c/"
                     "waveshare-s3-touch-lcd-1.85c-box-full-afe.yaml", **settings)
    sections = {"audio", "voice", "power"}
    if with_phone:
        sections.update(("voip", "accounts", "sendspin"))
    options = options_page(device, sections)
    assert int(by_id(options, "settings_audio_button")["width"]) == 255
    assert "ui_wake_word_sw" in text(by_id(options, "settings_voice_controls"))
    pages = device["lvgl"]["pages"]
    up = "swipe_to_voip" if with_phone else "settings_open"
    assert by_id(pages, "idle_page")["on_swipe_up"] == [{"script.execute": up}]
    if with_phone:
        assert by_id(pages, "call_idle_page")["on_swipe_up"] == [{"script.execute": "call_to_settings"}]
        assert "ui_voip_gain_slider" in text(by_id(options, "settings_voip_controls"))
    else:
        assert "ui_sip_accounts" not in text(options)


@pytest.mark.parametrize("recipe", [
    "voip-only/single-bus/spotpear-ball-v2-voip.yaml",
    "full-experience/single-bus/spotpear-ball-v2-full-afe.yaml",
    "voip-only/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-voip.yaml",
    "experimental/waveshare-s3-touch-lcd-1.85c/waveshare-s3-touch-lcd-1.85c-box-full-afe.yaml",
])
def test_round_static_icons_stay_dim_and_navigation_buttons_show_their_target(recipe):
    display = profile(recipe)["lvgl"]
    for name in ("top_clock_label", "top_battery_label"):
        assert by_id(display["top_layer"], name)["text_color"] == 0x606060
    contacts = by_id(display["pages"], "call_idle_page")
    if recipe == "full-experience/single-bus/spotpear-ball-v2-full-afe.yaml":
        dialer = by_id(display["pages"], "call_dialer_page")
        for page, name, glyph, action in (
            (contacts, "call_idle_keypad_btn", "\U000F061C", "call_to_dialer"),
            (dialer, "call_dial_contacts_btn", "\U000F06CB", "dialer_to_contacts"),
        ):
            button = by_id(page, name)
            assert button["on_short_click"] == [{"script.execute": action}]
            widget, = button["widgets"]
            assert widget["label"]["text"] == glyph
            assert widget["label"]["text_color"] == 0x66D9FF
        return
    icon, = [label for label in nodes(contacts) if label.get("text") == "\U000F06CB"]
    assert icon["text_color"] == 0x606060
