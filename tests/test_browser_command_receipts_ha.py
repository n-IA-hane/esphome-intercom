"""Registered HA commands share receipts without weakening live admission.

Real HA services, users, permissions, document contacts and Call ownership cross
the boundary. A completion gate replaces only the admitted primitive's I/O
entry; it makes no Call, pickup, media or routing decisions. Native behavior of
those primitives is qualified separately by their UDP/browser integration tests.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_READ_ONLY
from homeassistant.auth.models import User
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.services import pickup as call_pickup
from custom_components.voip_stack.ha.services import phone_control
from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocument, BrowserDocuments
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.runtime.command_receipts import CommandReceipts, CommandScope
from custom_components.voip_stack.ha.runtime.phone_commands import DocumentCommandResult
from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
from custom_components.voip_stack.ha.composition.native_services import register_native_services as _async_register_services
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.ha.services.softphone_originate import BrowserOriginationResult

from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha

DOCUMENT_ID = "browser-receipt-document"
PUBLIC_CALL_ID = "retained-receipt-call"


class ObservedReceipts[Result](CommandReceipts[Result]):
    """Expose a completion gate after the actual owner has admitted a waiter."""

    def __init__(self, *, capacity: int = 256) -> None:
        super().__init__(capacity=capacity)
        self.admissions: asyncio.Queue[asyncio.Task[Result]] = asyncio.Queue()
        self.observed: list[asyncio.Task[Result]] = []

    def admit(
        self,
        scope: CommandScope,
        request_id: str,
        fingerprint: str,
        work: Callable[[], Coroutine[object, object, Result]],
        spawn: Callable[[Coroutine[object, object, Result]], asyncio.Task[Result]],
    ) -> asyncio.Task[Result]:
        """Observe the accepted task without replacing admission or retention."""
        task = super().admit(scope, request_id, fingerprint, work, spawn)
        self.observed.append(task)
        self.admissions.put_nowait(task)
        return task


@dataclass
class ManualClock:
    now: float = 100.0

    def __call__(self) -> float:
        """Supply the real document registry with a deterministic lease clock."""
        return self.now


@dataclass
class PrimitiveGate:
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    complete: asyncio.Event = field(default_factory=asyncio.Event)
    invocations: list[ServiceCall] = field(default_factory=list)
    error: Exception | None = None

    async def wait(self, call: ServiceCall) -> None:
        """Delay a primitive completion while the real boundary serves retries."""
        self.invocations.append(call)
        self.entered.set()
        await self.complete.wait()
        if self.error is not None:
            raise self.error


def ringing_call(calls: CallRegistry, target: PhoneEndpoint) -> CallSession:
    """Supply a real eligible Call as input to the pickup admission boundary."""
    with calls.state_operation():
        session = calls.upsert(
            PUBLIC_CALL_ID, state="ringing", owner="router",
            caller="External caller", callee=target.name,
            source_endpoint_id="external-source", dest_endpoint_id=target.endpoint_id,
        )
        calls.claim_endpoint(session.call_id, target.endpoint_id, role="destination")
        calls.observe_leg(session.call_id, "ringing-target", kind=LegKind.SIP, role="callee",
                          endpoint_id=target.endpoint_id, state="ringing")
    return session


@dataclass
class ReceiptRig:
    hass: HomeAssistant
    runtime: VoipStackRuntime
    calls: CallRegistry
    source: PhoneEndpoint
    target: PhoneEndpoint
    user: User
    other_user: User
    clock: ManualClock
    contact: BrowserDocument
    session: CallSession
    gate: PrimitiveGate
    receipts: ObservedReceipts[DocumentCommandResult]
    waiters: list[asyncio.Task[Any]] = field(default_factory=list)

    def install_receipts(self, *, capacity: int) -> None:
        """Compose one bounded request owner for both public service adapters."""
        self.receipts = ObservedReceipts[DocumentCommandResult](capacity=capacity)
        self.runtime.browser_commands = self.receipts

    def data(self, service: str, *, request_id: str = "1:original",
             exact: bool = True, **changes: Any) -> dict[str, Any]:
        """Build public service data without bypassing its registered schema."""
        data: dict[str, Any] = {
            "device_id": self.source.device_id,
            "media_client_id": DOCUMENT_ID,
            "request_id": request_id,
        }
        if service == "call":
            data["destination"] = self.target.extension
        else:
            data["target_device_id"] = self.target.device_id
            if exact:
                data.update(call_id=self.session.call_id,
                            expected_generation=self.session.generation,
                            leg_id="ringing-target")
        return {**data, **changes}

    async def invoke(self, service: str, data: dict[str, Any], *,
                     user: User | None = None) -> dict[str, Any]:
        """Enter through HA's schema, authorization and concrete service handler."""
        return await self.hass.services.async_call(
            "voip_stack", service, data, blocking=True, return_response=True,
            context=Context(user_id=(user or self.user).id),
        )

    def start(self, service: str, data: dict[str, Any]) -> asyncio.Task[dict[str, Any]]:
        """Keep every reply waiter observable and drainable by fixture cleanup."""
        task = asyncio.create_task(self.invoke(service, data))
        self.waiters.append(task)
        return task

    def new_ringing_call(self) -> CallSession:
        """Supply a real eligible Call as input to the pickup admission boundary."""
        return ringing_call(self.calls, self.target)


@pytest.fixture
async def receipt_rig(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch):
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    entities, devices = er.async_get(hass), dr.async_get(hass)
    entities.async_get_or_create("event", "voip_stack", "voip_stack_call_event",
                                config_entry=entry)
    endpoints = EndpointRegistry()
    for identity, extension in (("receipt-source", "101"), ("receipt-target", "102")):
        device = devices.async_get_or_create(config_entry_id=entry.entry_id,
            identifiers={("voip_stack", identity)})
        entity = entities.async_get_or_create("sensor", "voip_stack", identity,
            config_entry=entry, device_id=device.id)
        endpoints.register(PhoneEndpoint(identity, identity.title(), "sip_account",
            username=identity, extension=extension, device_id=device.id,
            entity_ids=frozenset({entity.entity_id}), availability="available"))
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    clock = ManualClock()
    receipts = ObservedReceipts[DocumentCommandResult]()
    runtime = VoipStackRuntime(
        transport_config={}, assist_config={}, trunk_config={}, endpoints=endpoints,
        phones=PhoneAdapterRegistry(hass, endpoints), sip=calls,
        browser_documents=BrowserDocuments(clock=clock),
        browser_commands=receipts,
    )
    entry.runtime_data = runtime
    compose_call_runtime(hass, runtime)
    # HA makes its first real user the owner, whose permissions cannot be
    # revoked by changing groups. Exercise a separate ordinary administrator.
    await hass.auth.async_create_user("HA owner", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user("Document owner", group_ids=[GROUP_ID_ADMIN])
    other_user = await hass.auth.async_create_user("Other controller", group_ids=[GROUP_ID_ADMIN])
    assert not user.is_owner
    source, target = endpoints.require("receipt-source"), endpoints.require("receipt-target")
    contact = runtime.browser_documents.acquire(source.endpoint_id, DOCUMENT_ID,
        object(), user.id, connection_epoch=1)
    rig = ReceiptRig(hass, runtime, calls, source, target, user, other_user, clock,
        contact, ringing_call(calls, target), PrimitiveGate(), receipts)

    async def originate(call: ServiceCall, *, endpoint_id: str,
                        browser_endpoint: PhoneEndpoint,
                        force_ha_bridge: bool) -> BrowserOriginationResult:
        assert endpoint_id == source.endpoint_id
        assert browser_endpoint.endpoint_id == source.endpoint_id
        assert not force_ha_bridge
        await rig.gate.wait(call)
        return BrowserOriginationResult(rig.session.call_id, rig.session.state)

    async def pickup(call: ServiceCall, endpoint: PhoneEndpoint, session: CallSession,
                     *, target_endpoint: PhoneEndpoint) -> CallSession:
        assert endpoint.endpoint_id == source.endpoint_id
        assert target_endpoint.endpoint_id == target.endpoint_id
        assert session is rig.session and calls.get_session(session.call_id) is session
        await rig.gate.wait(call)
        return session

    monkeypatch.setattr(phone_control, "async_originate_browser_call", originate)
    monkeypatch.setattr(call_pickup, "pickup_phone", pickup)
    await _async_register_services(hass)
    try:
        yield rig
    finally:
        rig.gate.complete.set()
        await asyncio.gather(*rig.waiters, return_exceptions=True)
        if runtime.tasks:
            await asyncio.gather(*tuple(runtime.tasks), return_exceptions=True)
        runtime.browser_documents.close()
        await runtime.services.shutdown(calls)
        assert not runtime.tasks
        assert not calls.sessions
        assert not calls.endpoint_claims_snapshot()
        assert not runtime.media.owners_for("audio")
        assert not runtime.media.owners_for("video")


@pytest.mark.parametrize("service", ["call", "pickup"])
async def test_registered_command_joins_alias_retry_and_survives_cancelled_waiter(receipt_rig, service):
    rig = receipt_rig
    data = rig.data(service)
    first = rig.start(service, data)
    accepted = await asyncio.wait_for(rig.receipts.admissions.get(), 2)
    await asyncio.wait_for(rig.gate.entered.wait(), 2)
    second = rig.start(service, {**data, "device_id": rig.source.username})
    duplicate = await asyncio.wait_for(rig.receipts.admissions.get(), 2)
    assert duplicate is accepted and accepted in rig.runtime.tasks
    assert len(rig.gate.invocations) == 1
    assert rig.gate.invocations[0].context.user_id == rig.user.id
    assert rig.gate.invocations[0].data["request_id"] == data["request_id"]
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not accepted.done() and not second.done()
    rig.gate.complete.set()
    result = await asyncio.wait_for(second, 2)
    repeated = await rig.invoke(service, data)
    assert result == repeated
    identity = result["call"]["call_id"] if service == "call" else result["call_id"]
    assert identity == rig.session.call_id
    assert all(task is accepted for task in rig.receipts.observed)
    assert len(rig.gate.invocations) == 1
    assert rig.calls.get_session(identity) is rig.session
    assert rig.session.endpoint_claims == {rig.target.endpoint_id: "destination"}


@pytest.mark.parametrize("service", ["call", "pickup"])
async def test_registered_command_replays_real_boundary_failure(receipt_rig, service):
    rig = receipt_rig
    error = rig.gate.error = ServiceValidationError("The prepared endpoint rejected this operation")
    data = rig.data(service)
    first = rig.start(service, data)
    await asyncio.wait_for(rig.gate.entered.wait(), 2)
    second = rig.start(service, data)
    await asyncio.wait_for(rig.receipts.admissions.get(), 2)
    await asyncio.wait_for(rig.receipts.admissions.get(), 2)
    rig.gate.complete.set()
    failures = await asyncio.gather(first, second, return_exceptions=True)
    assert all(item is error for item in failures)
    with pytest.raises(ServiceValidationError) as repeated:
        await rig.invoke(service, data)
    assert repeated.value is error
    assert len(rig.gate.invocations) == 1
    assert rig.calls.get_session(rig.session.call_id) is rig.session
    assert rig.session.endpoint_claims == {rig.target.endpoint_id: "destination"}


@pytest.mark.parametrize("service", ["call", "pickup"])
@pytest.mark.parametrize("revocation", ["disconnect", "lease_expired", "other_user", "permission"])
async def test_cached_receipt_does_not_bypass_current_admission(receipt_rig, service, revocation):
    rig = receipt_rig
    rig.gate.complete.set()
    data = rig.data(service)
    await rig.invoke(service, data)
    user = rig.user
    if revocation == "disconnect":
        assert rig.runtime.browser_documents.withdraw(rig.contact)
    elif revocation == "lease_expired":
        rig.clock.now = rig.contact.expires_at
    elif revocation == "other_user":
        user = rig.other_user
    else:
        await rig.hass.auth.async_update_user(rig.user, group_ids=[GROUP_ID_READ_ONLY])
    expected = Unauthorized if revocation == "permission" else ServiceValidationError
    with pytest.raises(expected):
        await rig.invoke(service, data, user=user)
    assert len(rig.receipts.observed) == 1
    assert len(rig.gate.invocations) == 1
    assert rig.calls.get_session(rig.session.call_id) is rig.session
    assert rig.session.endpoint_claims == {rig.target.endpoint_id: "destination"}


@pytest.mark.parametrize("service", ["call", "pickup"])
async def test_evicted_retry_cannot_select_successor_with_same_call_id(receipt_rig, service):
    rig = receipt_rig
    rig.install_receipts(capacity=1)
    rig.gate.complete.set()
    # A phone-level pickup is permitted to omit Call selectors. Without an
    # authoritative receipt fence its retry would select the new ringing Call.
    old_data = rig.data(service, exact=False)
    await rig.invoke(service, old_data)
    await rig.invoke(service, {**old_data, "request_id": "2:replacement-receipt"})
    old = rig.session
    await rig.calls.terminate_call_wait(old.call_id,
        intent=TerminationIntent(TerminalReason.CANCELLED), generation=old.generation)
    rig.session = rig.new_ringing_call()
    successor = rig.session
    assert successor is not old and successor.generation != old.generation
    with pytest.raises(ServiceValidationError, match="expired"):
        await rig.invoke(service, old_data)
    assert len(rig.gate.invocations) == 2
    assert rig.calls.get_session(successor.call_id) is successor
    assert successor.endpoint_claims == {rig.target.endpoint_id: "destination"}
    assert successor.legs["ringing-target"].state == "ringing"


@pytest.mark.parametrize("service", ["call", "pickup"])
async def test_same_request_id_cannot_be_reused_for_another_public_intent(receipt_rig, service):
    rig = receipt_rig
    rig.gate.complete.set()
    data = rig.data(service)
    await rig.invoke(service, data)
    changed = ({**data, "destination": "103"} if service == "call"
               else {**data, "target_device_id": rig.source.device_id})
    with pytest.raises(ServiceValidationError, match="another intention"):
        await rig.invoke(service, changed)
    assert len(rig.gate.invocations) == 1
    assert len(rig.receipts.observed) == 1
    assert rig.calls.get_session(rig.session.call_id) is rig.session


@pytest.mark.parametrize("first_service", ["call", "pickup"])
async def test_request_identifier_cannot_change_service_within_document_scope(receipt_rig, first_service):
    rig = receipt_rig
    rig.gate.complete.set()
    second_service = "pickup" if first_service == "call" else "call"
    await rig.invoke(first_service, rig.data(first_service))
    with pytest.raises(ServiceValidationError, match="another intention"):
        await rig.invoke(second_service, rig.data(second_service))
    assert len(rig.gate.invocations) == 1
    assert rig.calls.get_session(rig.session.call_id) is rig.session


@pytest.mark.parametrize("first_service", ["call", "pickup"])
async def test_evicted_sequence_cannot_cross_service_boundary(receipt_rig, first_service):
    rig = receipt_rig
    rig.install_receipts(capacity=1)
    rig.gate.complete.set()
    second_service = "pickup" if first_service == "call" else "call"
    await rig.invoke(first_service, rig.data(first_service, request_id="1:first"))
    await rig.invoke(first_service, rig.data(first_service, request_id="3:newer"))
    with pytest.raises(ServiceValidationError, match="expired"):
        await rig.invoke(second_service, rig.data(second_service, request_id="2:delayed"))
    assert len(rig.gate.invocations) == 2
    assert rig.calls.get_session(rig.session.call_id) is rig.session
