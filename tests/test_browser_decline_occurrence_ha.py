"""Public decline commands keep their selected Call generation and Dial.

Only HA authorization completion is gated. Real services, permissions, Call
ownership, permanent drivers, document contacts and Dial offers decide whether
the command is accepted. These admission tests open no media or SIP socket.
"""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.services import phone_control
from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
from custom_components.voip_stack.ha.composition.native_services import register_native_services as _async_register_services
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha


@dataclass
class DeclineRig:
    hass: HomeAssistant
    runtime: VoipStackRuntime
    calls: CallRegistry
    user: User
    endpoint: PhoneEndpoint
    other: PhoneEndpoint
    session: CallSession | None = None
    tasks: list[asyncio.Task[Any]] = field(default_factory=list)

    def ringing_call(self, adapter: str) -> CallSession:
        """Supply admitted signaling facts to the production command boundary."""
        with self.calls.state_operation():
            session = self.calls.upsert(
                "decline-occurrence", state="ringing", owner="router",
                source_endpoint_id=self.endpoint.endpoint_id if adapter == "sip" else "external",
                dest_endpoint_id=self.other.endpoint_id,
            )
            for endpoint in (self.endpoint, self.other):
                source = adapter == "sip" and endpoint is self.endpoint
                self.calls.claim_endpoint(session.call_id, endpoint.endpoint_id,
                    role="source" if source else "destination")
                self.calls.observe_leg(session.call_id, f"participant:{endpoint.endpoint_id}",
                    kind=LegKind.SIP if source else LegKind.BROWSER, role="caller" if source else 'browser_phone', state="ringing",
                    endpoint_id=endpoint.endpoint_id)
        self.session = session
        self.new_dial(adapter)
        return session

    def new_dial(self, adapter: str) -> DialAttempt:
        """Install the real next offer window without simulating its decisions."""
        assert self.session is not None
        contacts = self.runtime.browser_documents
        dial = DialAttempt(self.session,
            offers=DocumentOffers(current=lambda leg: contacts.is_current(leg.presence_record)))
        offered_accounts = (self.endpoint, self.other) if adapter == "browser" else (self.other,)
        for endpoint in offered_accounts:
            for record in contacts.documents_for(endpoint.endpoint_id):
                dial.offers.candidate(BrowserLeg(
                    endpoint.username, endpoint.endpoint_id, endpoint.name, endpoint.device_id,
                    media_client_id=record.document_id,
                    presence_token=record.token, presence_record=record,
                ))
        return dial

    def data(self, *, exact: bool = True, **changes: Any) -> dict[str, Any]:
        """Build the public account command, without selecting one document."""
        assert self.session is not None
        data: dict[str, Any] = {
            "device_id": self.endpoint.device_id,
            "call_id": self.session.call_id,
            "status": 603,
        }
        if exact:
            data.update(expected_generation=self.session.generation,
                        dial_id=self.session.artifacts.dial_attempt.operation.operation_id)
        return {**data, **changes}

    async def invoke(self, data: dict[str, Any]) -> None:
        """Use HA's registered schema, permission check and command dispatcher."""
        await self.hass.services.async_call(
            "voip_stack", "decline", data, blocking=True,
            context=Context(user_id=self.user.id),
        )


@pytest.fixture
async def decline_rig(hass: HomeAssistant):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    endpoints = EndpointRegistry()
    devices, entities = dr.async_get(hass), er.async_get(hass)
    entities.async_get_or_create("event", "voip_stack", "voip_stack_call_event",
                                config_entry=entry)
    for identity in ("decline-target", "decline-sibling"):
        device = devices.async_get_or_create(config_entry_id=entry.entry_id,
            identifiers={("voip_stack", identity)})
        entity = entities.async_get_or_create("sensor", "voip_stack", identity,
            config_entry=entry, device_id=device.id)
        endpoints.register(PhoneEndpoint(identity, identity.title(), "sip_account",
            username=identity, device_id=device.id,
            entity_ids=frozenset({entity.entity_id})))
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    runtime = VoipStackRuntime(
        transport_config={}, assist_config={}, trunk_config={}, endpoints=endpoints,
        phones=PhoneAdapterRegistry(hass, endpoints), sip=calls,
        browser_documents=BrowserDocuments(),
    )
    entry.runtime_data = runtime
    compose_call_runtime(hass, runtime)
    user = await hass.auth.async_create_user("Decline controller", group_ids=[GROUP_ID_ADMIN])
    for endpoint in endpoints.endpoints:
        for document in ("first", "second"):
            runtime.browser_documents.acquire(endpoint.endpoint_id,
                f"{endpoint.endpoint_id}:{document}", object(), user.id)
    await _async_register_services(hass)
    rig = DeclineRig(hass, runtime, calls, user,
        endpoints.require("decline-target"), endpoints.require("decline-sibling"))
    try:
        yield rig
    finally:
        for task in rig.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*rig.tasks, return_exceptions=True)
        runtime.browser_documents.close()
        await runtime.services.shutdown(calls)
        assert not calls.sessions
        assert not calls.endpoint_claims_snapshot()
        assert not runtime.tasks
        assert not runtime.media.owners_for("audio")
        assert not runtime.media.owners_for("video")


@pytest.mark.parametrize("adapter", ["browser", "sip"])
@pytest.mark.parametrize("replacement", ["generation", "dial"])
@pytest.mark.parametrize("timing", ["before_command", "during_authorization"])
async def test_stale_account_decline_cannot_mutate_replacement(
    decline_rig: DeclineRig, monkeypatch: pytest.MonkeyPatch,
    adapter: str, replacement: str, timing: str,
):
    rig = decline_rig
    previous = rig.ringing_call(adapter)
    previous_dial = previous.artifacts.dial_attempt
    data = rig.data()
    authorized, release = asyncio.Event(), asyncio.Event()
    native_authorize = phone_control.async_require_phone_service_control

    async def authorize(*args: Any, **kwargs: Any) -> None:
        await native_authorize(*args, **kwargs)
        authorized.set()
        await release.wait()

    if timing == "during_authorization":
        monkeypatch.setattr(phone_control, "async_require_phone_service_control", authorize)
        command = asyncio.create_task(rig.invoke(data))
        rig.tasks.append(command)
        await authorized.wait()
    else:
        command = None

    if replacement == "generation":
        await rig.calls.terminate_call_wait(previous.call_id,
            intent=TerminationIntent(TerminalReason.CANCELLED))
        current = rig.ringing_call(adapter)
        assert current is not previous and current.generation != previous.generation
    else:
        current = previous
        rig.new_dial(adapter)
    current_dial = current.artifacts.dial_attempt
    assert current_dial is not previous_dial
    participants = dict(current.legs)
    drivers = {identity: leg.driver for identity, leg in participants.items()}
    claims = dict(current.endpoint_claims)
    records = []
    unsubscribe = rig.calls.subscribe_state(records.append)
    release.set()
    try:
        with pytest.raises(ServiceValidationError, match="generation|Dial"):
            if command is None:
                await rig.invoke(data)
            else:
                await command
        assert rig.calls.get_session(current.call_id) is current and current.live
        assert current.artifacts.dial_attempt is current_dial and current_dial.accepting
        assert current.endpoint_claims == claims
        assert current.legs == participants
        assert all(current.legs[identity].driver is driver for identity, driver in drivers.items())
        assert all(not offer.response.done() for offer in current_dial.offers.pending.values())
        assert all(not leg.closed for leg in participants.values())
        assert not records
    finally:
        release.set()
        unsubscribe()


@pytest.mark.parametrize("selection", ["legacy", "generation", "dial", "both"])
async def test_manual_decline_reaches_all_current_account_documents_only(
    decline_rig: DeclineRig, selection: str,
):
    rig = decline_rig
    session = rig.ringing_call("browser")
    dial = session.artifacts.dial_attempt
    data = rig.data(exact=False)
    if selection in {"generation", "both"}:
        data["expected_generation"] = session.generation
    if selection in {"dial", "both"}:
        data["dial_id"] = dial.operation.operation_id
    assert "media_client_id" not in data
    await rig.invoke(data)
    assert session.live and dial.accepting
    assert len(dial.offers.pending) == 4
    for offer in dial.offers.pending.values():
        if offer.leg.endpoint_id == rig.endpoint.endpoint_id:
            choice = offer.response.result()
            assert choice.action == "decline" and choice.status == 603
            assert choice.media_client_id == offer.leg.media_client_id
            assert choice.termination_intent.reason is TerminalReason.DECLINED
            assert choice.termination_intent.actor_endpoint_id == rig.endpoint.endpoint_id
        else:
            assert not offer.response.done()
    assert rig.calls.get_session(session.call_id) is session
    assert all(not leg.closed for leg in session.legs.values())


async def test_document_decline_keeps_other_documents_pending(decline_rig: DeclineRig):
    rig = decline_rig
    session = rig.ringing_call("browser")
    dial = session.artifacts.dial_attempt
    document = f"{rig.endpoint.endpoint_id}:first"
    await rig.invoke(rig.data(media_client_id=document))
    assert session.live and dial.accepting
    for offer in dial.offers.pending.values():
        if offer.leg.media_client_id == document:
            assert offer.response.result().termination_intent.reason is TerminalReason.DECLINED
        else:
            assert not offer.response.done()


@pytest.mark.parametrize("successor", ["none", "dial", "participant", "reservation"])
async def test_declined_sip_candidate_cleanup_cannot_release_successor_claim(
    decline_rig: DeclineRig, successor: str,
):
    rig = decline_rig
    session = rig.ringing_call("sip")
    endpoint = rig.endpoint.endpoint_id
    rig.calls.claim_endpoint(session.call_id, endpoint, role="destination")
    participant = session.legs[f"participant:{endpoint}"]
    dial = session.artifacts.dial_attempt
    entered, release = asyncio.Event(), asyncio.Event()
    client = SipCallClient(local_ip="127.0.0.1", local_name="Decline candidate",
        local_sip_port=0, local_rtp_port=0, call_id=participant.leg_id)
    reservation = rig.runtime.rtp_port_pool.admit(())
    closed = []

    async def close_candidate(reason: str) -> None:
        closed.append(reason)
        entered.set()
        await release.wait()
        await client.close()
        reservation.release()

    rig.calls.observe_leg(session.call_id, participant.leg_id, kind=LegKind.SIP, role="callee",
        endpoint_id=endpoint, state="ringing", bind_signaling=SipClientBinding(client), closer=close_candidate)
    dial.attempts.append(OutboundLeg(endpoint, "sip:decline-target@127.0.0.1",
        client, reservation, endpoint_id=endpoint, candidate_id=participant.leg_id))
    command = asyncio.create_task(rig.invoke(rig.data()))
    rig.tasks.append(command)
    replacement_participant = None
    try:
        await entered.wait()
        assert participant.leg_id not in session.legs
        assert endpoint in session.endpoint_claims
        if successor == "dial":
            replacement_dial = rig.new_dial("sip")
            assert replacement_dial is not dial
        elif successor == "participant":
            rig.calls.observe_leg(session.call_id, participant.leg_id, kind=LegKind.SIP, role="callee",
                endpoint_id=endpoint, state="ringing")
            replacement_participant = session.legs[participant.leg_id]
            assert replacement_participant is not participant
        elif successor == "reservation":
            rig.calls.release_endpoint_claim(session.call_id, endpoint)
            rig.calls.claim_endpoint(session.call_id, endpoint, role="destination")
        claim = next(resource for resource in session.resources
                     if resource.name == f"endpoint_claim:{endpoint}")
        release.set()
        await command
        assert rig.calls.get_session(session.call_id) is session and session.live
        if successor == "none":
            assert endpoint not in session.endpoint_claims
            assert not rig.runtime.endpoints.require(endpoint).active_call_id
            assert not any(resource is claim for resource in session.resources)
        else:
            assert session.endpoint_claims[endpoint] == "destination"
            assert rig.runtime.endpoints.require(endpoint).active_call_id == session.call_id
            assert next(resource for resource in session.resources
                        if resource.name == f"endpoint_claim:{endpoint}") is claim
        assert participant.closed and closed == ["declined"]
        assert reservation.released
        assert not any(offer.response.done() for offer in session.artifacts.dial_attempt.offers.pending.values())
        if replacement_participant is not None:
            assert session.legs[participant.leg_id] is replacement_participant
            assert not replacement_participant.closed and replacement_participant.driver.current()
    finally:
        release.set()
        await asyncio.gather(command, return_exceptions=True)
        await client.close()
        reservation.release()
