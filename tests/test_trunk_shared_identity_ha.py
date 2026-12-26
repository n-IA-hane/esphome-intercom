"""Disambiguate provider logins and shared phone addresses on the HA listener."""

import asyncio

import pytest

from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_trunk import SipTrunkClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config
from custom_components.voip_stack.ha.runtime.entry import integration_services

from .test_automation_originate_ha import (
    PHONE_CAPABILITIES, PHONE_PASSWORD, lab as lab, register_client_capabilities,
)

from .test_trunk_calls_ha import trunks as trunks

pytestmark = pytest.mark.ha


def provider(lab, **settings):
    config = normalized_trunk_config({
        "trunk_enabled": True, "trunk_register": False, "trunk_server": "127.0.0.7",
        "trunk_allowed_ips": ["127.0.0.7/32"], "trunk_options_interval": 0,
        "trunk_inbound_default_target": "bedroom1", "trunk_username": "BEDROOM0", **settings,
    })
    line = SipTrunkClient(config=trunk_client_config(config), local_ip="127.0.0.1",
        local_sip_port=lab.runtime.transport_config["sip_port"], trunk_id="provider")
    lab.runtime.trunk_configs["provider"] = config
    integration_services(lab.hass).adopt("trunk:provider", line, closer=line.stop)


async def client_on_shared_address(lab, *, password="", user="bedroom0"):
    caller = SipCallClient(local_ip="127.0.0.7", local_name="Shared address", local_uri_user=user,
        username="bedroom0", password=password, local_sip_port=0, local_rtp_port=36442,
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(caller.queue), local_addr=("127.0.0.7", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    return caller


async def dial(lab, caller, target):
    state = await caller.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if state == "ringing":
        state = await caller.wait_for_final(timeout=3)
    return state


async def finish(lab, caller):
    await caller.terminate()
    async with asyncio.timeout(3):
        while lab.calls.sessions:
            await asyncio.sleep(.01)
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize(("config", "target", "expected"), [
    ({}, "bedroom0", 1),
    ({"trunk_username": "different"}, "bedroom0", 0),
    ({"trunk_did_source": "to"}, "bedroom0", 0),
    ({"trunk_username": "101", "trunk_did_exceptions": [{"number": "101", "destination": "bedroom0"}]}, "101", 0),
])
async def test_provider_login_is_not_an_implicit_local_destination(lab, config, target, expected):
    provider(lab, **config)
    caller = await client_on_shared_address(lab, user="055123456")
    try:
        assert await dial(lab, caller, target) == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session.routing_origin.inbound_trunk_id == "provider"
        assert not session.participants.source_endpoint_id
        assert len(lab.phones[expected].invites) == 1 and not lab.phones[1 - expected].invites
        await finish(lab, caller)
    finally:
        await caller.close()


@pytest.mark.parametrize("valid", [False, True])
async def test_registered_source_sharing_provider_ip_must_prove_digest(lab, valid):
    provider(lab)
    caller = await client_on_shared_address(lab, password=PHONE_PASSWORD if valid else "wrong-fixture")
    try:
        await register_client_capabilities(lab, 0, caller, PHONE_CAPABILITIES)
        state = await dial(lab, caller, "bedroom1")
        if not valid:
            assert caller.last_sip_status_code == 401
            assert not lab.calls.sessions and not lab.phones[1].invites
            return
        assert state == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert not session.routing_origin.inbound_trunk_id
        assert session.participants.source_endpoint_id == "bedroom0"
        assert len(lab.phones[1].invites) == 1
        await finish(lab, caller)
    finally:
        await caller.close()


async def test_registered_name_on_different_port_does_not_identify_a_phone(lab):
    provider(lab)
    phone = await client_on_shared_address(lab, password=PHONE_PASSWORD)
    incoming = await client_on_shared_address(lab)
    try:
        await register_client_capabilities(lab, 0, phone, PHONE_CAPABILITIES)
        assert incoming.local_sip_port != phone.local_sip_port
        assert await dial(lab, incoming, "bedroom1") == "in_call"
        session = lab.calls.get_session(incoming.dialog_ids.call_id)
        assert session.routing_origin.inbound_trunk_id == "provider"
        assert not session.participants.source_endpoint_id
        await finish(lab, incoming)
    finally:
        await incoming.close()
        await phone.close()


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_registered_phone_sharing_provider_ip_can_use_its_outbound_line(trunks):
    lab = trunks
    provider(lab)
    caller = await client_on_shared_address(lab, password=PHONE_PASSWORD)
    try:
        await register_client_capabilities(lab, 0, caller, PHONE_CAPABILITIES)
        assert await dial(lab, caller, "External") == "in_call"
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert not session.routing_origin.inbound_trunk_id
        assert session.participants.source_endpoint_id == "bedroom0"
        assert session.metadata["outbound_trunk_id"] == "home"
        await finish(lab, caller)
    finally:
        await caller.close()
