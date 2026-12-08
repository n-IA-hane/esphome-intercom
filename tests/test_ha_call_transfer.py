"""Transfer targets use the real Plan, with HA translation only at its edge.

The former tests expected REFER to the local listener for applications. Those
routes now execute a registered entry on the retained participation; these
checks retain precedence, authority, identity and public result invariants.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core.sip_transfer import SipReplaces
from custom_components.voip_stack.drivers.sip import transfer as sip_transfer
from custom_components.voip_stack.ha.services import transfer as ha_transfer
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.session import CallLeg
from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
from custom_components.voip_stack.pbx.transfer import TransferOutcome
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy, PhoneDestination
from custom_components.voip_stack.pbx.plan.plan import ApplicationDisposition, ApplicationRequest, ApplicationResult, StepKind
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.routing import RouteAction
from .plan_test_inputs import plan_runtime, resolve_target, close_plan
from .support.reference_driver import PortDriver

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("policy_kind", [None, "contact", "voicemail"])
async def test_offline_transfer_applies_the_same_logical_fallback_before_offering(hass, policy_kind):
    policy = PhonePolicy(unavailable=PhoneDestination(policy_kind,
        "offline" if policy_kind == "voicemail" else "desk")) if policy_kind else PhonePolicy()
    lab = plan_runtime(hass)
    offline = PhoneEndpoint("offline", "Offline target", EndpointKind.SIP_ACCOUNT,
        username="offline_user", extension="450", policy=policy)
    lab.runtime.endpoints.register(offline)
    if policy_kind == "voicemail":
        from homeassistant.config_entries import ConfigSubentry
        hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(subentry_type="phone",
            title=offline.name, unique_id="phone:offline", data={"kind": "sip_account",
                "username": offline.username, "name": offline.name, "voicemail": {"enabled": True}}))
    lab.runtime.directory.replace([
        RosterEntry("offline_user", name="Offline target", extension="450",
            metadata={"endpoint_id": "offline", "endpoint_kind": "sip_account"}),
        RosterEntry("desk", address="192.0.2.30", port=5070),
    ])
    before = lab.runtime.directory.snapshot(), offline.policy
    lot = lab.runtime.services.get("parking")
    assert lot is not None
    target, result = resolve_target(lab, "Offline target")
    if policy_kind is None:
        assert result.disposition is ApplicationDisposition.REFUSED
        assert result.cause is TerminalReason.UNAVAILABLE
    elif policy_kind == "contact":
        assert result.step.kind is StepKind.DIAL
        assert result.step.decision.target == "desk"
        assert result.step.decision.sip_uri.startswith("sip:desk@192.0.2.30:5070")
    else:
        assert result.step.kind is StepKind.APPLICATION
        assert result.step.application == "voicemail"
        assert result.step.decision.entry.metadata["mailbox_mode"] == "deposit"
    assert (lab.runtime.directory.snapshot(), offline.policy) == before
    assert lab.runtime.services.get("parking") is lot and not lot.calls and not lab.calls.sessions
    await close_plan(lab)


@pytest.mark.parametrize("destination,access,slots", [
    ("700", "700", ["701"]), ("park.701", "700", ["701"]),
    ("810", "810", ["811"]), ("park.811", "810", ["811"]),
])
async def test_transfer_builtin_addresses_are_plan_steps_without_a_listener_roundtrip(hass, destination, access, slots):
    lab = plan_runtime(hass)
    lot = lab.runtime.services.get("parking")
    assert lot is not None
    hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data,
        "parking": {**lab.entry.data["parking"], "access": access, "slots": slots}})
    _target, resolved = resolve_target(lab, destination)
    assert resolved.step.kind in {StepKind.APPLICATION, StepKind.PICKUP}
    assert resolved.step.decision.action is RouteAction.PARKING
    assert not resolved.step.decision.sip_uri
    assert lab.runtime.services.get("parking") is lot and not lot.calls and not lab.calls.sessions
    await close_plan(lab)


@pytest.mark.parametrize("invalid", ["disabled", "unavailable", "mislinked", "missing"])
async def test_transfer_never_overrides_an_invalid_or_disabled_account(hass, invalid):
    lab = plan_runtime(hass)
    endpoint = PhoneEndpoint("offline", "Offline", EndpointKind.SIP_ACCOUNT,
        username="offline_user", extension="450",
        availability="unavailable" if invalid == "unavailable" else "offline")
    if invalid != "missing":
        lab.runtime.endpoints.register(endpoint)
    lab.runtime.directory.replace([RosterEntry("offline_user", name="Offline", extension="450",
        enabled=invalid != "disabled", metadata={"endpoint_kind": "sip_account",
            "endpoint_id": "wrong-link" if invalid == "mislinked" else "offline"})])
    _target, result = resolve_target(lab, "Offline")
    if hasattr(result, "step"):
        assert result.step.kind is StepKind.REFUSE
    else:
        assert result.disposition is ApplicationDisposition.REFUSED
    assert not lab.calls.sessions
    await close_plan(lab)


async def test_ambiguous_extension_and_explicit_secure_uri_keep_distinct_admission(hass):
    lab = plan_runtime(hass, [RosterEntry("first", extension="450"), RosterEntry("second", extension="450")])
    _, ambiguous = resolve_target(lab, "450")
    assert ambiguous.step.kind is StepKind.REFUSE
    session = lab.calls.upsert("ambiguity", state="in_call")
    result = await lab.plan.execute(ambiguous, ApplicationRequest(session, None, ambiguous.step.decision))
    assert result.cause is TerminalReason.AMBIGUOUS_DESTINATION
    explicit = "sips:park.701@explicit.example:5061;transport=tls"
    _, resolved = resolve_target(lab, explicit)
    assert resolved.step.kind is StepKind.DIAL and resolved.step.decision.sip_uri == explicit
    with pytest.raises(PlanAdmissionError) as malformed:
        resolve_target(lab, "sip:bad@")
    assert malformed.value.cause is TerminalReason.INVALID_INPUT
    await close_plan(lab)


@pytest.mark.parametrize("kind,identity,extension", [
    ("queue", "queue:help-desk", ""), ("queue", "queue:help-desk", "701"),
    ("paging", "paging:all-rooms", ""), ("paging", "paging:all-rooms", "702"),
    ("ring", "Family Ring", ""), ("ring", "Family Ring", "703"),
    ("automation", "Wakeup-Caller", ""), ("automation", "Wakeup-Caller", "666"),
])
async def test_local_service_plan_entry_retains_authority_and_avoids_sip_loopback(hass, kind, identity, extension):
    captured = []
    async def start(request):
        captured.append(request)
        return ApplicationResult.refused(TerminalReason.BUSY, "controlled_application_refusal")
    metadata = {"group_type": "ring", "members": ["desk"]} if kind == "ring" else {"virtual_endpoint": kind}
    lab = plan_runtime(hass, [RosterEntry(identity, extension=extension, metadata=metadata)],
        applications={kind: start}, blocked=True)
    destination = extension or identity
    _, resolved = resolve_target(lab, destination)
    assert resolved.origin is lab.origin and resolved.permissions is lab.permissions
    assert not resolved.step.decision.sip_uri
    session = lab.calls.upsert("retained", state="in_call")
    session.set_routing(origin=lab.origin, permissions=lab.permissions)
    leg = CallLeg(leg_id="source", kind=LegKind.SIP, role="caller")
    driver = leg.bind_driver(PortDriver(lab.calls, session, leg))
    session.add_leg(leg)
    lab.calls.observe_leg(session.call_id, leg.leg_id, kind=LegKind.SIP, role="caller", state="in_call")
    lab.calls.attach_leg_media(session.call_id, leg.leg_id, "audio", driver.port)
    before = (session.control, session.phase, session.routing_origin, session.routing_permissions, dict(session.legs))
    if kind == "ring":
        assert resolved.step.kind is StepKind.DIAL
    else:
        assert resolved.step.kind is StepKind.APPLICATION and resolved.step.application == kind
        # Only the external application's boundary is controlled. Resolution,
        # admission, executor and operation ownership are real production code.
        result = await lab.plan.execute(resolved,
            ApplicationRequest(session, None, resolved.step.decision, source_driver=driver))
        assert result.cause is TerminalReason.BUSY and len(captured) == 1
        assert captured[0].session is session and captured[0].operation is not None
        assert captured[0].source_driver is driver
    assert driver.indications == ([] if kind == "ring" else ["ringing"])
    assert session.legs[leg.leg_id] is leg and leg.driver is driver
    assert (session.control, session.phase, session.routing_origin, session.routing_permissions, dict(session.legs)) == before
    assert lab.calls.sessions == {session.call_id: session}
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    await close_plan(lab)
    assert driver.port.closed and driver.port.closes == 1
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.parametrize("destination", ["Room speaker", "321"])
async def test_directory_route_does_not_depend_on_sensor_projection_or_current_peer(hass, destination):
    class UnreadableProjection:
        @property
        def extra_state_attributes(self):
            raise AssertionError("A display sensor cannot own routing")
    lab = plan_runtime(hass, [RosterEntry("room-speaker", name="Room speaker", address="192.0.2.30",
        port=5070, extension="321", metadata={"sip_transport": "udp"})])
    lab.runtime.services.attach("phonebook_sensor", UnreadableProjection())
    _, resolved = resolve_target(lab, destination)
    assert resolved.step.decision.sip_uri == "sip:room-speaker@192.0.2.30:5070;transport=udp"
    await close_plan(lab)


@pytest.mark.parametrize("kind", ["esphome", "sip_account", "browser"])
async def test_named_account_preserves_logical_identity_and_explicit_uri_stays_explicit(hass, kind):
    endpoint = PhoneEndpoint("logical-desk", "Logical desk", EndpointKind(kind),
        username="physical-user", extension="223", availability="available")
    lab = plan_runtime(hass, [RosterEntry("physical-user", name="Logical desk", extension="223",
        sip_uri="sip:physical-user@127.0.0.2:5080;transport=tcp",
        metadata={"endpoint_id": endpoint.endpoint_id, "endpoint_kind": kind, "registered": True})])
    lab.runtime.endpoints.register(endpoint)
    _, selected = resolve_target(lab, "Logical desk")
    assert selected.step.decision.entry.metadata["endpoint_id"] == endpoint.endpoint_id
    assert selected.step.decision.target == endpoint.username
    explicit = "sip:explicit-contact@127.0.0.2:5080;transport=tcp"
    _, direct = resolve_target(lab, explicit)
    assert direct.step.decision.sip_uri == explicit and direct.step.decision.entry is None
    await close_plan(lab)


@pytest.mark.parametrize("accepted", [False, True])
async def test_transfer_service_translates_outcome_and_preserves_retained_call(monkeypatch, accepted):
    from custom_components.voip_stack.ha.services import service_handlers as integration
    from custom_components.voip_stack.ha.sip import endpoint_termination
    session = SimpleNamespace(call_id="retained", generation=7)
    registry = SimpleNamespace(absorbed_into_call_id=lambda _: "", control_session=lambda _: session,
        is_generation_current=lambda *_: True)
    phone = SimpleNamespace(endpoint_id="operator", name="Operator")
    runtime = SimpleNamespace(phones=SimpleNamespace(resolve_source=AsyncMock(return_value=phone)))
    monkeypatch.setattr(integration, "_runtime_data", lambda _: runtime)
    monkeypatch.setattr(integration, "_call_registry", lambda _: registry)
    outcome = TransferOutcome(accepted, TerminalReason.FORWARDED if accepted else TerminalReason.FORBIDDEN)
    operation = AsyncMock(return_value=outcome)
    monkeypatch.setattr(ha_transfer, "async_transfer_call", operation)
    terminate = AsyncMock()
    monkeypatch.setattr(endpoint_termination, "EndpointTerminationHandler",
        lambda _: SimpleNamespace(terminate_reason=terminate))
    result = await integration._handle_sip_transfer_service(SimpleNamespace(hass=object(),
        data={"call_id": "retained", "destination": "Reception"}))
    assert result["success"] is accepted and result["status"] == (200 if accepted else 403)
    assert operation.await_args.args[1] == ha_transfer.CallTransferRequest("retained", "Reception", endpoint_id="operator")
    terminate.assert_not_awaited()


async def test_local_consultation_requires_exact_dialog_tags_and_preserves_gruu(hass):
    from custom_components.voip_stack.drivers.sip import calls as sip_calls
    from custom_components.voip_stack.drivers.sip.replaces import ReplacementRejected
    from .test_trunk_transfer_access import established_client
    lab = plan_runtime(hass)
    client = established_client("consult", "desk", "sip:desk@pbx.example;gr=instance-a")
    session = lab.calls.upsert("consult", state="in_call")
    sip_calls.attach_sip_client(lab.calls, session.call_id, "consult", client, role="callee", state="in_call")
    accepted_dialog = client.dialog
    assert accepted_dialog.remote_target_uri == "sip:desk@pbx.example;gr=instance-a"
    exact = SipReplaces("consult", to_tag=client.dialog_ids.local_tag, from_tag=client.dialog_ids.remote_tag)
    assert sip_transfer.consultation_for_replaces(lab.runtime.sip, (), exact) is session
    with pytest.raises(ReplacementRejected):
        sip_transfer.consultation_for_replaces(lab.runtime.sip, (),
            SipReplaces("consult", to_tag="stale", from_tag=client.dialog_ids.remote_tag))
    assert session.live and client.dialog is accepted_dialog
    assert client.dialog.remote_target_uri == "sip:desk@pbx.example;gr=instance-a"
    client.refer.assert_not_awaited()
    await close_plan(lab)
