"""Shared browser-phone operations retain their native runtime resource owners."""

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.core import callback

from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_phone_state_ha import phones as phones

pytestmark = pytest.mark.ha


async def test_shutdown_gates_claims_drains_existing_owners_and_preserves_store_identity(hass, phones, tmp_path):
    from custom_components.voip_stack.ha.presentation import browser_phone_data
    from custom_components.voip_stack.ha.presentation import browser_phone_runtime
    from custom_components.voip_stack.ha.configuration.const import HA_SOFTPHONE_STATE_EVENT
    from custom_components.voip_stack.ha.web.websocket_owner import (
        MediaWebSocketOwner, WebSocketOwnerBusyError, async_claim_media_owner,
        async_release_media_owner,
    )

    runtime, registry = phones.runtime, phones.calls
    session = registry.upsert("browser-owner-shutdown", state="ringing", owner="router",
        caller="Office", callee="Kitchen", source_endpoint_id="office", dest_endpoint_id="kitchen")
    registry.claim_endpoint(session.call_id, "kitchen", role="destination")
    pending_route = hass.loop.create_future()
    session.artifacts.pending_route = PendingRoute(future=pending_route)
    stores = runtime.softphones
    store = browser_phone_data._ha_softphone_store(hass, "kitchen")
    store.update(state="ringing", sip_state="ringing", call_id=session.call_id,
                 session_device_id="kitchen-device", video_active=True)
    media = runtime.media
    channels = ("audio", "video")
    maps = {channel: media.owners_for(channel) for channel in channels}
    owners = {channel: MediaWebSocketOwner(websocket=SimpleNamespace(force_close=Mock()))
              for channel in channels}
    key = f"kitchen|{session.call_id}"
    for channel in channels:
        maps[channel][key] = owners[channel]
    capture = hass.loop.create_future()
    media.debug_capture_tasks.add(capture)
    capture.add_done_callback(media.debug_capture_tasks.discard)
    events = []

    @callback
    def observe(event):
        events.append(dict(event.data))

    unsubscribe = hass.bus.async_listen(HA_SOFTPHONE_STATE_EVENT, observe)
    shutdown = asyncio.create_task(browser_phone_runtime._async_shutdown_all(hass))
    try:
        async with asyncio.timeout(1):
            await asyncio.gather(*(owner.handoff_requested.wait() for owner in owners.values()))
        assert media.shutdown.is_set() and pending_route.cancelled()
        assert not shutdown.done()
        with pytest.raises(WebSocketOwnerBusyError):
            await async_claim_media_owner(maps["audio"], media.owner_lock_for("audio"),
                "late-call", MediaWebSocketOwner(), timeout=.1, shutdown_event=media.shutdown)
        for channel in channels:
            owners[channel].websocket.force_close.assert_called_once_with()
            await async_release_media_owner(maps[channel], media.owner_lock_for(channel), key, owners[channel])
        assert not shutdown.done(), "A pending atomic capture must remain part of shutdown"
        capture.set_result(None)
        await shutdown
        await hass.async_block_till_done()
        assert runtime.softphones is stores and browser_phone_data._ha_softphone_store(hass, "kitchen") is store
        assert registry.get_session(session.call_id) is session
        assert store["state"] == "idle" and store["sip_state"] == "idle"
        assert not store.get("call_id") and not store.get("video_active")
        assert store["last_sip_event"] == "shutdown"
        assert all(media.owners_for(channel) is maps[channel] and not maps[channel] for channel in channels)
        assert all(owner.released.is_set() for owner in owners.values())
        assert not media.debug_capture_tasks
        assert [(event["endpoint_id"], event["state"], event["last_sip_event"]) for event in events] == [
            ("kitchen", "idle", "shutdown")]
        (tmp_path / "browser-phone-shutdown.json").write_text(json.dumps({
            "maps_preserved": True, "store_preserved": True, "canonical_session_preserved": True,
            "shutdown_gate_set": media.shutdown.is_set(), "pending_route_cancelled": pending_route.cancelled(),
            "owner_revokes": {channel: owners[channel].websocket.force_close.call_count for channel in channels},
            "capture_drained": not media.debug_capture_tasks,
            "events": [{key: event[key] for key in ("endpoint_id", "state", "last_sip_event")} for event in events],
        }, indent=2))
    finally:
        if not capture.done():
            capture.set_result(None)
        for channel in channels:
            await async_release_media_owner(maps[channel], media.owner_lock_for(channel), key, owners[channel])
        await shutdown
        unsubscribe()


async def test_media_http_request_rejects_bad_document_and_conflicting_account(hass, phones, hass_admin_user):
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.web.media_ws_session import resolve_media_websocket_request

    er.async_get(hass).async_get_or_create("event", "voip_stack", "voip_stack_call_event")
    app = web.Application()
    app["hass"] = hass

    def request(query):
        value = make_mocked_request("GET", "/api/voip_stack/ws?" + query, app=app)
        value["hass_user"] = hass_admin_user
        return value

    selected = "client_id=browser-owner-document&call_id=owned&endpoint_id=kitchen"
    accepted = resolve_media_websocket_request(request(selected + "&device_id=kitchen-device"))
    assert accepted.call_id == "owned" and accepted.endpoint_id == "kitchen"
    with pytest.raises(web.HTTPNotFound):
        resolve_media_websocket_request(request(selected + "&device_id=office-device"))
    with pytest.raises(web.HTTPBadRequest):
        resolve_media_websocket_request(request("client_id=x&endpoint_id=kitchen"))


@pytest.mark.parametrize("reason", [
    "idle", "busy", "declined", "cancelled", "media_incompatible", "transport_unreachable",
    "auth_required_unsupported", "protocol_error", "error",
])
async def test_native_phone_sensor_clears_its_call_for_every_terminal_state(hass, phones, reason):
    from custom_components.voip_stack.sensor import PhoneEndpointCallStateSensor
    from custom_components.voip_stack.pbx.call.phases import LegKind
    from tests.test_native_phone_primitives_ha import platform_for
    from tests.terminal_test_inputs import legacy_intent_for

    entry = hass.config_entries.async_entries("voip_stack")[0]
    platform = platform_for(SimpleNamespace(hass=hass, entry=entry), "sensor")
    sensor = PhoneEndpointCallStateSensor(hass, phones.endpoints.require("kitchen"), phones.endpoints)
    try:
        await platform.async_add_entities([sensor])
        with phones.calls.state_operation():
            session = phones.calls.upsert("current", state="in_call", owner="router",
                source_endpoint_id="kitchen")
            phones.calls.observe_leg(session.call_id, "current-sip", kind=LegKind.SIP,
                role="caller", state="in_call", endpoint_id="kitchen")
            phones.calls.claim_endpoint(session.call_id, "kitchen", role="source")
        await hass.async_block_till_done()
        assert hass.states.get(sensor.entity_id).state == "in_call"
        phones.calls.observe_external_state("previous", reason, endpoint_id="kitchen")
        await hass.async_block_till_done()
        assert phones.calls.get_session(session.call_id) is session and session.live
        assert hass.states.get(sensor.entity_id).state == "in_call"
        await phones.calls.terminate_call_wait(session.call_id,
            intent=legacy_intent_for(phones.calls.terminate_call_wait, reason))
        await hass.async_block_till_done()
        assert hass.states.get(sensor.entity_id).state == "idle"
    finally:
        await platform.async_reset()


async def test_phone_view_reports_own_media_counters_and_keeps_foreign_calls_private(hass, phones):
    from custom_components.voip_stack.ha.presentation.browser_phone_data import _ha_softphone_store
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state

    counters = (
        "video_rtp_tx_packets",
        "video_rtp_rx_packets",
        "video_rtp_dropped_packets",
        "video_drop_addr",
        "video_drop_payload_type",
        "video_drop_error",
        "video_reordered_packets",
        "video_lost_packets",
        "video_duplicate_packets",
        "video_symmetric_rtp_keepalives",
        "video_symmetric_rtp_keepalive_payload_type",
        "video_access_unit_queue_max",
        "video_access_unit_queue_drops",
        "video_browser_keyframe_requests",
        "video_rtcp_rx_packets",
        "video_rtcp_tx_packets",
        "video_rtcp_pli_rx",
        "video_rtcp_fir_rx",
        "video_rtcp_keyframe_requests_to_browser",
        "video_jpeg_normalized",
        "video_jpeg_normalizer_errors",
    )
    office = _ha_softphone_store(hass, "office")
    office.update({counter: index for index, counter in enumerate(counters, start=1)})
    office["rtp_tx_packets"] = 37
    kitchen_view = _ha_softphone_state(hass, "kitchen")
    office_view = _ha_softphone_state(hass, "office")
    for counter in (*counters, "rtp_tx_packets"):
        assert office_view[counter] == office[counter]
        assert kitchen_view[counter] == 0
    for private_map in ("media_debug", "rtp_relays", "sip_client_dialogs", "sip_trunk"):
        assert kitchen_view[private_map] == {}


def test_inbound_ha_alias_uses_configured_location_to_select_the_roster_entry(hass, phones):
    from custom_components.voip_stack.ha.composition.endpoint_call_routing import inbound_route_decision
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    dialer = SimpleNamespace(hass=hass, local_ip="127.0.0.1", config={"sip_port": 5060}, route_resolver=resolver)
    rows = [RosterEntry("main-line", name=hass.config.location_name, sip_uri="sip:101@127.0.0.1:5068")]
    invite = SimpleNamespace(routing_target="ha", identified_source_endpoint_id="", outbound_trunk_id="",
                             received_via_trunk=False)
    decision = inbound_route_decision(dialer, invite, [], rows)
    assert decision.entry == rows[0] and decision.sip_uri == rows[0].sip_uri


async def test_registered_account_list_requires_a_service_response(hass, phones):
    from homeassistant.core import SupportsResponse
    from custom_components.voip_stack.ha.composition.native_services import register_native_services

    await register_native_services(hass)
    assert hass.services.supports_response("voip_stack", "list_accounts") is SupportsResponse.ONLY
