"""Live document presence selects unavailable versus no-answer policy.

These in-process HA and loopback SIP tests do not qualify browser audio or ESPs.
"""

import asyncio
from dataclasses import replace
import re

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.trigger import TriggerConfig
import pytest

from custom_components.voip_stack.ha.automation.automation_context import current_execution
from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
from custom_components.voip_stack.ha.directory.peer_snapshot import async_build_peer_snapshot
from custom_components.voip_stack.ha.configuration.phone_config import (
    endpoint_from_data, endpoint_from_subentry, sync_registry_from_entry,
)
from custom_components.voip_stack.ha.diagnostics.runtime_diagnostics import runtime_resource_snapshot
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.trigger import PhoneStateTrigger
from custom_components.voip_stack.ha.web.websocket_api import async_register_websocket_api

from .test_sip_phone_transfers_ha import registered_phones as registered_phones
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


@pytest.fixture
async def logical_browser(trunks, registered_phones, request, monkeypatch):
    from custom_components.voip_stack.ha.sip import invite_router
    from custom_components.voip_stack.ha.directory import peer_snapshot

    entry = config_entry(trunks.hass)
    settings = getattr(request, "param", {})
    timeout = settings.get("ringing_timeout", 1)
    subentry = ConfigSubentry(
        subentry_type="phone", title="Casa", unique_id="phone:casa",
        data={
            "endpoint_id": "casa", "name": "Casa", "extension": settings.get("extension", "221"),
            "kind": "browser", "enabled": True,
            "call_policy": {
                "unavailable": {"kind": "contact", "target": "transfer_b"},
                "ringing_timeout": timeout,
                "no_answer": {"kind": "contact", "target": "transfer_c"},
            },
        },
    )
    trunks.hass.config_entries.async_add_subentry(entry, subentry)
    entity = er.async_get(trunks.hass).async_get_or_create(
        "event", "voip_stack", "browser-casa-call", config_entry=entry,
        suggested_object_id="browser_casa_call",
    )
    endpoint = replace(
        endpoint_from_subentry(entry, subentry), device_id="browser-casa",
        entity_ids=(entity.entity_id,),
    )
    trunks.runtime.endpoints.register(endpoint)
    # The reused transfer fixture freezes its directory. Exercise real configured
    # phone/contact discovery instead, including changes made after startup.
    peer_snapshot.async_build_peer_snapshot.side_effect = async_build_peer_snapshot
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", roster_from_peers)
    monkeypatch.setattr(invite_router, "_roster_from_peers", roster_from_peers)
    trunks.browser_subentry = subentry
    assert not trunks.runtime.browser_documents.counts
    # The independent peers have completed real REGISTER before this fixture.
    assert all(trunks.runtime.endpoints.require(name).availability.value == "available"
               for name in ("transfer_a", "transfer_b", "transfer_c"))
    from custom_components.voip_stack.ha.composition.browser_document_runtime import bind_entry_documents

    documents = bind_entry_documents(trunks.hass, trunks.runtime)
    try:
        yield trunks
    finally:
        documents.close()


async def public_phone(lab):
    return await lab.hass.services.async_call(
        "voip_stack", "get_phone_state", {"device_id": "browser-casa"},
        blocking=True, return_response=True,
    )


def resources(lab):
    return runtime_resource_snapshot(
        lab.calls, rtp_port_pool=lab.runtime.rtp_port_pool,
        call_artifacts=lab.calls, browser_media=lab.runtime.media,
        runtime_tasks=lab.runtime.tasks,
    )


def assert_no_browser_media_owner(lab):
    counts = resources(lab)["resource_counts"]
    for key in ("active_audio_sessions", "active_video_sessions", "audio_ws_owners",
                "video_ws_owners", "media_identity_locks"):
        assert counts[key] == 0, (key, counts)


async def end_call(lab, caller):
    await asyncio.to_thread(caller.hangup)
    async with asyncio.timeout(3):
        while lab.calls.sessions:
            await asyncio.sleep(.01)
    assert resources(lab)["call_scoped_quiescent"], resources(lab)


async def ws_request(client, command, **kwargs):
    message = {"type": command, **kwargs}
    await client.send_json_auto_id(message)
    async with asyncio.timeout(3):
        while True:
            reply = await client.receive_json()
            if reply["type"] == "result" and reply["id"] == message["id"]:
                assert reply["success"], reply
                return reply.get("result"), message["id"]


async def browser_snapshot(client, endpoint_id="casa"):
    result, _ = await ws_request(
        client, "voip_stack/ha_softphone_state", endpoint_id=endpoint_id,
    )
    return result


async def open_browser_ws(lab, hass_ws_client):
    client = await hass_ws_client(lab.hass)
    async_register_websocket_api(lab.hass)
    return client


async def test_configured_unregistered_sip_phone_stays_offline(lab):
    endpoint = replace(endpoint_from_data(
        config_entry(lab.hass),
        {"endpoint_id": "unregistered", "name": "Unregistered", "kind": "sip_account",
         "username": "unregistered", "enabled": True},
    ), device_id="unregistered-device")
    lab.runtime.endpoints.register(endpoint)
    state = await lab.hass.services.async_call(
        "voip_stack", "get_phone_state", {"device_id": endpoint.device_id},
        blocking=True, return_response=True,
    )
    assert state["availability"] == "offline" and state["state"] == "unavailable"
    assert_no_browser_media_owner(lab)
    assert resources(lab)["call_scoped_quiescent"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("transport", ["udp", "tcp"])
@pytest.mark.parametrize("live_document", [False, True])
async def test_document_presence_selects_unavailable_or_noanswer_policy(
    logical_browser, registered_phones, transport, live_document, hass_ws_client,
):
    lab = logical_browser
    endpoint = getattr(lab, "browser_endpoint_id", "casa")
    caller, unavailable, noanswer = registered_phones
    ringing, actions = [], []
    subject = PhoneStateTrigger(
        lab.hass, TriggerConfig("voip_stack.phone_state_changed",
            options={"phone": "browser-casa", "to": "ringing"}),
    )

    def record(payload, _description, _context):
        async def action():
            execution = current_execution.get()
            ringing.append((payload, execution.token if execution is not None else None))
        task = asyncio.create_task(action())
        actions.append(task)
        return task

    detach = await subject.async_attach_runner(record)
    client = await open_browser_ws(lab, hass_ws_client)
    if live_document:
        await ws_request(client, "voip_stack/subscribe_browser_terminal", endpoint_id=endpoint,
                         document_id="browser-document-casa", connection_epoch=1)
    try:
        before = await public_phone(lab)
        assert before["state"] == ("idle" if live_document else "unavailable")
        assert before["availability"] == ("available" if live_document else "offline")
        assert_no_browser_media_owner(lab)
        target = f'sip:221@127.0.0.1:{lab.runtime.transport_config["sip_port"]};transport={transport}'
        await asyncio.to_thread(caller.command, f"/dial {target}")
        async with asyncio.timeout(4):
            while not ("Call established" in caller.read() and any(
                "Call established" in peer.read() for peer in (unavailable, noanswer)
            )):
                await asyncio.sleep(.01)
        assert ("Call established" in unavailable.read()) is (not live_document)
        assert ("Call established" in noanswer.read()) is live_document
        await asyncio.gather(*actions)
        assert len(ringing) == int(live_document)
        if live_document:
            phone, token = ringing[0]
            assert phone["phone"]["state"] == "ringing"
            assert token is not None
            assert phone["call"]["call_id"] == token.call_id
        assert lab.runtime.browser_documents.count(endpoint) == int(live_document)
        assert_no_browser_media_owner(lab)
        assert caller.read().count("Call established") == 1
    finally:
        detach()
        await client.close()
        await lab.hass.async_block_till_done()
        await end_call(lab, caller)
    assert (await public_phone(lab))["state"] == "unavailable"


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_document_contact_and_view_lifetime_are_separate_from_enabled_state(
    logical_browser, hass_ws_client,
):
    lab = logical_browser
    endpoint = getattr(lab, "browser_endpoint_id", "casa")
    client = await open_browser_ws(lab, hass_ws_client)
    try:
        state = await browser_snapshot(client, endpoint)
        assert not state["available"] and state["enabled"]
        assert state["connected_documents"] == 0
        assert state["sip_udp_ready"] and state["sip_tcp_ready"]
        _, view = await ws_request(client, "voip_stack/subscribe_ha_softphone_state", endpoint_id=endpoint)
        assert (await browser_snapshot(client, endpoint))["connected_documents"] == 0
        _, contact = await ws_request(client, "voip_stack/subscribe_browser_terminal", endpoint_id=endpoint,
                                      document_id="browser-document-casa", connection_epoch=1)
        assert (await browser_snapshot(client, endpoint))["connected_documents"] == 1
        await ws_request(client, "unsubscribe_events", subscription=view)
        state = await browser_snapshot(client, endpoint)
        assert state["available"] and state["enabled"] and state["connected_documents"] == 1
        entry = config_entry(lab.hass)
        lab.hass.config_entries.async_update_subentry(
            entry, lab.browser_subentry, data={**lab.browser_subentry.data, "enabled": False},
        )
        sync_registry_from_entry(lab.hass, entry)
        state = await browser_snapshot(client, endpoint)
        assert not state["available"] and not state["enabled"]
        assert state["connected_documents"] == 1
        assert (await public_phone(lab))["state"] == "unavailable"
        await ws_request(client, "unsubscribe_events", subscription=contact)
        assert (await browser_snapshot(client, endpoint))["connected_documents"] == 0
        assert_no_browser_media_owner(lab)
        assert resources(lab)["call_scoped_quiescent"]
    finally:
        await client.close()
        await lab.hass.async_block_till_done()
    assert not lab.runtime.browser_documents.counts


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("transport", ["udp", "tcp"])
async def test_disabled_browser_rejects_without_using_phone_policy(
    logical_browser, registered_phones, transport, record_property,
):
    lab = logical_browser
    caller, unavailable, noanswer = registered_phones
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_subentry(
        entry, lab.browser_subentry, data={**lab.browser_subentry.data, "enabled": False},
    )
    sync_registry_from_entry(lab.hass, entry)
    assert (await public_phone(lab))["availability"] == "unavailable"
    output_start = len(caller.read())
    target = f'sip:221@127.0.0.1:{lab.runtime.transport_config["sip_port"]};transport={transport}'
    await asyncio.to_thread(caller.command, f"/dial {target}")
    try:
        async with asyncio.timeout(3):
            while not (final := re.search(r"\b(4\d\d)\b", caller.read()[output_start:])):
                await asyncio.sleep(.01)
        record_property("sip_final_status", int(final[1]))
        assert "Call established" not in unavailable.read()
        assert "Call established" not in noanswer.read()
        assert (await public_phone(lab))["state"] == "unavailable"
    finally:
        await end_call(lab, caller)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("logical_browser", [{"ringing_timeout": 3}], indirect=True)
@pytest.mark.parametrize("transport", ["udp", "tcp"])
async def test_late_view_preserves_document_and_service_answer_cancels_noanswer(
    logical_browser, registered_phones, hass_ws_client, transport, dial_target="221",
):
    from .document_media_test_inputs import connected_document, document_context

    lab = logical_browser
    endpoint = getattr(lab, "browser_endpoint_id", "casa")
    caller, unavailable, noanswer = registered_phones
    client = await open_browser_ws(lab, hass_ws_client)
    answer = media_context = None
    try:
        assert (await browser_snapshot(client, endpoint))["connected_documents"] == 0
        await ws_request(client, "voip_stack/subscribe_browser_terminal", endpoint_id=endpoint,
                         document_id="browser-document-casa", connection_epoch=1)
        target = f'sip:{dial_target}@127.0.0.1:{lab.runtime.transport_config["sip_port"]};transport={transport}'
        await asyncio.to_thread(caller.command, f"/dial {target}")
        async with asyncio.timeout(3):
            while (phone := await public_phone(lab))["state"] != "ringing":
                await asyncio.sleep(.01)
        call_id = phone["calls"][0]["call_id"]
        generation = phone["calls"][0]["generation"]
        assert_no_browser_media_owner(lab)
        _, subscription = await ws_request(
            client, "voip_stack/subscribe_ha_softphone_state", endpoint_id=endpoint,
        )
        state = await browser_snapshot(client, endpoint)
        assert state["available"] and state["connected_documents"] == 1
        assert_no_browser_media_owner(lab)
        answer = asyncio.create_task(lab.hass.services.async_call(
            "voip_stack", "answer", {"device_id": "browser-casa", "call_id": call_id,
                "media_client_id": "browser-document-casa", "expected_generation": generation,
                "dial_id": state["dial_id"]}, blocking=True,
            context=document_context(lab.runtime, endpoint, "browser-document-casa")))
        # A document can answer before the user grants microphone access.
        # Witness the remote SIP answer while no audio or video socket exists.
        await asyncio.wait_for(answer, 2)
        await asyncio.to_thread(caller.wait_for, "Call established", 3)
        assert_no_browser_media_owner(lab)
        media_context = connected_document(lab, endpoint, "browser-document-casa")
        await media_context.__aenter__()
        answered = await public_phone(lab)
        assert answered["state"] == "in_call"
        assert answered["calls"][0]["call_id"] == call_id
        assert answered["calls"][0]["generation"] == generation
        await ws_request(client, "unsubscribe_events", subscription=subscription)
        assert (await browser_snapshot(client, endpoint))["connected_documents"] == 1
        # The production document port, grant and READY path run above; only
        # this test's WebSocket network boundary is represented by a fixture.
        # Observe beyond the configured deadline to prove answer cancels fallback.
        await asyncio.sleep(3.1)
        assert (await public_phone(lab))["state"] == "in_call"
        assert "Call established" not in unavailable.read()
        assert "Call established" not in noanswer.read()
        await lab.hass.services.async_call(
            "voip_stack", "hangup", {"device_id": "browser-casa", "call_id": call_id},
            blocking=True,
        )
    finally:
        if answer is not None:
            if not answer.done():
                answer.cancel()
            await asyncio.gather(answer, return_exceptions=True)
        if media_context is not None:
            await media_context.__aexit__(None, None, None)
        await client.close()
        await lab.hass.async_block_till_done()
        await end_call(lab, caller)
    assert (await public_phone(lab))["state"] == "unavailable"


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_migrated_account_stream_uses_canonical_username(logical_browser, hass_ws_client):
    """Legacy HA event references must not drop the account's browser update."""
    from custom_components.voip_stack.ha.presentation.browser_phone_data import _ha_softphone_store
    from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _publish_ha_softphone_state

    lab = logical_browser
    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={
        **entry.data, "legacy_phone_references": {"browser:old-native-id": "casa"},
    })
    client = await open_browser_ws(lab, hass_ws_client)
    try:
        _, subscription = await ws_request(
            client, "voip_stack/subscribe_ha_softphone_state", endpoint_id="casa",
        )
        _ha_softphone_store(lab.hass, "casa")["last_sip_reason"] = "account-stream-witness"
        _publish_ha_softphone_state(lab.hass, endpoint_id="casa")
        await lab.hass.async_block_till_done()
        async with asyncio.timeout(2):
            while True:
                message = await client.receive_json()
                payload = message.get("event", {})
                if message.get("id") == subscription and payload.get("last_sip_reason") == "account-stream-witness":
                    assert payload["endpoint_id"] == "casa"
                    break
    finally:
        await client.close()
        await lab.hass.async_block_till_done()
