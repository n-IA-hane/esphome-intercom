"""A participant keeps its HA user identity when its media transport changes."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import json
import struct
from types import SimpleNamespace

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized

from custom_components.voip_stack.authorization import (
    async_require_media_controller, media_controller_status,
)
from custom_components.voip_stack import local_softphone_runtime as local
from .test_local_source_runtime import local_source_lab as local_source_lab
from .test_automation_originate_ha import lab as lab


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("action", ["reconnect", "other_admin", "rebind"])
async def test_retained_browser_keeps_HA_user_after_leaving_local_bridge(local_source_lab, action):
    """The real local-source commit must not reset a surviving participant."""
    lab = local_source_lab
    caller = SimpleNamespace(id="caller-user", is_admin=False)
    other = SimpleNamespace(id="different-admin", is_admin=True)
    call = local.start_local_softphone_call(lab.hass, "caller", "callee",
        context=Context(user_id=caller.id), caller_owner_id="retained-document-id")
    session = lab.calls.get_session(call.call_id)
    assert await async_require_media_controller(lab.hass, lab.calls, call.call_id,
        caller, endpoint_id="caller") == caller.id

    source = local.PendingLocalSource(lab.hass, call, "127.0.0.1", 15060)
    source.commit()
    assert not session.metadata["local_bridge"]
    assert lab.bridge.get_call(call.call_id) is None
    assert session.endpoint_claims == {"caller": "source"}
    assert session.metadata["source_media_client_id"] == "retained-document-id"
    assert session.metadata["controller_user_ids"]["caller"] == caller.id

    if action == "reconnect":
        assert await async_require_media_controller(lab.hass, lab.calls, call.call_id,
            caller, endpoint_id="caller") == caller.id
        assert media_controller_status(lab.calls, call.call_id, "caller", caller.id) == "self"
    elif action == "other_admin":
        with pytest.raises(Unauthorized):
            await async_require_media_controller(lab.hass, lab.calls, call.call_id,
                other, endpoint_id="caller")
        assert media_controller_status(lab.calls, call.call_id, "caller", other.id) == "other"
    else:
        with pytest.raises(ValueError, match="already controlled"):
            lab.calls.bind_controller(call.call_id, user_id=other.id, endpoint_id="caller")

    assert session.metadata["controller_user_ids"] == {"caller": caller.id}
    assert not session.metadata.get("controller_user_id")


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("failure", ["commit", "absorption", "snapshot"])
async def test_answered_consultation_preserves_HA_user_on_browser_adoption(lab, monkeypatch, tmp_path, scoped, failure):
    """The native handoff moves an answered participant and its user together.

    The retained source has a real established UDP SIP dialog. The consultation
    here starts at an already-authorized answered browser descriptor; this case
    qualifies its user handoff, not a browser READY or REFER wire exchange.
    """
    from custom_components.voip_stack.browser_source_control import RetainedBrowserSource
    from custom_components.voip_stack.browser_transfer_handoff import adopt_consultation
    from custom_components.voip_stack.local_softphone_bridge import LocalMediaLease, _MediaLeaseState
    from .test_browser_retained_refer_ha import browser_call, wait_for
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio

    original = await browser_call(lab, monkeypatch)
    caller = SimpleNamespace(id="retained-caller-user", is_admin=False)
    recipient = SimpleNamespace(id="answered-consultation-user", is_admin=False)
    stranger = SimpleNamespace(id="unrelated-administrator", is_admin=True)
    lab.calls.bind_controller(original.call_id, user_id=caller.id, endpoint_id="retained")
    consultation = lab.calls.upsert("answered-consultation", owner="ha_softphone", state="in_call",
        caller="Operator", callee="Destination", endpoint_id="destination")
    lab.calls.claim_endpoint(consultation.call_id, "destination", role="destination")
    lab.calls.observe_leg(consultation.call_id, "browser:destination", role="ha_softphone",
        endpoint_id="destination", state="in_call")
    recipient_leg = consultation.legs["browser:destination"]
    recipient_leg.media_client_id = "answered-consultation-document"
    frames = recipient_leg.frame_transport = lab.runtime.local_bridge._new_endpoint_media("destination")
    frames.lease = _MediaLeaseState(LocalMediaLease(consultation.call_id, "destination",
        recipient_leg.media_client_id, "preexisting-destination-lease"))
    destination_lease = frames.lease
    frames.audio.put_nowait(b"queued-consultation-audio")
    frames.video.put_nowait(b"queued-consultation-video")
    old_consumer = frames.prepare_consumer(consultation, lambda _payload, _kind: None).commit()
    lab.calls.attach_media(consultation.call_id, {
        "endpoint_id": "destination", "media_client_id": "answered-consultation-document",
    })
    lab.calls.bind_controller(consultation.call_id, user_id=recipient.id, endpoint_id="destination")
    if scoped:
        lab.calls.scope_controllers_by_endpoint(consultation.call_id, "destination")
        lab.calls.scope_controllers_by_endpoint(original.call_id, "retained")
        original.update_metadata(local_bridge=False)
    assert await async_require_media_controller(lab.hass, lab.calls, consultation.call_id,
        recipient, endpoint_id="destination") == recipient.id
    state = SimpleNamespace(lab=lab, call_id=original.call_id, tasks=[])
    active, boundary = await attach_recipient_audio(state,
        lab.runtime.endpoints.require("retained"), client_id="retained-owner")
    audio = active.audio_leg
    source_stream_identity = (audio, audio.sender, audio.encoder, audio.receiver,
        audio.stream, audio.stream.rtp_socket, audio.stream.rtcp_socket, audio.stream.lease,
        audio.attachment)
    owner_key = f"retained|{original.call_id}"
    source_ws_owner = lab.runtime.media.owners_for("audio")[owner_key]

    client = lab.calls.sip_client_for(original.call_id)
    completed = asyncio.Event()
    transaction = asyncio.create_task(completed.wait())
    client._incoming_refer_task = transaction
    committed = False
    try:
        source = RetainedBrowserSource(lab.hass, original, client, "127.0.0.1",
            lab.runtime.transport_config["sip_port"])
        # The direct browser connection borrows the outgoing SIP participant's
        # RTP owner. That participant must survive rollback, and must close on
        # a successful transfer after the REFER transaction has finished.
        referring_leg = source.retirement.control.leg
        assert referring_leg.dialog is client and referring_leg.media.audio is audio
        ownership = {"borrowed_audio_id": id(audio), "referring_leg_id": referring_leg.leg_id,
            "referring_leg_audio_id": id(referring_leg.media.audio),
            "audio_belongs_to_referring_SIP_leg": referring_leg.media.audio is audio}
        (tmp_path / "BROWSER_HANDOFF_OWNER_IDENTITY.json").write_text(json.dumps(ownership, indent=2))
        grant = SimpleNamespace(consultation=consultation, endpoint_id="retained", current=lambda: True)
        if failure != "commit":
            previous = {"controller_user_id": original.metadata.get("controller_user_id"),
                "controller_user_ids": dict(original.metadata.get("controller_user_ids") or {})}
            previous_graph = {session.call_id: (
                {key: id(leg) for key, leg in session.legs.items()},
                {resource.name: id(resource.value) for resource in session.resources},
                dict(session.endpoint_claims),
            ) for session in (original, consultation)}
            previous_flags = (source.committed, source.retired, source.retirement.committed,
                source.retirement._scheduled)
            descriptors = {session.call_id: lab.calls.resource_for(session.call_id, "softphone_media")
                for session in (original, consultation)}
            native_snapshot = lab.calls._state_snapshot
            def refuse_absorption(_consultation):
                # Inject after both users have been published within the same
                # transaction, so shallow metadata aliasing cannot hide here.
                assert original.metadata["controller_user_ids"] == {
                    "retained": caller.id, "destination": recipient.id,
                }
                raise RuntimeError("injected adoption publication failure")
            def refuse_snapshot(session):
                if session is original and consultation.absorbed_into_call_id == original.call_id:
                    raise RuntimeError("injected adoption publication failure")
                return native_snapshot(session)
            with monkeypatch.context() as fault:
                if failure == "absorption":
                    fault.setattr(original, "absorb_consultation", refuse_absorption)
                else:
                    fault.setattr(lab.calls, "_state_snapshot", refuse_snapshot)
                with pytest.raises(RuntimeError, match="injected adoption"):
                    await adopt_consultation(lab.hass, lab.runtime, source, grant)
            assert original.metadata.get("controller_user_id") == previous["controller_user_id"]
            assert (original.metadata.get("controller_user_ids") or {}) == previous["controller_user_ids"]
            assert not consultation.absorbed_into_call_id
            assert (source.committed, source.retired, source.retirement.committed,
                source.retirement._scheduled) == previous_flags
            for session in (original, consultation):
                assert ({key: id(leg) for key, leg in session.legs.items()},
                    {resource.name: id(resource.value) for resource in session.resources},
                    dict(session.endpoint_claims)) == previous_graph[session.call_id]
                assert lab.calls.resource_for(session.call_id, "softphone_media") is descriptors[session.call_id]
            assert (audio, audio.sender, audio.encoder, audio.receiver,
                audio.stream, audio.stream.rtp_socket, audio.stream.rtcp_socket, audio.stream.lease,
                audio.attachment) == source_stream_identity
            assert not audio.closed and not audio.stream.lease.released and audio.attachment.current
            assert not source_ws_owner.handoff_requested.is_set() and not boundary.closed
            assert recipient_leg.frame_transport is frames
            assert not frames.closed and not frames.quiesced and frames.attachment is old_consumer
            assert old_consumer.current and frames.lease is destination_lease
            assert not destination_lease.released.is_set()
            assert frames.audio.get_nowait() == b"queued-consultation-audio"
            assert frames.video.get_nowait() == b"queued-consultation-video"
            assert lab.runtime.endpoints.require("destination").active_call_id == consultation.call_id
            assert await async_require_media_controller(lab.hass, lab.calls, consultation.call_id,
                recipient, endpoint_id="destination") == recipient.id
            assert await async_require_media_controller(lab.hass, lab.calls, original.call_id,
                caller, endpoint_id="retained") == caller.id
            return
        result = await adopt_consultation(lab.hass, lab.runtime, source, grant)
        committed = result.accepted
        assert result.accepted and result.retained_call
        bridge = lab.runtime.local_bridge
        connection = bridge.connection_for(original.call_id)
        retained_browser_leg = connection.caller_leg
        retained_frames = retained_browser_leg.frame_transport
        assert retained_browser_leg is not referring_leg
        assert retained_browser_leg.endpoint_id == "retained"
        assert retained_browser_leg.media_client_id == "retained-owner"
        assert lab.calls.get_session(original.call_id) is original
        assert consultation.absorbed_into_call_id == original.call_id
        assert original.legs[recipient_leg.leg_id] is recipient_leg
        assert recipient_leg.frame_transport is frames and not frames.closed
        assert recipient_leg.media_client_id == "answered-consultation-document"
        assert lab.runtime.endpoints.require("destination").active_call_id == original.call_id
        assert await async_require_media_controller(lab.hass, lab.calls, original.call_id,
            recipient, endpoint_id="destination") == recipient.id
        assert await async_require_media_controller(lab.hass, lab.calls, original.call_id,
            caller, endpoint_id="retained") == caller.id
        with pytest.raises(Unauthorized):
            await async_require_media_controller(lab.hass, lab.calls, original.call_id,
                stranger, endpoint_id="destination")
        assert original.metadata["controller_user_ids"] == {
            "retained": caller.id, "destination": recipient.id,
        }
        completed.set()
        await transaction
        await wait_for(lambda: not lab.calls.get_session(consultation.call_id))
        # A predecessor's deferred closer is part of the transfer contract.
        # Check again after it has really retired, before ending the live call.
        assert original.live and original.legs[recipient_leg.leg_id] is recipient_leg
        assert recipient_leg.frame_transport is frames and not frames.closed and not frames.quiesced
        assert original.legs[retained_browser_leg.leg_id] is retained_browser_leg
        assert retained_browser_leg.frame_transport is retained_frames
        assert not retained_frames.closed and not retained_frames.quiesced
        assert referring_leg.closed and audio.closed and audio.stream.lease.released
        assert source_stream_identity[5].fileno() == source_stream_identity[6].fileno() == -1
        # Verify the actual surviving browser frame route after both deferred
        # retirements, rather than preserving the obsolete SIP transport.
        caller_lease = bridge.acquire_media(original.call_id, "retained", "retained-owner")
        callee_lease = bridge.acquire_media(original.call_id, "destination", "answered-consultation-document")
        caller_pcm = struct.pack("<320h", *(1200 if index % 8 < 4 else -1200 for index in range(320)))
        callee_pcm = struct.pack("<320h", *(900 if index % 6 < 3 else -900 for index in range(320)))
        bridge.send_audio(original.call_id, "retained", caller_lease.token, caller_pcm)
        assert bridge.receive_audio_nowait(original.call_id, "destination", callee_lease.token) == caller_pcm
        bridge.send_audio(original.call_id, "destination", callee_lease.token, callee_pcm)
        assert bridge.receive_audio_nowait(original.call_id, "retained", caller_lease.token) == callee_pcm
        ownership.update(retained_browser_leg_id=retained_browser_leg.leg_id,
            retained_browser_frame_id=id(retained_frames), destination_frame_id=id(frames),
            referring_SIP_audio_closed=audio.closed, surviving_browser_PCM_bidirectional=True)
        (tmp_path / "BROWSER_HANDOFF_OWNER_IDENTITY.json").write_text(json.dumps(ownership, indent=2))
    finally:
        completed.set()
        await transaction
        if committed:
            await wait_for(lambda: not lab.calls.get_session(consultation.call_id))
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        for task in state.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*state.tasks, return_exceptions=True)


async def test_failed_group_pickup_releases_only_attempt_user_for_another_user_retry(lab, monkeypatch):
    """A refused selection must not pin the idle pickup account to that user."""
    from homeassistant.core import ServiceCall
    from homeassistant.exceptions import ServiceValidationError
    from pytest_homeassistant.common import MockUser
    from custom_components.voip_stack import softphone_answer
    from custom_components.voip_stack.call_pickup import _pickup_group_phone
    from .test_group_pickup_regressions_ha import prepare_browser_group

    session, route, _gate, (_, other_endpoint, picker) = prepare_browser_group(lab)
    lab.runtime.endpoints.update(picker.endpoint_id, entity_ids={"event.pickup_access"})
    picker = lab.runtime.endpoints.require(picker.endpoint_id)
    lab.calls.bind_controller(session.call_id, user_id="retained-source-user")
    lab.calls.scope_controllers_by_endpoint(session.call_id, "retained-source")
    first = MockUser(name="First pickup operator").add_to_hass(lab.hass)
    retry = MockUser(name="Second pickup operator").add_to_hass(lab.hass)
    for user in (first, retry):
        user.mock_policy({"entities": True})
    reached = []

    def refuse_selection(_hass, decision):
        assert decision["endpoint_id"] == picker.endpoint_id
        reached.append(session.metadata["controller_user_ids"][picker.endpoint_id])
        # A concurrent independent participation must survive this attempt's
        # rollback; restoring the whole old map would silently erase it.
        lab.calls.bind_controller(session.call_id, user_id="another-participant",
            endpoint_id=other_endpoint.endpoint_id)
        raise ServiceValidationError("injected group selection failure")

    monkeypatch.setattr(softphone_answer, "set_pending_route_decision", refuse_selection)
    for user in (first, retry):
        call = ServiceCall(lab.hass, "voip_stack", "pickup", {
            "device_id": picker.device_id, "media_client_id": "pickup-document",
            "answer_timeout": .5,
        }, context=Context(user_id=user.id))
        with pytest.raises(ServiceValidationError, match="injected group selection failure"):
            await _pickup_group_phone(call, picker, session)
        assert session.metadata["controller_user_ids"] == {
            "retained-source": "retained-source-user",
            other_endpoint.endpoint_id: "another-participant",
        }
        assert not lab.runtime.endpoints.require(picker.endpoint_id).active_call_id
        assert not route["future"].done() and session.state == "ringing"
    assert reached == [first.id, retry.id]
