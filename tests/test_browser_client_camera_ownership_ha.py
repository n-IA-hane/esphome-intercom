"""Camera choices belong to admitted documents, never their shared account."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.composition.native_services import register_native_services
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_browser_logical_availability_ha import open_browser_ws, ws_request
from .test_owned_video_hold_sequence_ha import (
    source_call as source_call, lab as lab, custom_integrations as custom_integrations,
)
from .test_account_settings_transactions_ha import account
from .test_managed_phones_ha import phone_lab as phone_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("source_call", [True], indirect=True)
@pytest.mark.parametrize("legacy_camera", [False, True])
async def test_two_ws_clients_keep_document_camera_independent_of_legacy_account(
    source_call, hass_ws_client, legacy_camera,
):
    state = source_call
    hass, runtime = state.lab.hass, state.lab.runtime
    endpoint = runtime.endpoints.require(state.endpoint.endpoint_id)
    entry = config_entry(hass)
    hass.config_entries.async_update_entry(entry, data={**entry.data,
        CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    row = ConfigSubentry(subentry_type="phone", title=endpoint.name,
        unique_id="phone:" + endpoint.endpoint_id, data={"kind": "sip_account",
            "name": endpoint.name, "username": endpoint.endpoint_id, "password": "fixture-kept-password",
            "video_enabled": True, "send_video": legacy_camera})
    hass.config_entries.async_add_subentry(entry, row)
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _async_load_ha_softphone_store
    await _async_load_ha_softphone_store(hass, entry, endpoint_id=endpoint.endpoint_id, endpoint_data=dict(row.data))
    before = deepcopy(dict(row.data))
    await register_native_services(hass)
    from homeassistant.setup import async_setup_component
    from custom_components.voip_stack.switch import PhoneEndpointDndSwitch
    from .test_native_phone_primitives_ha import platform_for
    assert await async_setup_component(hass, "switch", {})
    platform = platform_for(SimpleNamespace(hass=hass, entry=entry), "switch")
    await platform.async_add_entities([PhoneEndpointDndSwitch(hass, endpoint, runtime.endpoints)])
    clients = [await open_browser_ws(state.lab, hass_ws_client) for _ in range(2)]
    call = state.lab.calls.get_session(state.call_id)
    scope = {"device_id": endpoint.device_id, "call_id": call.call_id,
             "expected_generation": call.generation, "media_client_id": state.document_id}

    async def snapshots():
        result = []
        for client, document in zip(clients, (state.document_id, "another-browser-card"), strict=True):
            snapshot, _ = await ws_request(client, "voip_stack/ha_softphone_state",
                endpoint_id=endpoint.endpoint_id, media_client_id=document)
            result.append(snapshot)
        return result

    try:
        assert state.video.port.document_can_send
        first, second = await snapshots()
        assert first["send_video"] is True and second["send_video"] is False
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call("voip_stack", "set_send_video",
                {**scope, "media_client_id": "another-browser-card", "send_video": False},
                blocking=True, context=state.context)
        assert state.video.port.document_can_send
        for choice in (False, True, False):
            await hass.services.async_call("voip_stack", "set_send_video", {**scope, "send_video": choice},
                blocking=True, context=state.context)
            assert state.video.port.document_can_send is choice
            assert state.video.port.document_can_receive
            first, second = await snapshots()
            assert first["send_video"] is choice and second["send_video"] is False
            assert dict(row.data) == before
    finally:
        for client in clients:
            await client.close()
        await platform.async_reset()


@pytest.mark.parametrize("choice", [False, True])
async def test_idle_compatibility_camera_action_never_writes_account_default(phone_lab, choice):
    lab = phone_lab
    row = await account(lab, "desk", "desk", "301", send_video=not choice)
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state

    before = deepcopy(dict(row.data))
    with pytest.raises(ServiceValidationError, match="active browser client"):
        await async_set_account_settings(lab.hass, endpoint_id="desk", send_video=choice,
            media_client_id="idle-browser", auto_answer=True)
    assert dict(row.data) == before
    assert _ha_softphone_state(lab.hass, "desk")["send_video"] is False
