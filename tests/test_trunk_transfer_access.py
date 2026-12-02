"""External-call access is enforced before sending or relaying SIP REFER."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import json

import pytest

from custom_components.voip_stack import call_transfer
from custom_components.voip_stack.contact_config import materialize_contact_timeout
from custom_components.voip_stack.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
from custom_components.voip_stack.roster import parse_roster_json
from custom_components.voip_stack.core.sip_transfer import SipReferTarget
from custom_components.voip_stack.sip_client import SipCallClient, SipTransferResult

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("kind", ["queue", "paging"])
@pytest.mark.parametrize("explicit_uri", [False, True])
async def test_restricted_source_cannot_delegate_local_application_without_its_origin(kind, explicit_uri):
    from custom_components.voip_stack.core.sip import SipUri

    identity = f"{kind}:local"
    runtime, client = _runtime(entries=[{"id": identity, "name": "Application",
        "metadata": {"virtual_endpoint": kind}}])
    runtime.transport_config.update(advertise_host="192.0.2.1", sip_port=5060)
    destination = str(SipUri(identity, "192.0.2.1", 5060)) if explicit_uri else "Application"
    result = await call_transfer.async_transfer_call(runtime, call_transfer.CallTransferRequest("call", destination))
    assert not result.accepted and result.status == 403 and result.state == "external_calls_disabled"
    client.refer.assert_not_awaited()


@pytest.mark.parametrize("kind", ["queue", "paging", "ring"])
async def test_disabled_local_transfer_target_is_rejected_before_refer(kind):
    from custom_components.voip_stack.core import sip

    metadata = {"group_type": "ring"} if kind == "ring" else {"virtual_endpoint": kind}
    runtime, client = _runtime(blocked=False, entries=[{"id": "disabled", "name": "Disabled",
        "enabled": False, "metadata": metadata}])
    runtime.transport_config.update(advertise_host="192.0.2.1", sip_port=5060)
    with pytest.raises(sip.SipError, match="unavailable or disabled"):
        await call_transfer.async_transfer_call(runtime, call_transfer.CallTransferRequest("call", "Disabled"))
    client.refer.assert_not_awaited()


def _runtime(*, blocked=True, remote="sip:desk@192.0.2.20", entries=None,
             call_id="call", wire_id="", inbound=False):
    client = Mock(spec=SipCallClient)
    client.dialog = SimpleNamespace(
        local_uri="sip:HA@192.0.2.1:5060", remote_uri=remote
    )
    client.refer = AsyncMock(return_value=SipTransferResult(True, 200, "completed"))
    calls = SipEndpointRuntime(allow_dark_sessions=True)
    session = calls.upsert(call_id, state="in_call", owner="bridge", source_endpoint_id="sip:restricted")
    leg = calls.add_leg(session.call_id, wire_id or session.call_id,
                        role="caller" if inbound else "callee", state="in_call")
    if not inbound:
        leg.dialog = client
    runtime = SimpleNamespace(
        transport_config={
            "external_call_blocked_endpoints": ["sip:restricted"] if blocked else [],
        },
        trunk_config={"trunk_server": "provider.example", "trunk_port": 5060},
        trunk_configs={}, default_trunk_id="",
        sip=calls,
        endpoints=SimpleNamespace(resolve=lambda _value: None),
        directory=PhoneDirectory(parse_roster_json(json.dumps([
            materialize_contact_timeout(entry, 30) for entry in entries or []
        ]))),
    )
    return runtime, client


def _inbound_runtime(*, blocked=True, call_id="inbound"):
    """Use the unstarted PBX owner for incoming dialog identity and policy."""
    runtime, client = _runtime(blocked=blocked, call_id=call_id, inbound=True)
    return runtime, client, runtime.sip.get_session(call_id)


@pytest.mark.parametrize("blocked", [False, True])
async def test_public_transfer_through_live_wire_preserves_canonical_permissions(blocked):
    runtime, client = _runtime(blocked=blocked, call_id="C1", wire_id="surviving-wire")
    calls = runtime.sip
    session = calls.get_session("C1")
    try:
        assert calls.get_session("surviving-wire") is None
        assert calls.control_session("surviving-wire") is session
        result = await call_transfer.async_transfer_call(runtime,
            call_transfer.CallTransferRequest("surviving-wire", "sip:441234567890@provider.example"),
            hass=object())
        assert result.accepted is not blocked
        assert result.status == (403 if blocked else 200)
        if blocked:
            assert result.state == "external_calls_disabled"
            client.refer.assert_not_awaited()
        else:
            client.refer.assert_awaited_once_with(SipReferTarget("sip:441234567890@provider.example"))
        assert calls.control_session("surviving-wire") is session and session.live
    finally:
        await calls.shutdown()


async def test_absorbed_consultation_cannot_send_refer_through_its_retained_wire():
    from custom_components.voip_stack.endpoint_session import SessionHandoff

    runtime, client = _runtime(blocked=False, call_id="C2")
    calls = runtime.sip
    consultation = calls.get_session("C2")
    original = calls.upsert("C1", state="in_call", owner="bridge")
    leg = consultation.legs["C2"]
    with SessionHandoff(calls, original, consultation):
        calls.remove_leg(consultation.call_id, leg.leg_id)
        original.add_leg(leg)
        calls.add_leg(original.call_id, leg.leg_id, role="callee", state="in_call")
        original.absorb_consultation(consultation)
    try:
        assert calls.resolve_session_id("C2") == original.call_id
        assert calls.control_session("C2") is None
        result = await call_transfer.async_transfer_call(runtime,
            call_transfer.CallTransferRequest("C2", "sip:441234567890@provider.example"),
            hass=object())
        assert not result.accepted and result.status == 481 and result.state == "call_not_found"
        client.refer.assert_not_awaited()
        assert original.live and original.legs[leg.leg_id] is leg and not leg.closed
    finally:
        await calls.shutdown()


@pytest.mark.parametrize("incoming", [False, True])
@pytest.mark.parametrize(
    "target,blocked,denied",
    [
        ("sip:441234567890@provider.example", True, True),
        ("sip:441234567890@provider.example", False, False),
        ("sip:desk@192.0.2.20", True, False),
        ("sip:441234567890@192.0.2.1", True, True),
    ],
)
async def test_refer_enforces_access_before_sending(incoming, target, blocked, denied):
    runtime, client = _runtime(blocked=blocked)
    if incoming:
        result = await call_transfer.async_transfer_target(runtime, "call", SipReferTarget(target))
    else:
        result = await call_transfer.async_transfer_call(
            runtime, call_transfer.CallTransferRequest("call", target)
        )
    if denied:
        assert not result.accepted
        assert result.status == 403
        assert result.state == "external_calls_disabled"
        client.refer.assert_not_awaited()
    else:
        assert result.accepted
        client.refer.assert_awaited_once_with(SipReferTarget(target))


@pytest.mark.parametrize("target,denied", [
    ("sip:unknown@other-provider.example", True),
    ("sip:desk@192.0.2.20", False),
    ("sip:101@192.0.2.1", False),
])
async def test_trunk_refer_requires_known_internal_destination(target, denied):
    runtime, client = _runtime(
        remote="sip:caller@provider.example",
        entries=[{"id": "desk", "extension": "101", "sip_uri": "sip:desk@192.0.2.20"}],
    )
    result = await call_transfer.async_transfer_target(runtime, "call", SipReferTarget(target))
    assert result.accepted is not denied
    assert client.refer.await_count == (0 if denied else 1)


async def test_permission_is_read_again_for_later_transfer():
    runtime, client = _runtime()
    target = SipReferTarget("sip:441234567890@provider.example")
    denied = await call_transfer.async_transfer_target(runtime, "call", target)
    assert denied.status == 403
    client.refer.assert_not_awaited()
    runtime.transport_config["external_call_blocked_endpoints"] = []
    accepted = await call_transfer.async_transfer_target(runtime, "call", target)
    assert accepted.accepted
    client.refer.assert_awaited_once_with(target)


async def test_attended_transfer_to_trunk_keeps_both_dialogs_when_denied():
    runtime, source = _runtime()
    consultation = Mock(spec=SipCallClient)
    consultation.dialog = SimpleNamespace(remote_uri="sip:441234567890@provider.example", remote_target_uri="sip:441234567890@provider.example")
    consultation.dialog_ids = SimpleNamespace(
        call_id="consultation", remote_tag="remote", local_tag="local"
    )
    consultation.refer = AsyncMock()
    runtime.sip.upsert("consultation", state="in_call", owner="bridge")
    runtime.sip.add_leg("consultation", "consultation", role="callee", state="in_call").dialog = consultation
    result = await call_transfer.async_transfer_call(
        runtime, call_transfer.CallTransferRequest("call", "", "consultation")
    )
    assert result.status == 403
    source.refer.assert_not_awaited()
    consultation.refer.assert_not_awaited()
    assert source.dialog is not None
    assert consultation.dialog is not None


async def test_inbound_listener_does_not_send_forbidden_refer():
    runtime, client, session = _inbound_runtime(call_id="call")
    server = SimpleNamespace(
        remote_uri_for_call=lambda call_id: "sip:desk@192.0.2.20" if call_id == session.call_id else "",
        local_ip="192.0.2.1", local_sip_port=5060,
        async_refer=AsyncMock(),
    )
    runtime.sip.attach_component("udp_listener", server)
    try:
        result = await call_transfer.async_transfer_call(
            runtime, call_transfer.CallTransferRequest(session.call_id, "sip:441234567890@provider.example")
        )
        assert result.status == 403
        assert not result.accepted and result.state == "external_calls_disabled"
        server.async_refer.assert_not_awaited()
        client.refer.assert_not_awaited()
        assert session.live and list(runtime.sip.sessions.values()) == [session]
        assert list(session.legs) == [session.call_id]
    finally:
        await runtime.sip.shutdown()


async def test_resolved_trunk_address_is_not_a_refer_bypass():
    runtime, client = _runtime()
    runtime.sip.attach_component("trunk", SimpleNamespace(active_registrar_target=("198.51.100.7", 5060)))
    result = await call_transfer.async_transfer_target(
        runtime, "call", SipReferTarget("sip:441234567890@198.51.100.7")
    )
    assert result.status == 403
    client.refer.assert_not_awaited()


async def test_local_ha_contact_alias_cannot_hide_trunk_uri():
    runtime, client = _runtime(entries=[{
        "id": "outside", "sip_uri": "sip:441234567890@provider.example",
    }])
    result = await call_transfer.async_transfer_target(
        runtime, "call", SipReferTarget("sip:outside@192.0.2.1")
    )
    assert result.status == 403
    client.refer.assert_not_awaited()


@pytest.mark.parametrize("metadata", [
    {"group_type": "ring", "ring_members": ["External"]},
    {"group_type": "conference", "ring_members": ["External"]},
    {"virtual_endpoint": "automation"},
])
@pytest.mark.parametrize("blocked", [True, False])
async def test_delegated_refer_cannot_launder_origin_through_ha_dialplan(metadata, blocked):
    runtime, client = _runtime(blocked=blocked, entries=[
        {"id": "Indirect", "metadata": metadata},
        {"id": "External", "number": "441234567890"},
    ])
    target = SipReferTarget("sip:Indirect@192.0.2.1")
    result = await call_transfer.async_transfer_target(runtime, "call", target)
    if blocked:
        assert result.status == 403
        assert result.state == "external_calls_disabled"
        client.refer.assert_not_awaited()
    else:
        assert result.accepted
        client.refer.assert_awaited_once_with(target)
