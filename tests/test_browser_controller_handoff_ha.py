"""Document users survive native connection changes and failed adoption.

The retained leg and consultation use real HA admission, READY and UDP SIP.
Only the accepted transfer authorization and fault points are controlled here.
"""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from pytest_homeassistant.common import MockUser

from custom_components.voip_stack.ha.web.authorization import async_require_media_controller, media_controller_status
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.transfer import PreparedTransferConnection
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from .native_document_test_inputs import (
    DocumentBoundary, begin_call, drain_tasks, exchange_pcm, exchange_sip_pcm, ready_audio,
    register_documents, until,
)
from .test_local_source_runtime import local_source_lab as local_source_lab, document_call
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


async def authorized(lab, session, leg, user):
    return await async_require_media_controller(lab.hass, lab.calls, session.call_id, user,
        endpoint_id=leg.endpoint_id, media_client_id=leg.media_client_id, leg_id=leg.leg_id,
        document_scoped=True)


async def close_calls(lab, tasks=()):
    for session in tuple(lab.calls.sessions.values()):
        await lab.calls.terminate_call_wait(session.call_id,
            intent=TerminationIntent(TerminalReason.LOCAL_HANGUP, detail="test_cleanup"))
    await drain_tasks(tasks)


@pytest.mark.parametrize("action", ["reconnect", "other_admin", "rebind"])
async def test_retained_browser_keeps_HA_user_after_leaving_document_connection(local_source_lab, action):
    lab = local_source_lab
    session, _source, caller_audio, _callee_audio = await document_call(
        lab, answered=True, caller_boundary=DocumentBoundary())
    caller = SimpleNamespace(id=lab.context.user_id, is_admin=True)
    stranger = SimpleNamespace(id="different-admin", is_admin=True)
    leg = find_document_participant(session, "browser")
    before = leg, leg.driver, leg.media, document_audio_port(leg), document_audio_port(leg).document
    grant = session.controllers.document_grant_for(leg.leg_id)
    assert await authorized(lab, session, leg, caller) == caller.id
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="bedroom0",
        control_endpoint_id="kitchen", on_failure="resume")
    result = await task
    assert result.committed_for(session)
    assert (leg, leg.driver, leg.media, document_audio_port(leg), document_audio_port(leg).document) == before
    assert session.controllers.document_grant_for(leg.leg_id) is grant
    assert session.endpoint_claims == {"browser": "source", "bedroom0": "destination"}
    if action == "reconnect":
        assert await authorized(lab, session, leg, caller) == caller.id
        assert media_controller_status(lab.calls, session.call_id, "browser", caller.id,
            leg_id=leg.leg_id) == "self"
    elif action == "other_admin":
        with pytest.raises(Unauthorized):
            await authorized(lab, session, leg, stranger)
        assert media_controller_status(lab.calls, session.call_id, "browser", stranger.id,
            leg_id=leg.leg_id) == "other"
    else:
        with pytest.raises(ValueError, match="already controlled"):
            lab.calls.bind_controller(session.call_id, user_id=stranger.id, endpoint_id="browser")
    assert grant.user_id == caller.id and grant.leg is leg and grant.document_id == leg.media_client_id
    client = next(item.driver.client for item in session.legs.values()
        if item.endpoint_id == "bedroom0")
    assert client is not None
    await exchange_sip_pcm(lab, caller_audio.socket, client, lab.phones[0])


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("failure", ["commit", "absorption", "snapshot"])
async def test_answered_consultation_preserves_HA_user_on_browser_adoption(
    lab, monkeypatch, hass_admin_user, scoped, failure,
):
    caller = hass_admin_user
    recipient = MockUser(name="Consultation user").add_to_hass(lab.hass)
    recipient.mock_policy({"entities": True})
    stranger = SimpleNamespace(id="unrelated-administrator", is_admin=True)
    phones = tuple(PhoneEndpoint(name, name, kind=EndpointKind.BROWSER,
        device_id="device-" + name, availability="available", capabilities=frozenset({"audio"}))
        for name in ("retained", "destination"))
    caller_context = await register_documents(lab, (phones[0],), caller, ("retained-document-id",))
    recipient_context = await register_documents(lab, (phones[1],), recipient, ("consultation-document-id",))
    tasks, prepared = [], None
    transaction_done = asyncio.Event()
    transaction = asyncio.create_task(transaction_done.wait())
    try:
        original, source_audio, first_command = await begin_call(lab, phones[0], "bedroom0",
            "retained-document-id", caller_context, tasks, receive_video=False)
        await first_command
        await until(lambda: original.state == "in_call")
        consultation, target_audio, second_command = await begin_call(lab, phones[1], "bedroom1",
            "consultation-document-id", recipient_context, tasks, receive_video=False)
        await second_command
        await until(lambda: consultation.state == "in_call")
        source, destination = find_document_participant(original, "retained"), find_document_participant(consultation, "destination")
        if scoped:
            lab.calls.scope_controllers_by_endpoint(original.call_id, "retained")
            lab.calls.scope_controllers_by_endpoint(consultation.call_id, "destination")
        assert await authorized(lab, original, source, caller) == caller.id
        assert await authorized(lab, consultation, destination, recipient) == recipient.id
        old_relays = tuple(lab.calls.resource_for(call.call_id, "relay") for call in (original, consultation))
        old_ports = tuple((leg, leg.driver, leg.media, document_audio_port(leg), document_audio_port(leg).document)
            for leg in (source, destination))
        old_streams = tuple(relay.right_media for relay in old_relays)
        source_sockets = tuple((stream.stream.rtp_socket, stream.stream.rtcp_socket) for stream in old_streams)
        old_owner = source_audio.owner
        captured = tuple((call, dict(call.legs), dict(call.endpoint_claims), call.controllers,
            call.control, call.call_activities, call.event_context.sequence) for call in (original, consultation))
        descriptors = tuple(browser_media_descriptor(lab.calls, call.call_id, leg.endpoint_id,
            document_id=leg.media_client_id) for call, leg in ((original, source), (consultation, destination)))
        prepared = PreparedTransferConnection(original, source.driver, destination.driver,
            transaction=transaction, authorize=lambda: True)
        await prepared.prepare()
        previous_grant = consultation.controllers.document_grant_for(destination.leg_id)
        if failure != "commit":
            capture_snapshot = lab.calls._state_snapshot
            def fail_absorption(_consultation):
                assert original.controllers.document_grant_for(destination.leg_id) is previous_grant
                raise RuntimeError("injected adoption publication failure")
            def fail_snapshot(call):
                if call is original and consultation.absorbed_into_call_id == original.call_id:
                    raise RuntimeError("injected adoption publication failure")
                return capture_snapshot(call)
            # Both buffers are populated immediately before the synchronous
            # publication: rollback must not drain their exact current leases.
            markers = ((old_ports[0][4], b"queued-source-audio"),
                       (old_ports[1][4], b"queued-consultation-audio"))
            for lease, pcm in markers:
                while not lease.frames.empty():
                    lease.frames.get_nowait()
                lease.frames.put_nowait((lease.port.attachment, pcm))
            with monkeypatch.context() as fault:
                if failure == "absorption":
                    fault.setattr(original, "absorb_consultation", fail_absorption)
                else:
                    fault.setattr(lab.calls, "_state_snapshot", fail_snapshot)
                with pytest.raises(RuntimeError, match="injected adoption"):
                    prepared.commit()
            for lease, pcm in markers:
                assert lease.frames.get_nowait() == (lease.port.attachment, pcm)
            assert not prepared.prepared.committed and not consultation.absorbed_into_call_id
            for call, legs, claims, controllers, control, activities, sequence in captured:
                assert call.legs == legs and call.endpoint_claims == claims
                assert call.controllers is controllers and call.control is control
                assert call.call_activities == activities and call.event_context.sequence == sequence
            for leg, driver, media, frames, lease in old_ports:
                assert (leg.driver, leg.media, document_audio_port(leg), frames.document) == (driver, media, frames, lease)
                assert not frames.closed and lease.current and not lease.released.is_set()
                assert frames.attachment.current
            assert tuple(browser_media_descriptor(lab.calls, call.call_id, leg.endpoint_id,
                document_id=leg.media_client_id) for call, leg in ((original, source), (consultation, destination))) == descriptors
            assert lab.calls.resource_for(original.call_id, "document_handoff:destination") is None
            assert not source_audio.socket.closed and not target_audio.socket.closed
            assert not old_owner.handoff_requested.is_set()
            assert all(not stream.closed and not stream.stream.lease.released for stream in old_streams)
            await prepared.rollback()
            assert await authorized(lab, original, source, caller) == caller.id
            assert await authorized(lab, consultation, destination, recipient) == recipient.id
            client = next(item.driver.client for item in original.legs.values()
                if item.endpoint_id == "bedroom0")
            assert client is not None
            await exchange_sip_pcm(lab, source_audio.socket, client, lab.phones[0])
            return
        receipt = prepared.commit()
        assert receipt.current and original.legs[destination.leg_id] is destination
        from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
        assert _ha_softphone_state(lab.hass, "destination")["media_handoff"] == {
            "previous_call_id": consultation.call_id, "endpoint_id": "destination"}
        handoff = lab.calls.resource_for(original.call_id, "document_handoff:destination")
        assert handoff.current_for(original) and not handoff.current_for(consultation)
        assert original.controllers.document_grant_for(destination.leg_id) is previous_grant
        assert await authorized(lab, original, destination, recipient) == recipient.id
        assert await authorized(lab, original, source, caller) == caller.id
        with pytest.raises(Unauthorized):
            await authorized(lab, original, destination, stranger)
        with pytest.raises(Unauthorized):
            await authorized(lab, consultation, destination, recipient)
        outcome = await prepared.complete()
        assert outcome.accepted and outcome.receipt.current
        transaction_done.set()
        await transaction
        await until(lambda: lab.calls.get_session(consultation.call_id) is None)
        assert original.live and lab.calls.get_session(original.call_id) is original
        assert original.legs[source.leg_id] is source and original.legs[destination.leg_id] is destination
        assert source.driver is old_ports[0][1] and destination.driver is old_ports[1][1]
        assert document_audio_port(source) is old_ports[0][3] and document_audio_port(destination) is old_ports[1][3]
        assert all(stream.closed and stream.stream.lease.released for stream in old_streams)
        assert all(rtp.fileno() == rtcp.fileno() == -1 for rtp, rtcp in source_sockets)
        assert document_audio_port(source).document is old_ports[0][4] and old_ports[0][4].current
        assert old_ports[1][4].released.is_set()
        renewed_target = await ready_audio(lab, "destination", "consultation-document-id", tasks,
            call_id=original.call_id)
        await exchange_pcm(source_audio.socket, renewed_target.socket, 1200)
        await exchange_pcm(renewed_target.socket, source_audio.socket, 900)
        assert outcome.receipt.current and not document_audio_port(source).closed and not document_audio_port(destination).closed
    finally:
        transaction_done.set()
        await transaction
        if prepared is not None:
            await prepared.rollback()
        await close_calls(lab, tasks)


async def test_failed_group_pickup_releases_only_attempt_user_for_another_user_retry(
    lab, monkeypatch, hass_admin_user,
):
    from custom_components.voip_stack.ha.media import pickup_offers
    from custom_components.voip_stack.ha.services.pickup import pickup_phone
    from custom_components.voip_stack.pbx.dial.dial_fork import LegCloseMode
    from .browser_document_test_inputs import connect_browser

    phones = tuple(PhoneEndpoint(name, name, kind=EndpointKind.BROWSER,
        device_id="device-" + name, availability="available", capabilities=frozenset({"audio"}))
        for name in ("source", "callee", "picker"))
    context = await register_documents(lab, phones, hass_admin_user,
        ("source-document", "callee-document", "unused-picker-document"))
    users = [MockUser(name=name).add_to_hass(lab.hass) for name in ("First", "Retry")]
    for index, user in enumerate(users):
        user.mock_policy({"entities": True})
        connect_browser(lab.runtime, "picker", document_id=f"pickup-document-{index}", user_id=user.id)
    tasks, reached = [], []
    native_prepare = pickup_offers.prepare_browser_pickup_offer
    try:
        session, _audio, command = await begin_call(lab, phones[0], "callee",
            "source-document", context, tasks, receive_video=False)
        await until(lambda: lab.runtime.softphones.get("callee", {}).get("state") == "ringing", command=command)
        await command
        lab.calls.scope_controllers_by_endpoint(session.call_id, "source")
        entered, release = asyncio.Event(), asyncio.Event()
        async def refuse_selection(operation, **adapter):
            offer = await native_prepare(operation, **adapter)
            candidate = offer.candidate
            reached.append(session.controllers.endpoint_user_ids["picker"])
            entered.set()
            await release.wait()
            await candidate.close(LegCloseMode.CLOSE)
            raise ServiceValidationError("injected pickup preparation failure")
        monkeypatch.setattr(pickup_offers, "prepare_browser_pickup_offer", refuse_selection)
        for index, user in enumerate(users):
            entered.clear()
            release.clear()
            call = ServiceCall(lab.hass, "voip_stack", "pickup", {
                "device_id": phones[2].device_id, "media_client_id": f"pickup-document-{index}",
                "answer_timeout": .5}, context=Context(user_id=user.id))
            task = asyncio.create_task(pickup_phone(call, phones[2], session))
            tasks.append(task)
            await until(entered.is_set, command=task)
            # This runs outside the pending picker's mutation context, so its
            # independently acquired controller must survive failed cleanup.
            lab.calls.bind_controller(session.call_id, user_id="independent-participant", endpoint_id="callee")
            release.set()
            with pytest.raises(ServiceValidationError, match="injected pickup"):
                await task
            assert session.controllers.endpoint_user_ids == {
                "source": hass_admin_user.id, "callee": "independent-participant"}
            assert not lab.runtime.endpoints.require("picker").active_call_id
            assert session.artifacts.dial_attempt.accepting and not session.answer_committed
        assert reached == [user.id for user in users]
    finally:
        await close_calls(lab, tasks)
