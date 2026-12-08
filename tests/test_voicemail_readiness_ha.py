"""Mailbox setup owns its deadline; a ready conversation has no setup limit."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.apps.voicemail.menu import MenuSettings, VoicemailMenu
from custom_components.voip_stack.drivers.ws.browser_playback import BrowserPlayback
from custom_components.voip_stack.ha.configuration.duration_policy import resolve_service_timeout
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from tests.support.reference_applications import application_fixture, Gate
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


async def test_voicemail_voice_lookup_uses_the_loaded_tts_engine(hass, monkeypatch):
    from homeassistant.components import tts
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.ha.configuration.voicemail_config import prompt_languages, voice_engine

    identity = "tts.mailbox_test"
    assert voice_engine(hass, identity) is None
    assert await async_setup_component(hass, "tts", {"tts": []})

    class MailboxVoice(tts.TextToSpeechEntity):
        _attr_name = "Mailbox test voice"
        _attr_default_language = "it"
        _attr_supported_languages = ["it", "ja"]

    entity = MailboxVoice()
    entity.entity_id = identity
    await hass.data[tts.DATA_COMPONENT].async_add_entities([entity])
    assert voice_engine(hass, identity) is entity
    assert prompt_languages(entity) == ["it"]
    entity._attr_available = False
    assert voice_engine(hass, identity) is None
    assert voice_engine(hass, "tts.missing") is None

    legacy = tts.Provider()
    monkeypatch.setattr(tts, "get_engine_instance", lambda owner, provider: legacy if provider == "legacy" else None)
    assert voice_engine(hass, "legacy") is legacy


@pytest.mark.parametrize("scenario", ["ready_after_six_seconds", "never_ready", "answer_stalled", "hangup"])
async def test_menu_readiness_budget_and_call_cleanup(lab, monkeypatch, scenario):
    terminal = []
    registry, session, driver, host = application_fixture(kind="voicemail",
        terminal=lambda _session, intent: terminal.append((intent.reason, intent.detail)))
    playback = host.playback = BrowserPlayback()
    connection = object()
    playback.attach(connection)
    gate = driver.answer_gate = Gate()
    authorize = AsyncMock(return_value=False)
    monkeypatch.setattr(VoicemailMenu, "_authorize", authorize)
    # Exercise the persisted public minimum instead of bypassing validation.
    if scenario != "ready_after_six_seconds":
        from custom_components.voip_stack.ha.configuration.store import config_entry
        entry = config_entry(lab.hass)
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "service_timeouts": {
            **entry.data["service_timeouts"], "voicemail_menu_setup_timeout": 1}})
    settings = MenuSettings("en", *(resolve_service_timeout(lab.hass, key) for key in (
        "voicemail_menu_setup_timeout", "ivr_prompt_timeout", "ivr_digit_timeout", "ivr_interdigit_timeout")))
    menu = host.policy = VoicemailMenu(host.call, None, "mailbox", "source", settings)
    task = session.create_task(menu.run(), name="mailbox-readiness")
    try:
        await gate.entered.wait()
        if scenario != "answer_stalled":
            gate.release.set()
        if scenario == "ready_after_six_seconds":
            await asyncio.sleep(6)
            assert not task.done()
            playback.ready(connection)
        elif scenario == "hangup":
            await registry.terminate_call_wait(session.call_id,
                intent=TerminationIntent(TerminalReason.REMOTE_HANGUP))
        if scenario != "hangup":
            await asyncio.wait_for(asyncio.shield(task), 2)
        else:
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.wait_for(session.terminated.wait(), 2)
        if scenario in {"never_ready", "answer_stalled"}:
            assert terminal == [(TerminalReason.TIMEOUT, "voicemail_menu_timeout")]
            authorize.assert_not_awaited()
            playback.ready(connection)
            assert not session.live
        elif scenario == "ready_after_six_seconds":
            authorize.assert_awaited_once()
            assert terminal == [(TerminalReason.COMPLETED, "voicemail_menu_complete")]
        else:
            assert terminal == [(TerminalReason.REMOTE_HANGUP, "")]
        assert menu.ivr.closed and menu.ready.is_set()
        assert not registry.sessions and driver.port.closes == 1
        assert host.close_calls == 1
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        gate.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.shutdown()
        await playback.close("test_cleanup")
