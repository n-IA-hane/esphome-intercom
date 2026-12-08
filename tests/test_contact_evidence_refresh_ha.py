"""Actual REGISTER/OPTIONS/INVITE with source admission suspended at its owner."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from custom_components.voip_stack.drivers.sip import sip_capabilities
from custom_components.voip_stack.ha.runtime import entry as runtime_entry
from custom_components.voip_stack.ha.sip import signaling
from custom_components.voip_stack.ha.composition.routing import endpoint_dialing
from .test_contact_options_lifetime_ha import registration as registration
from .test_sip_capabilities_ha import authorized_register
from .test_endpoint_dialing import _dialer

import asyncio

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from custom_components.voip_stack.drivers.ws.web_participation_driver import (
    WebLegDriver,
)
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.ha.directory.directory_runtime import (
    compose_directory_entries,
)
from custom_components.voip_stack.pbx.account.phone_endpoint import (
    EndpointKind,
    PhoneEndpoint,
)
from .test_sip_capabilities_ha import RegisteredPeer, register_peer, wait_until
from .test_trunk_calls_ha import lab as lab, trunks as trunks
from .native_document_test_inputs import begin_call, drain_tasks, register_documents

pytestmark = pytest.mark.ha

CAPS = (
    "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Independent contact\r\n"
    "c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 96 97\r\n"
    "a=rtpmap:96 L16/48000/1\r\na=rtpmap:97 L16/16000/1\r\n"
    "a=ptime:10\r\na=maxptime:20\r\na=sendrecv\r\n"
    "m=video 0 RTP/AVP 26\r\na=rtpmap:26 JPEG/90000\r\na=sendrecv\r\n"
).encode()


class Peer(RegisteredPeer):
    def __init__(self):
        super().__init__("timeout")
        self.offers = []

    def datagram_received(self, raw, address):
        request = sip.parse_message(raw)
        if request.method == "INVITE":
            self.offers.append((request, address))
            self.invites.put_nowait(request)
            self.answer(request, address, 180)
        elif request.method == "CANCEL":
            self.answer(request, address)
            for pending, remote in self.offers:
                if pending.header("Call-ID") == request.header("Call-ID"):
                    self.answer(pending, remote, 487)
        else:
            super().datagram_received(raw, address)


@pytest.mark.parametrize("trunks", ["video"], indirect=True)
async def test_same_contact_options_completed_during_source_admission_reaches_initial_offer(
    trunks, monkeypatch, hass_admin_user, tmp_path
):
    runtime = trunks
    caller = PhoneEndpoint(
        endpoint_id="race-browser",
        name="Race browser",
        device_id="race-browser-device",
        kind=EndpointKind.BROWSER,
        availability="available",
        capabilities=frozenset({"audio", "dtmf", "video"}),
    )
    document = "race-source-document"
    context = await register_documents(runtime, (caller,), hass_admin_user, (document,))
    registrar = integration_services(runtime.hass).get("registrar")
    registrar.enabled = True
    runtime.runtime.endpoints.register(
        PhoneEndpoint(
            endpoint_id="caps",
            name="Caps",
            username="caps",
            kind=EndpointKind.SIP_ACCOUNT,
        )
    )
    registrar.update_accounts(
        [*registrar.accounts.values(), SipAccount("caps", "Caps", "fixture-only")]
    )
    transport, peer = await runtime.hass.loop.create_datagram_endpoint(
        Peer, local_addr=("127.0.0.1", 0)
    )
    entered, release = asyncio.Event(), asyncio.Event()
    original = WebLegDriver.acquire_source

    async def gated_source(self):
        if self.endpoint_id == caller.endpoint_id:
            entered.set()
            await release.wait()
        return await original(self)

    monkeypatch.setattr(WebLegDriver, "acquire_source", gated_source)
    tasks = []
    launch = None
    binding = None
    try:
        await register_peer(runtime, peer)
        options, address = await asyncio.wait_for(peer.options.get(), 1)
        binding = registrar.registered_contacts("caps")[0]
        pinned = (binding.capability_generation, binding.flow_key, binding.contact_uri)
        assert binding.capabilities is None
        automation = [
            row
            for row in runtime.roster
            if row.metadata.get("virtual_endpoint") == "automation"
        ]
        runtime.roster[:] = [
            *compose_directory_entries(
                runtime.hass, [], registrar.registered_roster_entries()
            ),
            *automation,
        ]
        runtime.runtime.directory.replace(runtime.roster)
        launch = asyncio.create_task(
            begin_call(
                runtime, caller, "caps", document, context, tasks, receive_video=True
            )
        )
        await asyncio.wait_for(entered.wait(), 2)
        assert not peer.offers
        peer.answer(options, address, body=CAPS)
        await wait_until(lambda: binding.capabilities_fresh)
        assert pinned == (
            binding.capability_generation,
            binding.flow_key,
            binding.contact_uri,
        )
        release.set()
        request = await asyncio.wait_for(peer.invites.get(), 2)
        assert (
            b" L16/16000/1\r\n" in request.body and b" L16/48000/1\r\n" in request.body
        )
        assert b"JPEG/90000" in request.body
        assert b"H264/90000" not in request.body and b"VP8/90000" not in request.body
        assert b"PCMA/8000" not in request.body and b"PCMU/8000" not in request.body
        assert request.uri == binding.contact_uri
    finally:
        release.set()
        active = runtime.runtime.endpoints.require(caller.endpoint_id).active_call_id
        if active:
            await runtime.hass.services.async_call(
                "voip_stack",
                "hangup",
                {"device_id": caller.device_id, "call_id": active},
                blocking=True,
                context=context,
            )
        if launch is not None:
            launch.cancel()
            await asyncio.gather(launch, return_exceptions=True)
        await drain_tasks(tasks)
        transport.close()
        await runtime.hass.async_block_till_done()
    assert not runtime.calls.sessions


@pytest.mark.parametrize(
    "outcome", ["same", "405", "expired", "generation", "flow", "user-agent", "sibling"]
)
async def test_refresh_uses_only_the_same_admitted_cold_contact_and_keeps_route_fields(
    registration, monkeypatch, outcome
):
    registrar, _binding, manager, clock = registration
    registrar.registrations.clear()
    uri = "sip:desk@127.0.0.9:5061"
    request = authorized_register(registrar, username="desk", contact=uri)
    assert (
        await registrar.handle_register(request, ("127.0.0.9", 5061), "UDP")
    ).status == 200
    binding = registrar.registered_contacts("desk")[0]
    binding.q = 0.25
    old = registrar.registered_roster_entries()[0]
    old = replace(
        old,
        name="Pinned display",
        metadata={**old.metadata, "route_sentinel": {"preserve": "original"}},
    )
    old_projection = old.projected_metadata()
    pinned = old.sip_contacts.primary.lease
    old_flow = binding.flow_key
    if outcome in {"generation", "flow", "user-agent"}:
        request = authorized_register(
            registrar,
            username="desk",
            contact=uri,
            cseq=3,
            call_id="replacement" if outcome == "generation" else "registration",
        )
        if outcome == "user-agent":
            request = sip.parse_message(
                sip.build_request(
                    request.method,
                    request.uri,
                    [*request.headers, ("User-Agent", "new-agent")],
                    request.body,
                )
            )
        assert (
            await registrar.handle_register(
                request, ("127.0.0.9", 5062 if outcome == "flow" else 5061), "UDP"
            )
        ).status == 200
        binding = next(
            row for row in registrar.registered_contacts("desk") if row.cseq == 3
        )
        if outcome in {"generation", "flow"}:
            assert binding.capability_generation != pinned.generation
        if outcome == "flow":
            assert binding.flow_key != old_flow
    if outcome == "sibling":
        other_uri = "sip:desk@127.0.0.10:5061"
        request = authorized_register(
            registrar, username="desk", contact=other_uri, call_id="sibling"
        )
        assert (
            await registrar.handle_register(request, ("127.0.0.10", 5061), "UDP")
        ).status == 200
        binding = next(
            row
            for row in registrar.registered_contacts("desk")
            if row.contact_uri == other_uri
        )
    if outcome == "405":
        manager.async_options.return_value = sip.parse_message(
            sip.build_response(405, "Unavailable", [])
        )
    accepted = await sip_capabilities.probe_contact(
        registrar,
        manager,
        "desk",
        binding.capability_generation,
        current_owners=lambda: True,
    )
    assert accepted == (outcome != "405")
    if outcome == "expired":
        clock.mono = binding.capability_valid_until + 0.01
        registrar.expire()
        assert not binding.capabilities_fresh
    binding.q = 1.0
    fresh = registrar.registered_roster_entries()[0]
    monkeypatch.setattr(runtime_entry, "sip_registrar", lambda _hass: registrar)
    monkeypatch.setattr(signaling, "sip_registrar", lambda _hass: registrar)
    dialer, created, _reused = _dialer(monkeypatch)
    seen = []
    original = endpoint_dialing.sip_target_rtp_audio_profile

    def observe(row, **kwargs):
        seen.append(row)
        return original(row, **kwargs)

    monkeypatch.setattr(endpoint_dialing, "sip_target_rtp_audio_profile", observe)
    ports = SimpleNamespace(
        ports=(12000, 12002), release=Mock(), bind_audio_sockets=Mock()
    )

    def prepare():
        return dialer.prepare_outbound_leg(
            member="desk",
            peers=[],
            roster_entries=[fresh],
            roster_entry_override=old,
            uri_override=uri,
            local_name="Caller",
            port_reservation=ports,
        )

    if outcome in {"generation", "flow"}:
        with pytest.raises(
            ConnectionError, match="selected SIP Contact registration has changed"
        ):
            prepare()
    else:
        offer = prepare()
        assert offer is not None and str(offer.uri) == uri
    used = seen[0]
    assert used.name == old.name and used.reference == old.reference
    assert used.metadata["route_sentinel"] == old.metadata["route_sentinel"]
    assert used.contact_leases == old.contact_leases
    assert [
        (str(row.uri), row.q, row.lease) for row in used.sip_contacts.contacts()
    ] == [(str(row.uri), row.q, row.lease) for row in old.sip_contacts.contacts()]
    assert old.projected_metadata() == old_projection
    encodings = {fmt.encoding for fmt in created["audio_profile"].send_rtp_formats}
    if outcome == "same":
        assert encodings == {"L16"}
        assert (
            used.sip_contacts.media.options is not None
            and used.sip_contacts.media.options.fresh()
        )
    else:
        assert "L16" not in encodings
        assert encodings <= {"OPUS", "G722", "PCMA", "PCMU"}
        assert used is old
    ports.release.assert_not_called()
