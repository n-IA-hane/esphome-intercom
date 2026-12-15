"""Phone callbacks retain their first real SIP leg before admitting a destination."""

import asyncio
from contextlib import closing

import pytest
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.runtime.entry import integration_services

from .test_automation_originate_ha import (
    Phone,
    register_shared_phone,
    assert_call_resources_released,
    lab as lab,
)
from .test_trunk_calls_ha import trunks as trunks


pytestmark = pytest.mark.ha


async def _until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0)


async def _start(lab, *, destination="bedroom1", **extra):
    source = lab.runtime.endpoints.require("bedroom0")
    return await lab.hass.services.async_call(
        "voip_stack", "call", {
            "device_id": source.account_device_id or source.device_id,
            "destination": destination, "send_video": False,
            "receive_video": False, **extra,
        }, blocking=True, return_response=True, context=Context(),
    )


async def _hangup(lab, session, **extra):
    source = lab.runtime.endpoints.require("bedroom0")
    await lab.hass.services.async_call(
        "voip_stack", "hangup", {
            "device_id": source.account_device_id or source.device_id,
            "call_id": session.call_id, "expected_generation": session.generation,
            **extra,
        }, blocking=True, context=Context(),
    )


async def _replace_contact_user(lab, user, *, peer_index=0, keep_original=False):
    """Use authenticated REGISTERs to replace the Contact, keeping its AOR."""
    peer = lab.phones[peer_index]
    if not keep_original:
        await register_shared_phone(lab, 0, peer=peer, network=True, expires=0)
    if user is not None:
        await register_shared_phone(lab, 0, peer=peer, network=True, contact_user=user)
    registrar = integration_services(lab.hass).get("registrar")
    contacts = registrar.registered_contacts("bedroom0")
    if user is None:
        assert contacts == ()
        return
    assert len(contacts) == (2 if keep_original else 1)
    assert any(sip.parse_sip_uri(contact.contact_uri).user == user for contact in contacts)


@pytest.mark.parametrize("contact_user", ["bedroom0", "opaque-device-contact"])
@pytest.mark.parametrize("linked_hardware", [False, True])
async def test_callback_answers_a_before_b_and_keeps_the_exact_original_leg(lab, contact_user, linked_hardware):
    if linked_hardware:
        from .test_managed_account_received_ha import attach_hardware
        attach_hardware(lab, "bedroom0")
    if contact_user != "bedroom0":
        await _replace_contact_user(lab, contact_user)
    caller, target = lab.phones
    caller.auto_answer = target.auto_answer = False
    result = await _start(lab)
    assert result["success"] is True and result["call"]["state"] == "calling"
    session = lab.calls.get_session(result["call"]["call_id"])
    await asyncio.wait_for(caller.invited.wait(), 2)
    first = caller.invites[0]
    assert sip.parse_sip_uri(first.uri).user == contact_user
    assert first.header("Answer-Mode") == "Auto"
    assert "answer-after=0" in first.header("Call-Info")
    assert "alert-autoanswer" in first.header("Alert-Info")
    assert target.invites == []
    first_leg = session.legs[first.header("Call-ID")]
    source_driver = first_leg.driver
    reservation = next(resource.value for resource in session.resources
                       if resource.name == f"callback_ports:{first_leg.leg_id}")
    assert not reservation.released
    original = {key: session.metadata[key] for key in ("caller_number", "called_number", "called_number_raw")}
    caller.answer()
    await asyncio.wait_for(target.invited.wait(), 2)
    assert not target.invites[0].header("Answer-Mode")
    assert session.legs[first_leg.leg_id] is first_leg
    assert first_leg.driver is source_driver
    assert not session.answer_committed
    assert source_driver.media_source().invite.routing_caller == "bedroom0"
    assert sip.parse_sip_uri(target.invites[0].header("From")).user == "bedroom0"
    assert {key: session.metadata[key] for key in original} == original
    assert original == {"caller_number": "bedroom0", "called_number": "bedroom1", "called_number_raw": "bedroom1"}
    assert len(caller.invites) == 1 and not reservation.released
    target.answer()
    await _until(lambda: session.answer_committed)
    await _hangup(lab, session)
    await asyncio.wait_for(asyncio.gather(caller.bye.wait(), target.bye.wait()), 2)
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert reservation.released
    assert_call_resources_released(lab)


async def test_callback_does_not_replace_a_missing_registration_with_a_cached_uri(lab):
    await _replace_contact_user(lab, None)
    with pytest.raises(ServiceValidationError):
        await _start(lab)
    assert not any(phone.invites for phone in lab.phones)
    assert_call_resources_released(lab)


async def test_callback_rejects_a_case_insensitive_self_destination_before_call_creation(lab):
    with pytest.raises(ServiceValidationError, match="cannot call itself"):
        await _start(lab, destination="BEDROOM0")
    assert not any(phone.invites for phone in lab.phones)
    assert_call_resources_released(lab)


async def test_callback_retains_the_original_account_external_call_restriction(trunks):
    from custom_components.voip_stack.pbx.call.causes import TerminalReason

    lab = trunks
    home_provider, work_provider = lab.phones
    # The trunk fixture uses both original peer sockets as service providers.
    # Register the local caller on a separate socket from either upstream.
    await register_shared_phone(lab, 0, network=True, expires=0)
    transport, caller = await lab.hass.loop.create_datagram_endpoint(
        lambda: Phone(home_provider.rtp_socket), local_addr=("127.0.0.2", 0)
    )
    with closing(transport):
        await register_shared_phone(lab, 0, peer=caller, network=True)
        caller.auto_answer = False
        endpoint = lab.runtime.endpoints.require("bedroom0")
        await lab.hass.services.async_call("voip_stack", "set_external_call_access", {
            "device_id": endpoint.account_device_id or endpoint.device_id, "allowed": False,
        }, blocking=True, context=Context())
        result = await _start(lab, destination="External", trunk_id="work")
        session = lab.calls.get_session(result["call"]["call_id"])
        await asyncio.wait_for(caller.invited.wait(), 2)
        assert not home_provider.invites and not work_provider.invites
        caller.answer()
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert session.termination_intent.reason is TerminalReason.FORBIDDEN
        assert not home_provider.invites and not work_provider.invites
        assert len(caller.invites) == 1
        assert len([request for request in caller.requests if request.method == "BYE"]) == 1
        assert session.metadata["caller_number"] == "bedroom0"
        assert session.metadata["called_number_raw"] == "External"
        assert_call_resources_released(lab)


async def test_callback_fork_retires_the_losing_contact_before_starting_b(lab):
    await _replace_contact_user(lab, "second-contact", peer_index=1, keep_original=True)
    caller, target = lab.phones
    caller.auto_answer = target.auto_answer = False
    result = await _start(lab)
    session = lab.calls.get_session(result["call"]["call_id"])
    await asyncio.wait_for(asyncio.gather(caller.invited.wait(), target.invited.wait()), 2)
    winner_wire_id = caller.last_request.header("Call-ID")
    losing_wire_id = target.last_request.header("Call-ID")
    assert winner_wire_id != losing_wire_id
    losing_reservation = next(resource.value for resource in session.resources
                              if resource.name == f"callback_ports:{losing_wire_id}")
    winner = session.legs[winner_wire_id]
    caller.answer()
    await _until(lambda: len(target.invites) == 2)
    assert losing_reservation.released
    assert losing_wire_id not in session.legs
    assert session.legs[winner_wire_id] is winner
    cancelled = [request for request in target.requests if request.method == "CANCEL"]
    assert len(cancelled) == 1 and cancelled[0].header("Call-ID") == losing_wire_id
    assert "200" in cancelled[0].header("Reason")
    assert target.last_request.header("Call-ID") not in {winner_wire_id, losing_wire_id}
    target.answer()
    await _until(lambda: session.answer_committed)
    await _hangup(lab, session)
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("status", [486, 503, 603])
async def test_rejected_callback_never_starts_the_destination(lab, status):
    caller, target = lab.phones
    caller.auto_answer = False
    result = await _start(lab)
    session = lab.calls.get_session(result["call"]["call_id"])
    await asyncio.wait_for(caller.invited.wait(), 2)
    first = caller.last_request
    caller.final_status = status
    caller.answer()
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert not target.invites
    assert len(caller.invites) == 1
    assert not [request for request in caller.requests if request.method == "BYE"]
    acknowledgments = [request for request in caller.requests if request.method == "ACK"]
    assert len(acknowledgments) == 1
    assert acknowledgments[0].header("Call-ID") == first.header("Call-ID")
    assert sip.parse_cseq(acknowledgments[0].header("CSeq")).number == sip.parse_cseq(first.header("CSeq")).number
    assert_call_resources_released(lab)


async def test_invalid_sdp_answer_on_a_never_starts_b_and_releases_the_reservation(lab):
    caller, target = lab.phones
    caller.auto_answer = False
    result = await _start(lab)
    session = lab.calls.get_session(result["call"]["call_id"])
    await asyncio.wait_for(caller.invited.wait(), 2)
    first = caller.last_request
    caller.respond(first, caller.remote, 200, b"v=0\r\ns=missing-media\r\n")
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert not target.invites and len(caller.invites) == 1
    acknowledgments = [request for request in caller.requests if request.method == "ACK"]
    assert len(acknowledgments) == 1
    assert acknowledgments[0].header("Call-ID") == first.header("Call-ID")
    assert_call_resources_released(lab)


@pytest.mark.parametrize("late_answer", [False, True])
async def test_hangup_cancels_only_the_captured_callback_and_drains_a_late_answer(lab, late_answer):
    caller, target = lab.phones
    caller.auto_answer = False
    caller.answer_on_cancel = late_answer
    result = await _start(lab)
    session = lab.calls.get_session(result["call"]["call_id"])
    await asyncio.wait_for(caller.invited.wait(), 2)
    first = caller.last_request
    with pytest.raises(ServiceValidationError):
        await _hangup(lab, session, expected_generation=session.generation + 1)
    assert not [request for request in caller.requests if request.method == "CANCEL"]
    await _hangup(lab, session)
    await asyncio.wait_for(session.terminated.wait(), 2)
    cancels = [request for request in caller.requests if request.method == "CANCEL"]
    assert len(cancels) == 1
    assert cancels[0].header("Call-ID") == first.header("Call-ID")
    assert sip.parse_cseq(cancels[0].header("CSeq")).number == sip.parse_cseq(first.header("CSeq")).number
    assert bool([request for request in caller.requests if request.method == "BYE"]) is late_answer
    assert not target.invites and len(caller.invites) == 1
    assert_call_resources_released(lab)


@pytest.mark.parametrize("destination_answered", [False, True])
async def test_remote_bye_on_a_closes_the_same_b_attempt_without_a_second_callback(lab, destination_answered):
    caller, target = lab.phones
    caller.auto_answer = target.auto_answer = False
    result = await _start(lab)
    session = lab.calls.get_session(result["call"]["call_id"])
    await asyncio.wait_for(caller.invited.wait(), 2)
    source_wire_id = caller.last_request.header("Call-ID")
    source_leg = session.legs[source_wire_id]
    caller.answer()
    await asyncio.wait_for(target.invited.wait(), 2)
    destination_wire_id = target.last_request.header("Call-ID")
    if destination_answered:
        target.answer()
        await _until(lambda: session.answer_committed)
    assert session.legs[source_wire_id] is source_leg
    caller.remote_hangup()
    await asyncio.wait_for(session.terminated.wait(), 2)
    method = "BYE" if destination_answered else "CANCEL"
    retired = [request for request in target.requests if request.method == method]
    assert len(retired) == 1 and retired[0].header("Call-ID") == destination_wire_id
    assert not [request for request in caller.requests if request.method == "BYE"]
    assert len(caller.invites) == len(target.invites) == 1
    assert_call_resources_released(lab)


@pytest.mark.parametrize("send,receive,direction", [
    (False, False, None), (True, False, "recvonly"),
    (False, True, "sendonly"), (True, True, "sendrecv"),
])
async def test_first_callback_offer_already_has_the_requested_video_directions(lab, send, receive, direction):
    from custom_components.voip_stack.core.sdp_parser import parse_media_sections
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO

    caller, target = lab.phones
    caller.auto_answer = False
    integration_services(lab.hass).get("endpoint_dialer").config[CONF_SIP_VIDEO] = True
    result = await _start(lab, send_video=send, receive_video=receive)
    session = lab.calls.get_session(result["call"]["call_id"])
    await asyncio.wait_for(caller.invited.wait(), 2)
    _connection, _direction, sections = parse_media_sections(caller.last_request.body)
    video = [section for section in sections if section["media"] == "video"]
    assert [section["direction"] for section in video] == ([] if direction is None else [direction])
    assert not target.invites
    await _hangup(lab, session)
    await asyncio.wait_for(session.terminated.wait(), 2)
    assert_call_resources_released(lab)


async def test_linked_account_answer_requires_a_browser_document(lab):
    """An account command must not silently answer its associated ESP client."""
    from custom_components.voip_stack.pbx.call.phases import LegKind
    from .test_managed_account_received_ha import attach_hardware

    attach_hardware(lab, "bedroom1")
    caller, target = lab.phones
    caller.auto_answer = target.auto_answer = False
    result = await _start(lab)
    session = lab.calls.get_session(result["call"]["call_id"])
    try:
        await asyncio.wait_for(caller.invited.wait(), 2)
        caller.answer()
        await asyncio.wait_for(target.invited.wait(), 2)
        endpoint = lab.runtime.endpoints.require("bedroom1")
        with pytest.raises(ServiceValidationError, match="document"):
            await lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": endpoint.account_device_id,
                "call_id": session.call_id,
                "expected_generation": session.generation,
            }, blocking=True, context=Context())
        assert not target.answered.is_set()
        assert not session.answer_committed
        assert not any(leg.kind is LegKind.BROWSER for leg in session.legs.values())
    finally:
        await _hangup(lab, session)
        await asyncio.wait_for(session.terminated.wait(), 2)
    assert_call_resources_released(lab)


async def test_callback_uses_the_initial_invite_budget_for_both_accounts(lab, monkeypatch):
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    lab.runtime.transport_config["sip_invite_timeout"] = 17
    invite = SipCallClient.invite
    budgets = []

    async def observe(client, *args, **kwargs):
        budgets.append(kwargs["timeout"])
        return await invite(client, *args, **kwargs)

    monkeypatch.setattr(SipCallClient, "invite", observe)
    result = await _start(lab)
    session = lab.calls.get_session(result["call"]["call_id"])
    try:
        await _until(lambda: session.answer_committed)
        assert budgets == [17, 17]
    finally:
        await _hangup(lab, session)
        await asyncio.wait_for(session.terminated.wait(), 2)
