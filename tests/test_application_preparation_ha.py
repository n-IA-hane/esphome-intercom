"""Shared discovery never makes a registrar Contact or endpoint policy stale."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.composition import automation_dial
from custom_components.voip_stack.ha.directory.application_targets import async_prepare_application_calls
from custom_components.voip_stack.ha.services import service_handlers, services
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.plan.peer import Peer
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.trigger import VoipCallTrigger
from .test_automation_originate_ha import lab as lab, PHONE_PASSWORD, assert_call_resources_released, register_shared_phone

pytestmark = pytest.mark.ha


async def register_contact(lab, *, contact, address, expires):
    """Apply an authenticated REGISTER through the real production registrar."""
    registrar = _integration_services(lab.hass).get("registrar")
    uri = f"sip:127.0.0.1:{lab.runtime.transport_config['sip_port']}"
    identity = "fresh-contact-" + uuid4().hex

    async def exchange(cseq, authorization=""):
        headers = [("Via", f"SIP/2.0/UDP {address[0]}:{address[1]};branch=z9hG4bK-{identity}-{cseq};rport"),
            ("From", "<sip:bedroom0@127.0.0.1>;tag=fresh"), ("To", "<sip:bedroom0@127.0.0.1>"),
            ("Call-ID", identity), ("CSeq", f"{cseq} REGISTER"), ("Contact", contact), ("Expires", str(expires))]
        if authorization:
            headers.append(("Authorization", authorization))
        return await registrar.handle_register(sip.parse_message(sip.build_request("REGISTER", uri, headers)), address, "UDP")

    challenge = await exchange(1)
    assert challenge.status == 401
    header = next(value for name, value in challenge.headers if name.casefold() == "www-authenticate")
    authorization = build_digest_authorization(challenge_header=header, username="bedroom0",
        password=PHONE_PASSWORD, method="REGISTER", uri=uri)
    assert (await exchange(2, authorization)).status == 200


async def prepared_call(lab):
    for phone in lab.phones:
        phone.direction = "recvonly"
    preparation = await async_prepare_application_calls(lab.hass)
    endpoint = lab.runtime.endpoints.by_username("bedroom0")
    address = lab.phones[0].transport.get_extra_info("sockname")
    # Exercise stale physical discovery too, not just the saved roster row.
    peer = Peer(name=endpoint.name, host=address[0], sip_port=address[1],
        endpoint_id=endpoint.endpoint_id, endpoint_kind="sip_account", sip_uri_user=endpoint.username,
        contact_uri=f"sip:bedroom0@{address[0]}:{address[1]}")
    return replace(preparation, peers=(peer,))


async def originate(lab, preparation):
    return await automation_dial.async_originate_application_call(
        ServiceCall(lab.hass, "voip_stack", "call", {"destination": "bedroom0", "answer_timeout": 1}, context=Context()),
        routes=lab.runtime.automation_commands, source=RosterEntry("paging:test", name="Announcement", metadata={"virtual_endpoint": "paging", "automation_timeout": 120}),
        answer_mode="Auto", audio_direction="sendonly", preparation=preparation)


@pytest.mark.parametrize("when", ["after_prepare", "during_route_window"])
async def test_prepared_paging_dials_current_contact_after_registration_moves(lab, when):
    preparation = await prepared_call(lab)
    old_address = lab.phones[0].transport.get_extra_info("sockname")
    new_address = lab.phones[1].transport.get_extra_info("sockname")

    async def rebind():
        await register_contact(lab, contact="*", address=old_address, expires=0)
        await register_shared_phone(lab, 0, network=True, peer=lab.phones[1])

    tasks = []
    detach = None
    if when == "during_route_window":
        await services.async_register_services(lab.hass, {"route": service_handlers._handle_sip_route_service})

        async def move_and_resume(call, context):
            await rebind()
            await lab.hass.services.async_call("voip_stack", "route", {
                "action": "default", "call_id": call["call_id"], "expected_generation": call["generation"],
            }, blocking=True, context=context)

        def on_route(payload, _description, context):
            task = lab.hass.async_create_task(move_and_resume(payload["call"], context))
            tasks.append(task)
            return task

        trigger = VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.route_requested", options={"caller": "Announcement"}))
        detach = await trigger.async_attach_runner(on_route)
    else:
        await rebind()
    token = None
    try:
        token = await originate(lab, preparation)
        await asyncio.gather(*tasks)
        assert len(tasks) == int(when == "during_route_window")
        assert not lab.phones[0].invites
        assert len(lab.phones[1].invites) == 1
        actual = sip.parse_sip_uri(lab.phones[1].invites[0].uri)
        assert (actual.host, actual.port) == new_address
        endpoint = lab.runtime.endpoints.by_username("bedroom0")
        assert endpoint.active_call_id == token["call_id"]
    finally:
        if detach is not None:
            detach()
        await asyncio.gather(*tasks, return_exceptions=True)
        if token is not None:
            await lab.calls.terminate_call_wait(token["call_id"], intent=legacy_intent_from(TerminationIntent, "test_done"))
    assert_call_resources_released(lab)


@pytest.mark.parametrize("change", ["expired_contact", "dnd", "busy", "removed_endpoint"])
async def test_prepared_paging_rejects_current_unreachable_or_disabled_target(lab, change):
    preparation = await prepared_call(lab)
    endpoint = lab.runtime.endpoints.by_username("bedroom0")
    if change == "expired_contact":
        address = lab.phones[0].transport.get_extra_info("sockname")
        await register_contact(lab, contact="*", address=address, expires=0)
    elif change == "dnd":
        lab.runtime.endpoints.update(endpoint.endpoint_id, dnd=True)
    elif change == "busy":
        lab.runtime.endpoints.claim_call(endpoint.endpoint_id, "other-owner")
    else:
        lab.runtime.endpoints.remove(endpoint.endpoint_id)
    with pytest.raises(ServiceValidationError):
        await originate(lab, preparation)
    assert all(not phone.invites for phone in lab.phones)
    if change == "busy":
        assert lab.runtime.endpoints.get(endpoint.endpoint_id).active_call_id == "other-owner"
        lab.runtime.endpoints.release_call(endpoint.endpoint_id, "other-owner")
    assert_call_resources_released(lab)
