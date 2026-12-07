"""Public two-browser Answer arbitration at the phone's voicemail deadline."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import struct
from types import SimpleNamespace

import pytest
from aiohttp import WSMsgType
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.pbx.call.call_scope import call_belongs_to_endpoint
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.pbx.call.phases import LegPhase
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.ha.diagnostics.runtime_diagnostics import runtime_resource_snapshot
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT
from custom_components.voip_stack.ha.presentation.browser_phone_data import _browser_phone_store
from tests.terminal_test_inputs import legacy_intent_from
from tests.support.virtual_clock import VirtualClock

from .browser_document_test_inputs import connect_browser
from .native_document_test_inputs import (
    answer_call,
    begin_call,
    drain_tasks,
    exchange_pcm,
    until,
)
from .test_automation_originate_ha import lab as lab
from .test_browser_phone_policy_ha import browser_lab as browser_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("winner", ["answer", "voicemail"])
async def test_two_browser_answer_arbitrates_with_committed_voicemail(
    browser_lab, tmp_path, record_property, winner,
):
    """A retired callee cannot answer or disturb the caller's new application."""
    current = browser_lab
    clock = VirtualClock()
    previous_clock = current.calls.clock
    current.calls.clock = clock
    current.hass.config.config_dir = str(tmp_path)
    current.hass.config.media_dirs = {"local": str(tmp_path / "media")}
    entry = config_entry(current.hass)
    current.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="phone", title="Kitchen", unique_id="phone:kitchen",
        data={
            "endpoint_id": "kitchen",
            "name": "kitchen",
            "kind": "browser",
            "voicemail": {"enabled": True, "max_seconds": 60},
        },
    ))
    current.runtime.endpoints.update("kitchen", policy=PhonePolicy.from_data({
        "ringing_timeout": 10,
        "no_answer": {"kind": "voicemail", "target": "kitchen"},
    }))
    entity = er.async_get(current.hass).async_get_or_create(
        "event", "voip_stack", "answer-race-third-call",
        config_entry=entry, suggested_object_id="third_call",
    )
    current.runtime.endpoints.register(PhoneEndpoint(
        endpoint_id="third", name="Third phone", device_id="device-third",
        kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf"}),
        entity_ids=(entity.entity_id,),
    ))
    connect_browser(
        current.runtime, "third", document_id="third-owner",
        user_id=current.context.user_id,
    )
    ringing = asyncio.Event()
    recording = asyncio.Event()
    application_answered = asyncio.Event()
    projections = []

    @callback
    def observe(event):
        projections.append(dict(event.data))
        if event.data.get("endpoint_id") == "kitchen" and event.data.get("state") == "ringing":
            ringing.set()
        if event.data.get("event_type") == "answered":
            application = current.calls.resource_for(event.data["call_id"], "voicemail")
            if application is not None and application.playback is not None:
                application_answered.set()
        if event.data.get("event_type") == "voicemail_recording":
            recording.set()

    unsubscribe = current.hass.bus.async_listen(CALL_EVENT, observe)
    call_id = ""
    tasks = []
    documents = []
    try:
        session, caller_audio, originate = await begin_call(
            current, current.runtime.endpoints.require("browser"), "kitchen",
            "browser-owner", current.context, tasks,
        )
        call_id = session.call_id
        documents.append(caller_audio)
        await originate
        await asyncio.wait_for(ringing.wait(), 2)
        assert _browser_phone_store(current.hass, "kitchen")["call_id"] == call_id
        assert call_id and current.calls.get_session(call_id) is session
        token = session.token
        # The admitted Dial owns the answer window. Observe its real scheduler
        # boundary instead of requiring the removed parallel policy timer.
        await until(lambda: any(handle.when == 10 for handle in clock.pending))
        deadlines = tuple(handle for handle in clock.pending if handle.when == 10)
        dial = session.artifacts.dial_attempt
        assert dial is not None and dial.routing_current
        assert current.calls.resource_for(call_id, "deadline:phone_policy") is None
        caller_leg = find_document_participant(session, "browser")
        caller_driver = caller_leg.driver
        caller_port = document_audio_port(caller_leg)
        caller_lease = caller_port.document
        caller_grant = session.controllers.document_grant_for(caller_leg.leg_id)
        offered_kitchen = find_document_participant(session, "kitchen")
        assert offered_kitchen is not None
        assert call_belongs_to_endpoint(current.calls, call_id, "browser")
        assert call_belongs_to_endpoint(current.calls, call_id, "kitchen")
        answer = {
            "device_id": "device-kitchen",
            "call_id": call_id,
            "media_client_id": "kitchen-owner",
        }

        # The third phone is authenticated and present, but never a participant.
        with pytest.raises(ServiceValidationError):
            await current.hass.services.async_call("voip_stack", "answer", {
                **answer, "device_id": "device-third", "media_client_id": "third-owner",
            }, blocking=True, context=current.context)
        assert current.calls.get_session(call_id) is session
        assert _browser_phone_store(current.hass, "kitchen")["state"] == "ringing"

        if winner == "answer":
            callee_audio = await answer_call(
                current, session, current.runtime.endpoints.require("kitchen"),
                "kitchen-owner", current.context, tasks,
            )
            documents.append(callee_audio)
            connection = current.calls.resource_for(call_id, "relay")
            control = session.control
            callee_leg = find_document_participant(session, "kitchen")
            callee_driver = callee_leg.driver
            callee_port = document_audio_port(callee_leg)
            callee_lease = callee_port.document
            callee_grant = session.controllers.document_grant_for(callee_leg.leg_id)
            clock.advance(10)
            for deadline in deadlines:
                # A callback already queued before cancellation is also inert.
                deadline.callback()
            assert session.token == token
            assert session.state == "in_call"
            assert session.control is control
            assert current.calls.resource_for(call_id, "relay") is connection
            assert current.calls.resource_for(call_id, "voicemail") is None
            assert find_document_participant(session, "kitchen") is offered_kitchen is callee_leg
            assert callee_leg.driver is callee_driver
            assert document_audio_port(callee_leg) is callee_port
            assert callee_port.document is callee_lease
            assert session.controllers.document_grant_for(callee_leg.leg_id) is callee_grant
            await exchange_pcm(caller_audio.socket, callee_audio.socket, 2000)
            await exchange_pcm(callee_audio.socket, caller_audio.socket, -3000)
            assert session.control is control
            assert current.calls.resource_for(call_id, "relay") is connection
            assert current.calls.resource_for(call_id, "voicemail") is None
        else:
            clock.advance(10)  # Let the actual Dial expire before delivering Answer.
            await asyncio.wait_for(application_answered.wait(), 3)
            await asyncio.wait_for(recording.wait(), 3)
            application = current.calls.resource_for(call_id, "voicemail")
            media = current.calls.resource_for(call_id, "relay")
            assert application is not None and media is application.media
            assert session.token == token and session.owner == "voicemail"
            assert _browser_phone_store(current.hass, "kitchen")["state"] == "idle"
            assert not call_belongs_to_endpoint(current.calls, call_id, "kitchen")
            assert call_belongs_to_endpoint(current.calls, call_id, "browser")
            assert not current.runtime.endpoints.require("kitchen").active_call_id
            assert current.runtime.endpoints.require("browser").active_call_id == call_id
            with pytest.raises(ServiceValidationError) as stale_answer:
                await current.hass.services.async_call(
                    "voip_stack", "answer", answer, blocking=True, context=current.context,
                )
            assert stale_answer.value.translation_key == "call_not_ringing"
            assert stale_answer.value.translation_placeholders == {"call_id": call_id}
            assert "no longer ringing" in str(stale_answer.value)
            record_property("late_answer_error", str(stale_answer.value))
            with pytest.raises(ServiceValidationError, match="another phone endpoint"):
                await current.hass.services.async_call("voip_stack", "answer", {
                    **answer, "device_id": "device-third", "media_client_id": "third-owner",
                }, blocking=True, context=current.context)
            assert session.token == token and session.owner == "voicemail"
            assert current.calls.resource_for(call_id, "voicemail") is application
            assert current.calls.resource_for(call_id, "relay") is media
            assert _browser_phone_store(current.hass, "browser")["state"] == "in_call"
            assert _browser_phone_store(current.hass, "kitchen")["state"] == "idle"
            assert offered_kitchen.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
            assert find_document_participant(session, "kitchen") is None
            assert session.controllers.document_grant_for(offered_kitchen.leg_id) is None
            owner_key = f"browser|{call_id}"
            assert current.runtime.media.owners_for("audio")[owner_key] is caller_audio.owner
            assert caller_audio.owner.websocket is caller_audio.socket
            assert not current.runtime.media.owners_for("video")
            assert caller_audio.media.frame_audio is caller_port
            assert media.audio_leg is caller_port

            # A tap observes real native PCM without replacing the app's consumer.
            received = asyncio.Event()
            decoded = []
            formats = []

            def observed(pcm, format):
                if any(pcm):
                    decoded.append(pcm)
                    formats.append(format)
                    received.set()

            detach = media.observe_pcm(observed)
            try:
                capture = parse_audio_format_token(caller_audio.socket.contracts[0]["tx_format"])
                frame = struct.pack("<h", 1800) * (capture.nominal_frame_bytes // 2)
                caller_audio.socket.messages.put_nowait(SimpleNamespace(
                    type=WSMsgType.BINARY, data=audio_ws.encode_audio_frame(frame),
                ))
                await asyncio.wait_for(received.wait(), 2)
                fmt = application.invite.recv_format
                samples = round(fmt.sample_rate * fmt.frame_ms / 1000) * fmt.channels
                assert decoded == [struct.pack("<h", 1800) * samples]
                assert formats == [caller_port.input_format]
            finally:
                detach()

        assert find_document_participant(session, "browser") is caller_leg
        assert caller_leg.driver is caller_driver
        assert document_audio_port(caller_leg) is caller_port
        assert caller_port.document is caller_lease
        assert session.controllers.document_grant_for(caller_leg.leg_id) is caller_grant
        assert not caller_audio.socket.closed and not caller_audio.worker.done()
        assert not any(peer.invites for peer in current.phones)
        assert not current.runtime.endpoints.require("third").active_call_id
        record_property("winner", winner)
        record_property("same_call_id", call_id)
        await current.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-browser", "call_id": call_id,
        }, blocking=True, context=current.context)
        barrier = current.calls.request_termination(
            call_id, legacy_intent_from(TerminationIntent, "test_done")
        )
        if barrier is not None:
            await barrier
        for document in documents:
            await asyncio.wait_for(asyncio.shield(document.worker), 2)
            assert document.owner.released.is_set()
            assert document.media.frame_audio.closed
        assert caller_lease.released.is_set()
        resources = runtime_resource_snapshot(
            current.calls, detailed=True, rtp_port_pool=current.runtime.rtp_port_pool,
            browser_media=current.runtime.media,
        )
        assert resources["call_scoped_quiescent"], resources
        assert all(value == 0 for value in resources["resource_counts"].values()), resources
        assert not current.calls.sessions
        assert all(not endpoint.active_call_id for endpoint in current.runtime.endpoints.endpoints)
    finally:
        if call_id and current.calls.get_session(call_id) is not None:
            await current.hass.services.async_call("voip_stack", "hangup", {
                "device_id": "device-browser", "call_id": call_id,
            }, blocking=True, context=current.context)
            barrier = current.calls.request_termination(
                call_id, legacy_intent_from(TerminationIntent, "test_done")
            )
            if barrier is not None:
                await barrier
        unsubscribe()
        await drain_tasks(tasks)
        current.calls.clock = previous_clock
