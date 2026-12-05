"""A mixed account's document winner retains the caller's native participation."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from dataclasses import replace

from homeassistant.config_entries import ConfigSubentry
import pytest

from custom_components.voip_stack.ha.presentation.browser_phone_data import _ha_softphone_store
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.ha.configuration.store import config_entry
from .native_document_test_inputs import (
    answer_call, drain_tasks, exchange_pcm, ready_audio, register_documents, until,
)
from .test_shared_account_fork_ha import (
    assert_no_active_calls,
    shared_account as shared_account,
    canonical_browser as canonical_browser,
    logical_browser as logical_browser,
    registered_phones as registered_phones,
    trunks as trunks,
    lab as lab,
)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 20}], indirect=True)
async def test_mixed_account_browser_winner_retains_source_media_and_control(
    shared_account, hass_admin_user,
):
    lab, _, handsets = shared_account
    entry = config_entry(lab.hass)
    data = {**lab.browser_subentry.data, "endpoint_id": "source", "name": "Source",
        "username": "Source", "password": "test-only-password", "extension": "223",
        "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:source"}]}
    subentry = ConfigSubentry(subentry_type="phone", title="Source", unique_id="phone:source", data=data)
    lab.hass.config_entries.async_add_subentry(entry, subentry)
    source = replace(endpoint_from_subentry(entry, subentry), device_id="source-device")
    lab.runtime.endpoints.register(source)
    lab.runtime.ha_bindings.refresh_config()
    registrar = integration_services(lab.hass).get("registrar")
    registrar.update_accounts([*registrar.accounts.values(),
        SipAccount(source.username, source.name, data["password"], extension="223")])
    destination = lab.runtime.endpoints.require(lab.browser_endpoint_id)
    context = await register_documents(lab, (source, destination), hass_admin_user,
        ("source-card", "destination-card"))
    _ha_softphone_store(lab.hass, source.endpoint_id).update(
        state="idle", call_id="previous-completed-call")
    tasks = []
    try:
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "source-device", "destination": "Casa", "media_client_id": "source-card",
            "send_video": False, "receive_video": False,
        }, blocking=True, return_response=True, context=context))
        tasks.append(command)
        caller_audio = await ready_audio(lab, source.endpoint_id, "source-card", tasks, command=command)
        reply = await command
        endpoint = lab.runtime.endpoints.require(source.endpoint_id)
        assert endpoint.active_call_id
        assert reply["call"]["call_id"] == endpoint.active_call_id, reply
        assert reply["call"]["call_id"] != "previous-completed-call"
        assert reply["call"]["state"] in {"calling", "connecting", "remote_ringing", "ringing", "in_call"}
        call_id = reply["call"]["call_id"]
        session = lab.calls.get_session(call_id)
        caller_leg = find_document_participant(session, source.endpoint_id)
        caller_identity = caller_leg, caller_leg.driver, caller_leg.media, document_audio_port(caller_leg)
        lease = document_audio_port(caller_leg).document
        await until(lambda: _ha_softphone_state(lab.hass, lab.browser_endpoint_id)["state"] == "ringing")
        for handset in handsets:
            await asyncio.to_thread(handset.wait_for, "Incoming call", 4)
        callee_audio = await answer_call(lab, session, destination, "destination-card", context, tasks,
            accept_video=False)
        assert lab.calls.get_session(call_id) is session and session.state == "in_call"
        assert _ha_softphone_state(lab.hass, source.endpoint_id)["can_attach_media"], (
            session.owner, session.endpoint_claims,
            [(leg.leg_id, leg.endpoint_id, leg.role, leg.phase) for leg in session.legs.values()])
        assert source.endpoint_id in session.endpoint_claims
        assert session.legs[caller_leg.leg_id] is caller_leg
        assert (caller_leg, caller_leg.driver, caller_leg.media, document_audio_port(caller_leg)) == caller_identity
        assert document_audio_port(caller_leg).document is lease and lease.current
        assert caller_leg.driver.current()
        winner = find_document_participant(session, destination.endpoint_id)
        assert winner.media_client_id == "destination-card" and winner.driver.answered
        await exchange_pcm(caller_audio.socket, callee_audio.socket, 60)
        await exchange_pcm(callee_audio.socket, caller_audio.socket, 90)
        await assert_no_active_calls(handsets)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "source-device", "call_id": call_id,
        }, blocking=True, context=context)
        await until(lambda: not lab.calls.sessions)
        await assert_no_active_calls(handsets)
        assert lease.released.is_set()
    finally:
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP, detail="test_cleanup"))
            if barrier is not None:
                await barrier
        await drain_tasks(tasks)
