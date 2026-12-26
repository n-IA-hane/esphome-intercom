"""A native initial selection can fall back before a SIP phone starts ringing."""

import asyncio

import pytest

from custom_components.voip_stack.ha.services import services, service_handlers
from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
from custom_components.voip_stack.ha.runtime.entry import sip_registrar
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

from .test_automation_originate_ha import lab as lab, register_shared_phone
from .test_native_route_precedence_ha import attach
from .test_trunk_calls_ha import sip_test_account, trunks as trunks
from .test_trunk_shared_identity_ha import client_on_shared_address, dial, finish

pytestmark = pytest.mark.ha


@pytest.mark.parametrize(("scenario", "options", "expected"), [
    ("offline", {}, "sip_480"),
    ("offline", {"fallback_to_original": True}, "original"),
    ("offline", {"fallback_destination": "bedroom0"}, "alternate"),
    ("online", {"fallback_to_original": True}, "primary"),
    ("dnd", {"fallback_to_original": True}, "denied"),
    ("busy", {"fallback_to_original": True}, "denied"),
    ("declined", {"fallback_to_original": True}, "declined"),
    ("fallback_dnd", {"fallback_to_original": True}, "denied"),
])
async def test_native_inbound_phone_fallback_before_ringing(lab, scenario, options, expected):
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="door", username="door", name="Door",
        kind=EndpointKind.SIP_ACCOUNT, availability="available"))
    account = sip_test_account(lab, "door")
    await services.async_register_services(lab.hass, {
        "select_inbound_destination": service_handlers._handle_select_inbound_destination_service,
    })
    if scenario in {"offline", "fallback_dnd"}:
        await register_shared_phone(lab, 1, network=True, expires=0)
        lab.roster[:] = compose_directory_entries(lab.hass, [], sip_registrar(lab.hass).registered_roster_entries())
        lab.runtime.directory.replace(lab.roster)
        assert not lab.runtime.endpoints.require("bedroom1").is_available
    if scenario in {"dnd", "fallback_dnd"}:
        lab.runtime.endpoints.update("bedroom1" if scenario == "dnd" else "bedroom0", dnd=True)
    if scenario == "busy":
        lab.runtime.endpoints.claim_call("bedroom1", "another-call")
    if scenario == "declined":
        lab.phones[1].final_status = 603
    run = await attach(lab, {"caller": "door"}, [
        {"action": "voip_stack.select_inbound_destination", "data": {"destination": "bedroom1", **options}},
    ])
    caller = await client_on_shared_address(lab, password=account.password, user=account.username)
    caller.username = account.username
    try:
        target = "bedroom1" if expected == "alternate" else "bedroom0"
        state = await dial(lab, caller, target)
        await asyncio.gather(*run.tasks)
        assert len(run.snapshots) == 1
        if expected in {"primary", "original", "alternate"}:
            assert state == "in_call"
            index = 1 if expected == "primary" else 0
            assert len(lab.phones[index].invites) == 1 and not lab.phones[1 - index].invites
            await finish(lab, caller)
        else:
            assert state != "in_call"
            if expected == "sip_480":
                assert state == expected
            assert not lab.phones[0].invites
            assert len(lab.phones[1].invites) == int(expected == "declined")
    finally:
        run.detach()
        await caller.close()
        if scenario == "busy":
            assert lab.runtime.endpoints.release_call("bedroom1", "another-call")


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_offline_phone_fallback_preserves_external_call_restriction(trunks):
    lab = trunks
    lab.runtime.transport_config["external_call_blocked_endpoints"] = ["bedroom0"]
    await register_shared_phone(lab, 1, network=True, expires=0)
    await services.async_register_services(lab.hass, {
        "select_inbound_destination": service_handlers._handle_select_inbound_destination_service,
    })
    run = await attach(lab, {"caller": "bedroom0"}, [
        {"action": "voip_stack.select_inbound_destination",
         "data": {"destination": "bedroom1", "fallback_destination": "123456789"}},
    ])
    account = sip_test_account(lab, "bedroom0")
    caller = await client_on_shared_address(lab, password=account.password)
    try:
        assert await dial(lab, caller, "bedroom1") == "sip_403"
        await asyncio.gather(*run.tasks)
        assert len(run.snapshots) == 1
        assert not any(phone.invites for phone in lab.phones)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        run.detach()
        await caller.close()
