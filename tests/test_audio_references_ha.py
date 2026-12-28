"""Saved HA audio selections keep working across a VoIP media folder move."""

from contextlib import aclosing
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.apps.queue.policy import QueuePolicy
from custom_components.voip_stack.ha.composition.queue.prompts import prompt_audio
from custom_components.voip_stack.ha.composition.routing.incoming_offer import incoming_presentation
from custom_components.voip_stack.ha.configuration.queue_config import initial_queue_policy, stored_prompts
from custom_components.voip_stack.ha.runtime import media_references
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision

from .test_announcement_media_ha import media_file as media_file
from .test_managed_phones_ha import phone_lab as phone_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("folder", ["voip_stack", "VoIP_Stack"])
async def test_queue_recording_plays_from_the_moved_folder(hass, media_file, tmp_path, folder):
    _, pcm = media_file
    directory = tmp_path / "VoIP_Stack" / "Reception"
    directory.mkdir(parents=True)
    (tmp_path / "notice.wav").rename(directory / "Welcome message.wav")
    selected = f"media-source://media_source/local/{folder}/Reception/Welcome message.wav"
    rows = stored_prompts([{"event": "welcome", "media": {"media_content_id": selected}}])
    policy = QueuePolicy.from_data(initial_queue_policy({"announcements": rows}))
    prompt = policy.prompt("welcome")
    assert prompt is not None
    async with aclosing(prompt_audio(hass, policy, prompt, "Reception", 1)) as audio:
        assert b"".join([chunk async for chunk in audio]) == pcm
    assert prompt.media == selected


async def test_ringtone_delivers_current_native_source_without_editing_saved_profile(phone_lab, tmp_path):
    lab = phone_lab
    lab.hass.config.media_dirs = {"office": str(tmp_path)}
    original = "media-source://media_source/office/voip_stack/bell.wav"
    row = ConfigSubentry(subentry_type="ringtone", title="Bell", unique_id="ringtone:bell",
                         data={"name": "Bell", "alert_info": "desk", "media": original})
    lab.hass.config_entries.async_add_subentry(lab.entry, row)
    lab.runtime.trunk_config["ringtone_id"] = row.subentry_id
    invite = SimpleNamespace(routing_caller="405", caller="Reception", received_via_trunk=True,
                             caller_uri="sip:405@pbx.invalid", trunk_id="")
    offer = incoming_presentation(lab.hass, invite, "", RouteDecision(RouteAction.DIRECT), None)
    assert offer.ringtone_source == "media-source://media_source/office/VoIP_Stack/bell.wav"
    assert offer.alert_info == "desk"
    assert row.data["media"] == original


async def test_audio_alias_is_scoped_to_ha_and_its_active_media_directory(hass, tmp_path, monkeypatch):
    hass.config.media_dirs = {"other": str(tmp_path / "other"), "local": str(tmp_path)}
    hass.config.internal_url = "http://ha.example.test:8123"
    original = "/media/local/voip_stack/wait%20here.wav?source=voip_stack#part"
    canonical = "/media/local/VoIP_Stack/wait%20here.wav?source=voip_stack#part"
    for base in ("", hass.config.internal_url):
        assert media_references.audio_reference(hass, base + original) == base + canonical
    for untouched in (
        "https://cdn.example.test" + original,
        "media-source://media_source/other/voip_stack/a.wav",
        "media-source://media_source/local/nested/voip_stack/a.wav",
        "media-source://media_source/local/voip_stack_extra/a.wav",
        "media-source://other/local/voip_stack/a.wav",
        "file:///media/local/voip_stack/a.wav",
    ):
        assert media_references.audio_reference(hass, untouched) == untouched

    monkeypatch.setattr(media_references, "legacy_media_pending", lambda _hass: True)
    for saved in (original, "media-source://media_source/local/voip_stack/notice.wav"):
        assert media_references.audio_reference(hass, saved) == saved
