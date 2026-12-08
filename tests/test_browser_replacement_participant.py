"""Replacement selects current membership through the common transfer core.

The six historical browser cases retain their identity, ambiguity and rollback
assertions. Reference ports exercise real Call/driver/media ownership without
SIP or HA. The former ``sip_backed`` record is now explicitly unbound history:
a dialog field alone does not grant participation authority. SIP status mapping
and actual Replaces signaling remain covered by the native transfer tests.
"""

from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.bridge.participation import select_participant
from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.call.session import CallLeg
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.transfer import PreparedTransferConnection, attended_transfer
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from tests.support.reference_driver import BackendFactory, PortDriver


pytestmark = pytest.mark.unit


async def conversations(*, history="closed", duplicate=False):
    directory = EndpointRegistry()
    directory.register(PhoneEndpoint("browser", "Browser", kind="browser", availability="available"))
    registry = CallRegistry(allow_dark_sessions=True)
    registry.bind_endpoint_registry(directory)
    factory = registry.connection_factory = BackendFactory()

    def participant(session, identity, role, endpoint_id=""):
        registry.observe_leg(session.call_id, identity, kind=LegKind.SIP, role=role, state="in_call", endpoint_id=endpoint_id)
        leg = session.legs[identity]
        return leg.bind_driver(PortDriver(registry, session, leg))

    original = registry.upsert("C1", state="in_call")
    source = participant(original, "retained-source", "caller")
    departing = participant(original, "departing-original", "callee")
    consultation = registry.upsert("C2", state="in_call")
    operator = participant(consultation, "consultation-operator", "caller")
    historic = consultation.add_leg(CallLeg("browser:history", LegKind.BROWSER,
        endpoint_id="browser", role="callee", dialog=object() if history == "sip_backed" else None))
    historic.observe("in_call" if history == "sip_backed" else "cancelled",
        LegPhase.ANSWERED if history == "sip_backed" else LegPhase(history))
    if history != "sip_backed":
        historic.bind_driver(PortDriver(registry, consultation, historic))
    active = participant(consultation, "browser:current", "callee", "browser")
    relays = []
    for session, left, right in ((original, source, departing), (consultation, operator, active)):
        prepared = await prepare_participant_connection(session, left, right)
        prepared.commit()
        await prepared.complete()
        relays.append(prepared.relay)
    if duplicate:
        participant(consultation, "browser:duplicate", "callee", "browser")
    return SimpleNamespace(registry=registry, directory=directory, factory=factory,
        original=original, consultation=consultation, source=source, departing=departing,
        operator=operator, historic=historic, active=active, relays=tuple(relays))


def assert_memberships_retained(context, original_legs, consultation_legs):
    original, consultation = context.original, context.consultation
    assert original.legs == original_legs and consultation.legs == consultation_legs
    assert original.live and consultation.live
    assert context.registry.control_session("C1") is original
    assert context.registry.control_session("C2") is consultation
    assert context.active.session is consultation
    assert not original.retired_signaling_ids and not original.absorbed_call_ids
    assert not consultation.absorbed_into_call_id
    assert context.directory.require("browser").active_call_id == "C2"
    for session, relay in zip((original, consultation), context.relays, strict=True):
        assert context.registry.resource_for(session.call_id, "relay") is relay
        assert relay.stops == 0
        assert all(attachment.current for attachment in relay.media_connection.attachments)


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["closed", "closing", "sip_backed"])
async def test_browser_replacement_selects_live_participant_after_history(history):
    context = await conversations(history=history)
    original_legs, consultation_legs = dict(context.original.legs), dict(context.consultation.legs)
    prepared = None
    try:
        destination = select_participant(context.consultation, peer_of=context.operator.leg_id)
        assert destination is context.active.leg
        assert select_participant(context.consultation, endpoint_id="browser") is destination
        prepared = PreparedTransferConnection(context.original,
            context.source, destination.driver, authorize=lambda: True)
        await prepared.prepare()
        assert prepared.destination_driver is context.active
        assert len(context.factory.prepared) == 3
        assert_memberships_retained(context, original_legs, consultation_legs)
        context.source.port.dispatch(b"retained audio during preparation", None)
        context.operator.port.dispatch(b"consultation audio during preparation", None)
        assert context.relays[0].received == [b"retained audio during preparation"]
        assert context.relays[1].received == [b"consultation audio during preparation"]
        assert prepared.prepared.relay.received == []
        await prepared.rollback()
        assert context.factory.prepared[-1].rollbacks == 1
        assert_memberships_retained(context, original_legs, consultation_legs)
        prepared = None
    finally:
        if prepared is not None:
            await prepared.rollback()
        await context.registry.shutdown()


@pytest.mark.asyncio
async def test_browser_replacement_rejects_ambiguous_live_participants_before_preparation():
    context = await conversations(duplicate=True)
    original_legs, consultation_legs = dict(context.original.legs), dict(context.consultation.legs)
    notifications = []
    unsubscribe = context.registry.subscribe_state(notifications.append)
    try:
        with pytest.raises(RuntimeError, match="no unique selected participation"):
            await attended_transfer(context.original, context.departing.leg,
                context.consultation, consultation_operator=context.operator.leg, authorize=lambda: True)
        assert len(context.factory.prepared) == 2, "Ambiguity must fail before media preparation"
        assert not notifications
        assert_memberships_retained(context, original_legs, consultation_legs)
    finally:
        unsubscribe()
        await context.registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["closing", "closed"])
async def test_prepared_replacement_rejects_destination_retirement_without_moving_calls(phase):
    context = await conversations()
    original_legs, consultation_legs = dict(context.original.legs), dict(context.consultation.legs)
    controls = context.original.control, context.consultation.control
    prepared = PreparedTransferConnection(context.original,
        context.source, context.active, authorize=lambda: True)
    try:
        await prepared.prepare()
        prepared.validate()
        context.active.leg.observe("cancelled", LegPhase(phase))
        for action in (prepared.validate, prepared.commit):
            with pytest.raises(RuntimeError, match="participation has ended or moved"):
                action()
        assert (context.original.control, context.consultation.control) == controls
        assert_memberships_retained(context, original_legs, consultation_legs)
        await prepared.rollback()
        assert context.factory.prepared[-1].rollbacks == 1
        assert_memberships_retained(context, original_legs, consultation_legs)
        assert context.original.legs[context.source.leg_id] is context.source.leg
        assert context.consultation.legs[context.active.leg_id] is context.active.leg
    finally:
        await context.registry.shutdown()


@pytest.mark.asyncio
async def test_consultation_cannot_move_a_new_claim_for_the_same_browser():
    context = await conversations()
    registry = context.registry
    original, consultation = context.original, context.consultation
    prepared = PreparedTransferConnection(original, context.source, context.active)
    try:
        await prepared.prepare()
        predecessor = registry.endpoint_claim_receipt(consultation.call_id, "browser")
        assert predecessor is not None
        assert registry.claim_endpoint(consultation.call_id, "browser", role=predecessor.role)
        successor = registry.endpoint_claim_receipt(consultation.call_id, "browser")
        assert successor is not None and successor is not predecessor

        with pytest.raises(RuntimeError, match="account admission changed"):
            prepared.commit()
        assert successor.current
        assert registry.endpoint_claim_receipt(original.call_id, "browser") is None
        assert context.active.session is consultation
        assert not consultation.absorbed_into_call_id
        for session, relay in zip((original, consultation), context.relays, strict=True):
            assert registry.resource_for(session.call_id, "relay") is relay
            assert all(item.current for item in relay.media_connection.attachments)
    finally:
        await prepared.rollback()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_transfer_preserves_a_new_unrelated_claim_on_the_retained_call():
    context = await conversations()
    registry = context.registry
    original = context.original
    prepared = PreparedTransferConnection(original, context.source, context.active)
    try:
        await prepared.prepare()
        context.directory.register(PhoneEndpoint("other", "Other", kind="sip_account"))
        assert registry.claim_endpoint(original.call_id, "other", role="destination")
        other = registry.endpoint_claim_receipt(original.call_id, "other")
        assert other is not None
        prepared.commit()
        outcome = await prepared.complete()
        assert outcome.accepted and outcome.receipt.current
        assert registry.endpoint_claim_receipt(original.call_id, "other") is other
        assert other.current and context.directory.require("other").active_call_id == original.call_id
    finally:
        await prepared.rollback()
        await registry.shutdown()
