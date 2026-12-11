"""Transfer admission keeps origin in Plan; only remote Replaces delegates it.

Ordinary blind transfer resolves locally. Unknown remote Replaces must still
refuse a REFER that could make the peer lose the original permission context.
"""

from custom_components.voip_stack.ha.directory.directory_runtime import routing_snapshot
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.core import sdp
from custom_components.voip_stack.core.audio_format import HA_SIP_PCM_FORMATS
from custom_components.voip_stack.core.sip_transfer import SipReferTarget, SipReplaces, SipTransferResult
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.drivers.sip.transfer import dialed_target, external_transfer_denied
from custom_components.voip_stack.ha.sip import transfer as sip_transfer
from custom_components.voip_stack.ha.services import transfer as ha_transfer
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
from custom_components.voip_stack.pbx.call.origin import CallPermissions
from custom_components.voip_stack.pbx.plan.plan import StepKind
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDialog
from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
from custom_components.voip_stack.ha.composition.driver_composition import compose_sip_leg_ports
from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver
from .plan_test_inputs import plan_runtime, resolve_target, close_plan

pytestmark = pytest.mark.ha


def established_client(call_id, user, remote_uri):
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    client = SipCallClient(local_ip="192.0.2.1", local_name="PBX", local_sip_port=5060,
        local_rtp_port=41000, call_id=call_id)
    client.dialog_ids.remote_tag = f"remote-{user}"
    client.dialog = SipDialog(target=user, remote_host="192.0.2.20", remote_sip_port=5060,
        remote_rtp_host="192.0.2.20", remote_rtp_port=42000, local_rtp_port=41000,
        call_id=call_id, remote_tag=client.dialog_ids.remote_tag,
        local_uri="sip:PBX@192.0.2.1:5060", remote_uri=remote_uri, remote_target_uri=remote_uri,
        send_format=fmt, recv_format=fmt)
    client.refer = AsyncMock(return_value=SipTransferResult(True, 200, "completed"))
    # No transport has been started. The real owner's teardown still runs;
    # this protocol boundary has no socket on which a BYE could be delivered.
    client.terminate = AsyncMock()
    return client


def dialog_runtime(hass, *, blocked=True, remote="sip:desk@192.0.2.20", entries=(),
                   call_id="call", wire_id=""):
    lab = plan_runtime(hass, entries, blocked=blocked)
    session = lab.calls.upsert(call_id, state="in_call", source_endpoint_id="restricted")
    session.set_routing(permissions=CallPermissions(("restricted",)))
    clients = []
    for identity, role, user, uri in ((wire_id or call_id, "caller", "operator", "sip:operator@192.0.2.30"),
            (f"{call_id}-retained", "callee", "retained", remote)):
        client = established_client(identity, user, uri)
        clients.append(client)
        sip_calls.attach_sip_client(lab.calls, call_id, identity, client, role=role, state="in_call")
        leg = sip_calls.client_leg_for(lab.calls, client)
        if leg.driver is None:
            leg.bind_driver(SipLegDriver(compose_sip_leg_ports(hass), lab.calls, session, leg,
                local_ip=lambda: "192.0.2.1", incoming_invite=lambda _: None))
    async def unexpected_invite(_invite):
        raise AssertionError("A local Plan must not manufacture a SIP loopback")

    listener = SipEndpointManager(
        host="192.0.2.1",
        port=5060,
        local_ip="192.0.2.1",
        local_rtp_port=41000,
        supported_formats=list(HA_SIP_PCM_FORMATS),
        on_invite=unexpected_invite,
    )
    lab.runtime.services.attach("udp_listener", listener, closer=listener.stop)
    lab.session, lab.operator, lab.retained = session, *clients
    return lab


def remote_replaces(uri):
    return SipReferTarget(uri, SipReplaces("remote-consultation", to_tag="remote-to", from_tag="remote-from"))


@pytest.mark.parametrize("kind", ["queue", "paging"])
@pytest.mark.parametrize("explicit_uri", [False, True])
async def test_remote_replaces_cannot_delegate_local_application_without_origin(hass, kind, explicit_uri):
    identity = f"{kind}:local"
    lab = dialog_runtime(hass, entries=[RosterEntry(identity, name="Application", metadata={"virtual_endpoint": kind})])
    # A true remote Replaces is the only branch that sends another REFER.
    target = remote_replaces(f"sip:{identity}@192.0.2.1:5060")
    result = await sip_transfer.async_transfer_target(lab.runtime, lab.operator.dialog_ids.call_id,
        target, source_client=lab.operator, directory_reader=routing_snapshot)
    assert result.status == 403 and not result.accepted
    lab.operator.refer.assert_not_awaited()
    lab.retained.refer.assert_not_awaited()
    # Locally executed Plan keeps the same restriction and can enter the app.
    destination = target.uri if explicit_uri else "Application"
    dialed = dialed_target(sip_transfer.transfer_ports(lab.runtime).listener_address, destination) if explicit_uri else destination
    _, admitted = resolve_target(lab, dialed)
    assert admitted.step.kind is StepKind.APPLICATION and admitted.permissions == lab.session.routing_permissions
    await close_plan(lab)


@pytest.mark.parametrize("kind", ["queue", "paging", "ring"])
async def test_disabled_local_target_is_a_refused_plan_step_before_any_offer(hass, kind):
    metadata = {"group_type": "ring"} if kind == "ring" else {"virtual_endpoint": kind}
    lab = plan_runtime(hass, [RosterEntry("disabled", name="Disabled", enabled=False, metadata=metadata)])
    _, result = resolve_target(lab, "Disabled")
    assert result.step.kind is StepKind.REFUSE
    assert not lab.calls.sessions
    await close_plan(lab)


@pytest.mark.parametrize("incoming", [False, True])
@pytest.mark.parametrize("target,blocked,denied", [
    ("sip:441234567890@provider.example", True, True),
    ("sip:441234567890@provider.example", False, False),
    ("sip:desk@192.0.2.20", True, False),
    ("sip:441234567890@192.0.2.1", True, True),
])
async def test_delegated_refer_checks_canonical_access_before_wire(hass, incoming, target, blocked, denied):
    lab = dialog_runtime(hass, blocked=blocked)
    selected = remote_replaces(target)
    if incoming:
        result = await sip_transfer.async_transfer_target(lab.runtime,
            lab.operator.dialog_ids.call_id, selected, source_client=lab.operator, directory_reader=routing_snapshot)
        assert result.accepted is not denied and result.status == (403 if denied else 200)
        assert lab.retained.refer.await_count == int(not denied)
    else:
        denied_at_boundary = external_transfer_denied(sip_transfer.transfer_ports(lab.runtime), lab.session.call_id,
            selected, lab.retained.dialog.remote_uri, lab.retained.dialog.local_uri)
        assert denied_at_boundary is denied
        lab.retained.refer.assert_not_awaited()
    lab.operator.refer.assert_not_awaited()
    assert lab.session.live
    await close_plan(lab)


@pytest.mark.parametrize("target,denied", [
    ("sip:unknown@other-provider.example", True),
    ("sip:desk@192.0.2.20", False),
    ("sip:101@192.0.2.1", False),
])
async def test_remote_trunk_replaces_requires_known_internal_destination(hass, target, denied):
    lab = dialog_runtime(hass, remote="sip:caller@provider.example", entries=[
        RosterEntry("desk", extension="101", sip_uri="sip:desk@192.0.2.20")])
    result = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
        remote_replaces(target), source_client=lab.operator, directory_reader=routing_snapshot)
    assert result.accepted is not denied
    assert lab.retained.refer.await_count == int(not denied)
    await close_plan(lab)


async def test_remote_replaces_rechecks_permission_for_each_command(hass):
    lab = dialog_runtime(hass)
    target = remote_replaces("sip:441234567890@provider.example")
    refused = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
        target, source_client=lab.operator, directory_reader=routing_snapshot)
    assert refused.status == 403
    lab.retained.refer.assert_not_awaited()
    lab.runtime.transport_config["external_call_blocked_endpoints"] = []
    accepted = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
        target, source_client=lab.operator, directory_reader=routing_snapshot)
    assert accepted.accepted
    lab.retained.refer.assert_awaited_once_with(target)
    await close_plan(lab)


@pytest.mark.parametrize("blocked", [False, True])
async def test_live_wire_resolves_the_canonical_permission_without_new_call(hass, blocked):
    lab = dialog_runtime(hass, blocked=blocked, call_id="C1", wire_id="surviving-wire")
    assert lab.calls.get_session("surviving-wire") is None
    session = lab.calls.control_session("surviving-wire")
    assert session is lab.session
    selected = DestinationSelection("sip:441234567890@provider.example")
    if blocked:
        with pytest.raises(PlanAdmissionError) as caught:
            lab.plan.resolve(session.routing_origin, session.routing_permissions, selected, selected.destination)
        assert caught.value.cause is TerminalReason.FORBIDDEN
    else:
        execution = lab.plan.resolve(session.routing_origin, session.routing_permissions, selected, selected.destination)
        assert execution.step.kind is StepKind.DIAL
    assert lab.calls.sessions == {"C1": session} and session.live
    lab.operator.refer.assert_not_awaited()
    lab.retained.refer.assert_not_awaited()
    await close_plan(lab)


async def test_absorbed_consultation_is_not_a_command_alias_for_the_retained_call(hass):
    lab = dialog_runtime(hass, blocked=False, call_id="C2")
    consultation = lab.session
    retained = lab.calls.upsert("C1", state="in_call")
    leg = sip_calls.client_leg_for(lab.calls, lab.retained)
    with SessionHandoff(lab.calls, retained, consultation):
        lab.calls.move_participation(consultation, retained, leg)
        leg.driver.reparent(retained)
        retained.absorb_consultation(consultation)
    assert lab.calls.absorbed_into_call_id("C2") == "C1"
    assert lab.calls.control_session("C2") is None
    outcome = await ha_transfer.async_transfer_call(lab.runtime,
        ha_transfer.CallTransferRequest("C2", "sip:441234567890@provider.example"), hass=hass)
    assert not outcome.accepted and outcome.cause is TerminalReason.NOT_FOUND
    assert retained.live and retained.legs[leg.leg_id] is leg and not leg.closed
    lab.retained.refer.assert_not_awaited()
    await close_plan(lab)


async def test_resolved_trunk_address_cannot_bypass_remote_replaces_permission(hass):
    lab = dialog_runtime(hass)
    lab.runtime.services.get("trunk").active_registrar_target = ("198.51.100.7", 5060)
    result = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
        remote_replaces("sip:441234567890@198.51.100.7"), source_client=lab.operator, directory_reader=routing_snapshot)
    assert result.status == 403
    lab.retained.refer.assert_not_awaited()
    await close_plan(lab)


async def test_local_contact_alias_cannot_hide_a_trunk_uri(hass):
    lab = dialog_runtime(hass, entries=[RosterEntry("outside", sip_uri="sip:441234567890@provider.example")])
    result = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
        remote_replaces("sip:outside@192.0.2.1"), source_client=lab.operator, directory_reader=routing_snapshot)
    assert result.status == 403
    lab.retained.refer.assert_not_awaited()
    with pytest.raises(PlanAdmissionError) as caught:
        resolve_target(lab, "outside")
    assert caught.value.cause is TerminalReason.FORBIDDEN
    await close_plan(lab)


@pytest.mark.parametrize("metadata", [
    {"group_type": "ring", "members": ["External"]},
    {"group_type": "conference", "members": ["External"]},
    {"virtual_endpoint": "automation"},
])
@pytest.mark.parametrize("blocked", [True, False])
async def test_delegated_refer_cannot_launder_origin_through_local_plan(hass, metadata, blocked):
    lab = dialog_runtime(hass, blocked=blocked, entries=[
        RosterEntry("Indirect", metadata=metadata), RosterEntry("External", number="441234567890")])
    target = remote_replaces("sip:Indirect@192.0.2.1")
    result = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
        target, source_client=lab.operator, directory_reader=routing_snapshot)
    assert result.accepted is not blocked
    assert lab.retained.refer.await_count == int(not blocked)
    if blocked:
        assert result.status == 403
    await close_plan(lab)


async def test_remote_replaces_preserves_the_explicit_gruu_and_dialog_tags(hass):
    lab = dialog_runtime(hass, blocked=False)
    target = remote_replaces("sips:desk@pbx.example:5061;transport=tls;gr=instance-a")
    result = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
        target, source_client=lab.operator, directory_reader=routing_snapshot)
    assert result.accepted
    lab.retained.refer.assert_awaited_once_with(target)
    assert lab.retained.refer.await_args.args[0] is target
    assert target.replaces.call_id == "remote-consultation"
    await close_plan(lab)


@pytest.mark.parametrize("target,permitted", [
    ("sip:001234@provider.example", True), ("sip:1234@provider.example", False),
    ("sip:001234@192.0.2.1", True), ("sip:outside@192.0.2.1", True),
    ("sip:alias@192.0.2.1", False), ("sip:0012345@provider.example", False),
    ("sip:trunk.home.991234@192.0.2.1", False),
])
async def test_refer_and_plan_match_only_resolved_trunk_numbers(hass, target, permitted):
    lab = dialog_runtime(hass, entries=[RosterEntry("outside", sip_uri="sip:001234@provider.example"),
                                       RosterEntry("alias", number="991234")])
    lab.runtime.trunk_config["trunk_allowed_ips"] = ["127.0.0.1/32"]
    lab.runtime.transport_config["external_call_allowed_numbers"] = {"restricted": ["001234"]}
    try:
        result = await sip_transfer.async_transfer_target(lab.runtime, lab.session.call_id,
            remote_replaces(target), source_client=lab.operator, directory_reader=routing_snapshot)
        assert result.accepted is permitted
        assert lab.retained.refer.await_count == int(permitted)
        if not permitted:
            assert result.status == 403
        resolve_target(lab, "outside")
        with pytest.raises(PlanAdmissionError) as caught:
            resolve_target(lab, "alias")
        assert caught.value.cause is TerminalReason.FORBIDDEN
    finally:
        await close_plan(lab)
