"""Established-call transfer policy with the real Home Assistant imports."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack import call_transfer
from custom_components.voip_stack.phone_directory import PhoneDirectory
from custom_components.voip_stack.roster import parse_roster_json
from custom_components.voip_stack.core import sdp, sip_transfer
from custom_components.voip_stack.sip_client import (
    SipCallClient,
    SipDialog,
    SipTransferResult,
)
from .test_automation_originate_ha import lab as lab, dial, assert_call_resources_released


pytestmark = pytest.mark.ha


def _unrelated_phone_registry():
    """Provide the complete endpoint contract without matching directory contacts."""
    from custom_components.voip_stack.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint

    phones = EndpointRegistry()
    phones.register(PhoneEndpoint("fixture-phone", "Fixture phone", "sip_account", username="fixture-phone"))
    return phones


@pytest.mark.parametrize("destination,policy_kind", [
    ("Offline target", None), ("Offline target", "contact"), ("Offline target", "voicemail"),
    ("700", None), ("park.701", None), ("810", None), ("park.811", None),
], ids=["offline", "offline-forward", "offline-mailbox", "parking-access", "parking-slot",
        "parking-custom-access", "parking-custom-slot"])
async def test_public_transfer_service_defers_logical_offline_and_builtin_targets_to_pbx(
    lab, monkeypatch, destination, policy_kind,
):
    from homeassistant.core import Context
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.endpoint_session import TerminationIntent
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind, DEFAULT_ENDPOINT_ID
    from custom_components.voip_stack.phone_policy import PhonePolicy, PhoneDestination
    from custom_components.voip_stack.roster import RosterEntry
    from custom_components.voip_stack.store import config_entry

    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id=DEFAULT_ENDPOINT_ID, name="Operator",
        device_id="operator-device", kind=EndpointKind.BROWSER, availability="available"))
    policy = PhonePolicy(unavailable=PhoneDestination(policy_kind,
        "sip:offline" if policy_kind == "voicemail" else "bedroom1")) if policy_kind else PhonePolicy()
    offline = PhoneEndpoint(endpoint_id="sip:offline", name="Offline target", username="offline_user",
        device_id="offline-device", extension="450", kind=EndpointKind.SIP_ACCOUNT, policy=policy)
    lab.runtime.endpoints.register(offline)
    lab.runtime.directory.upsert(RosterEntry("offline_user", name=offline.name, extension="450",
        metadata={"endpoint_id": offline.endpoint_id, "endpoint_kind": "sip_account", "call_policy": policy.as_data()}))
    if destination in {"810", "park.811"}:
        entry = config_entry(lab.hass)
        lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
            "parking": {**entry.data["parking"], "access": "810", "slots": ["811"]}})
    references = []
    peer = lab.phones[0]
    original = peer.datagram_received

    def receive(raw, address):
        request = sip.parse_message(raw)
        if request.method == "REFER":
            references.append(sip.parse_sip_uri(request.header("Refer-To")))
            peer.respond(request, address, 486)
        else:
            original(raw, address)

    monkeypatch.setattr(peer, "datagram_received", receive)
    called = await dial(lab, Context())
    call_id = called["call_id"]
    try:
        result = await lab.hass.services.async_call("voip_stack", "transfer",
            {"call_id": call_id, "destination": destination}, blocking=True, return_response=True)
        assert not result["success"] and result["status"] == 486
        assert len(references) == 1
        assert (references[0].host, references[0].port) == ("127.0.0.1", lab.runtime.transport_config["sip_port"])
        assert references[0].user == (offline.username if destination == offline.name else destination)
        assert lab.calls.get_session(call_id).live
        assert lab.runtime.endpoints.get(offline.endpoint_id) == offline, "REFER must not execute or rewrite PhonePolicy"
        assert lab.calls.component("parking") is None, "Target classification must not create a parking application"
    finally:
        await lab.calls.request_termination(call_id, TerminationIntent.from_external("test_done"))
    assert_call_resources_released(lab)


@pytest.mark.parametrize("invalid", ["disabled", "unavailable", "mislinked", "missing"])
def test_offline_transfer_exception_never_overrides_invalid_or_disabled_identity(invalid):
    from custom_components.voip_stack.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    from custom_components.voip_stack.roster import RosterEntry

    endpoints = EndpointRegistry()
    endpoint = PhoneEndpoint(endpoint_id="offline", name="Offline", username="offline_user",
        extension="450", kind=EndpointKind.SIP_ACCOUNT,
        availability="unavailable" if invalid == "unavailable" else "offline")
    if invalid != "missing":
        endpoints.register(endpoint)
    entry = RosterEntry(endpoint.username, name=endpoint.name, extension="450", enabled=invalid != "disabled",
        metadata={"endpoint_kind": "sip_account", "endpoint_id": "wrong-link" if invalid == "mislinked" else endpoint.endpoint_id})
    runtime = SimpleNamespace(endpoints=endpoints, directory=PhoneDirectory([entry]))
    with pytest.raises(ValueError):
        call_transfer._blind_target(runtime, "sip:remote@192.0.2.20:5080", endpoint.name)


def test_offline_transfer_exception_preserves_ambiguous_and_explicit_uri_contracts():
    from custom_components.voip_stack.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.roster import RosterEntry

    runtime = SimpleNamespace(endpoints=EndpointRegistry(), directory=PhoneDirectory([
        RosterEntry("first", extension="450"), RosterEntry("second", extension="450")]))
    with pytest.raises(ValueError):
        call_transfer._blind_target(runtime, "sip:remote@192.0.2.20:5080", "450")
    explicit = "sips:park.701@explicit.example:5061;transport=tls"
    assert call_transfer._blind_target(runtime, "sip:remote@192.0.2.20:5080", explicit).uri == explicit
    with pytest.raises(ValueError):
        call_transfer._blind_target(runtime, "sip:remote@192.0.2.20:5080", "sip:bad@")


@pytest.mark.parametrize("kind,identity,extension", [
    ("queue", "queue:help-desk", ""),
    ("queue", "queue:help-desk", "701"),
    ("paging", "paging:all-rooms", ""),
    ("paging", "paging:all-rooms", "702"),
    ("ring", "Family Ring", ""),
    ("ring", "Family Ring", "703"),
], ids=["queue-id", "queue-extension", "paging-id", "paging-extension", "ring-id", "ring-extension"])
async def test_public_transfer_to_local_application_addresses_pbx_on_real_sip_peer(
    lab, monkeypatch, kind, identity, extension,
):
    from homeassistant.core import Context
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.endpoint_session import TerminationIntent
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.store import config_entry
    from custom_components.voip_stack.config_entry_runtime import async_refresh_directory
    from custom_components.voip_stack.group_config import normalize_group_data
    from custom_components.voip_stack.paging_config import normalize_paging_group

    entry = config_entry(lab.hass)
    queue_manager = None
    if kind == "paging":
        data = normalize_paging_group({"name": "Local destination", "extension": extension,
            "members": ["bedroom0"], "timeout": 120}, identity=identity.removeprefix("paging:"))
        item = ConfigSubentry(subentry_type="paging", title=data["name"],
            unique_id="paging:" + data["paging_group_id"], data=data)
    else:
        data = normalize_group_data({"kind": kind,
            "name": identity if kind == "ring" else "Local destination",
            "extension": extension, "members": ["bedroom0"]},
            identity=identity.removeprefix("queue:") if kind == "queue" else "transfer-ring")
        item = ConfigSubentry(subentry_type="group", title=data["name"],
            unique_id="group:" + data["group_id"], data=data)
    lab.hass.config_entries.async_add_subentry(entry, item)
    if kind == "queue":
        from custom_components.voip_stack.call_queues import QueueManager
        queue_manager = QueueManager(lab.hass, entry)
        lab.runtime.queues = queue_manager
    await async_refresh_directory(lab.hass)
    row = next(row for row in lab.runtime.directory.snapshot() if row.id == identity)
    references = []
    peer = lab.phones[0]
    receive = peer.datagram_received

    def reject_refer(raw, address):
        message = sip.parse_message(raw)
        if message.method == "REFER":
            references.append(sip.parse_sip_uri(message.header("Refer-To")))
            peer.respond(message, address, 486)
        else:
            receive(raw, address)

    monkeypatch.setattr(peer, "datagram_received", reject_refer)
    called = await dial(lab, Context())
    call_id = called["call_id"]
    try:
        result = await call_transfer.async_transfer_call(
            lab.runtime, call_transfer.CallTransferRequest(call_id, row.name), hass=lab.hass)
        assert not result.accepted and result.status == 486
        assert len(references) == 1
        assert references[0].host == "127.0.0.1"
        assert references[0].port == lab.runtime.transport_config["sip_port"]
        assert references[0].user == (extension or identity)
        assert lab.calls.get_session(call_id).live, "Rejected REFER must retain the original conversation"
    finally:
        await lab.calls.request_termination(call_id, TerminationIntent.from_external("test_done"))
        if queue_manager is not None:
            await queue_manager.close()
            lab.runtime.queues = None
    assert_call_resources_released(lab)


def test_blind_transfer_routes_from_directory_when_sensor_projection_is_absent():
    from custom_components.voip_stack.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.phone_directory import PhoneDirectory
    from custom_components.voip_stack.roster import RosterEntry

    class UnreadableProjection:
        @property
        def extra_state_attributes(self):
            raise AssertionError("A display sensor cannot own routing")

    # A resolve-only fake omits the endpoint model's get contract.
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint("another-phone", "Other phone", "sip_account", username="other"))
    runtime = SimpleNamespace(
        endpoints=endpoints,
        directory=PhoneDirectory([
            RosterEntry("room-speaker", name="Room speaker", address="192.0.2.30", port=5070,
                        extension="321", metadata={"sip_transport": "udp"}),
        ]),
        phonebook_sensor=UnreadableProjection(),
    )
    target = call_transfer._blind_target(runtime, "sip:old@192.0.2.20:5060", "321")
    assert target.uri == "sip:room-speaker@192.0.2.30:5070;transport=udp"


@pytest.mark.parametrize("blocked", [False, True])
async def test_callee_refer_uses_inbound_dialog_and_shared_trunk_policy(blocked):
    from .test_trunk_transfer_access import _inbound_runtime

    runtime, source, session = _inbound_runtime(blocked=blocked)
    runtime.sip.add_leg(session.call_id, "outbound", role="callee", state="in_call")
    assert runtime.sip.observe_leg(session.call_id, "outbound", role="callee", state="in_call",
                                   dialog=source, generation=session.generation)
    assert runtime.sip.resolve_session_id("outbound") == session.call_id
    server = SimpleNamespace(
        remote_uri_for_call=lambda call_id: "sip:caller@192.0.2.20" if call_id == "inbound" else "",
        local_ip="192.0.2.1", port=5060,
        async_refer=AsyncMock(return_value=SipTransferResult(True, 200, "completed")),
    )
    runtime.sip.attach_component("udp_listener", server)
    target = sip_transfer.SipReferTarget("sip:441234567890@provider.example")
    try:
        result = await call_transfer.async_transfer_target(runtime, "outbound", target, source_client=source)
        assert result.status == (403 if blocked else 200)
        source.refer.assert_not_awaited()
        if blocked:
            server.async_refer.assert_not_awaited()
        else:
            server.async_refer.assert_awaited_once_with("inbound", target)
        assert session.live and list(runtime.sip.sessions.values()) == [session]
        assert set(session.legs) == {"inbound", "outbound"}
        assert session.legs["outbound"].dialog is source
    finally:
        await runtime.sip.shutdown()


def _established(call_id: str, remote_tag: str, user: str) -> SipCallClient:
    pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 32)
    client = SipCallClient(
        local_ip="127.0.0.1",
        local_name="HA",
        local_sip_port=5060,
        local_rtp_port=41000,
    )
    client.dialog_ids.call_id = call_id
    client.dialog_ids.remote_tag = remote_tag
    client.dialog = SipDialog(
        target=user,
        remote_host="127.0.0.2",
        remote_sip_port=5060,
        remote_rtp_host="127.0.0.2",
        remote_rtp_port=42000,
        local_rtp_port=41000,
        call_id=call_id,
        remote_tag=remote_tag,
        local_uri="sip:HA@127.0.0.1:5060",
        remote_uri=f"sip:{user}@127.0.0.2:5060",
        send_format=pcm,
        recv_format=pcm,
    )
    return client


def _dialog_registry(*clients):
    """Observe the unstarted test dialogs through the real PBX owner."""
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime

    calls = SipEndpointRuntime(allow_dark_sessions=True)
    for client in clients:
        call_id = client.dialog_ids.call_id
        session = calls.upsert(call_id, state="in_call", owner="ha_softphone")
        assert calls.observe_leg(call_id, call_id, role="callee", state="in_call",
                                 sip_call_id=call_id, dialog=client, generation=session.generation)
    return calls


async def test_attended_transfer_uses_the_consultation_dialog_identity() -> None:
    source = _established("source", "source-remote", "source")
    consultation = _established("consult", "consult-remote", "desk")
    observed: list[sip_transfer.SipReferTarget] = []

    async def refer(target: sip_transfer.SipReferTarget) -> SipTransferResult:
        observed.append(target)
        return SipTransferResult(True, 200, "completed")

    source.refer = refer  # type: ignore[method-assign]
    calls = _dialog_registry(source, consultation)
    runtime = SimpleNamespace(
        sip=calls,
        endpoints=_unrelated_phone_registry(),
    )

    result = await call_transfer.async_transfer_call(
        runtime,
        call_transfer.CallTransferRequest(
            call_id="source",
            destination="",
            replaces_call_id="consult",
        ),
    )

    assert result.accepted
    assert observed == [
        sip_transfer.SipReferTarget(
            "sip:desk@127.0.0.2:5060",
            sip_transfer.SipReplaces(
                "consult",
                to_tag="consult-remote",
                from_tag=consultation.dialog_ids.local_tag,
            ),
        )
    ]
    await calls.shutdown()


def test_blind_transfer_preserves_secure_sip_uri() -> None:
    source = _established("source", "source-remote", "source")
    runtime = SimpleNamespace(endpoints=_unrelated_phone_registry())

    assert call_transfer._blind_target(
        runtime,
        source.dialog.remote_uri,
        "sips:desk@pbx.example:5061;transport=tls",
    ) == sip_transfer.SipReferTarget(
        "sips:desk@pbx.example:5061;transport=tls"
    )


@pytest.mark.parametrize("accepted,current", [(True, True), (False, True), (True, False)])
async def test_transfer_service_closes_only_the_successful_current_call(
    monkeypatch, accepted, current,
) -> None:
    import custom_components.voip_stack as integration
    from custom_components.voip_stack import endpoint_termination

    session = SimpleNamespace(generation=7)
    registry = SimpleNamespace(
        absorbed_into_call_id=lambda _call_id: "",
        control_session=lambda _call_id: session,
        resolve_session_id=lambda call_id: call_id,
        get_session=lambda _call_id: session,
        is_generation_current=lambda _call_id, generation: current and generation == 7,
    )
    runtime = SimpleNamespace(phones=SimpleNamespace(resolve_source=AsyncMock()))
    monkeypatch.setattr(integration, "_runtime_data", lambda _hass: runtime)
    monkeypatch.setattr(integration, "_call_registry", lambda _hass: registry)
    monkeypatch.setattr(call_transfer, "async_transfer_call", AsyncMock(
        return_value=SipTransferResult(accepted, 200 if accepted else 486, "completed" if accepted else "failed"),
    ))
    terminate = AsyncMock()
    monkeypatch.setattr(
        endpoint_termination, "EndpointTerminationHandler",
        lambda _hass: SimpleNamespace(terminate_reason=terminate),
    )
    result = await integration._handle_sip_transfer_service(SimpleNamespace(
        hass=object(), data={"call_id": "original", "destination": "Reception"},
    ))
    assert result["success"] is accepted
    assert terminate.await_count == int(accepted and current)
    if accepted and current:
        assert terminate.await_args.args[:2] == ("original", "forwarded")


@pytest.mark.parametrize("destination", ["Wakeup-Caller", "666"])
async def test_automation_transfer_targets_ha_listener_not_remote_phone(destination):
    import json
    source = _established("source", "remote", "bedroom")
    source.refer = AsyncMock(return_value=SipTransferResult(True, 200, "completed"))
    calls = _dialog_registry(source)
    runtime = SimpleNamespace(
        sip=calls,
        endpoints=_unrelated_phone_registry(),
        directory=PhoneDirectory(parse_roster_json(json.dumps([
            {"id": "HA", "address": "192.0.2.1", "port": 5070,
             "metadata": {"local_ha": True, "sip_transport": "tcp"}},
            {"id": "Wakeup-Caller", "extension": "666", "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}},
        ]))),
    )
    original_directory = runtime.directory.snapshot()
    result = await call_transfer.async_transfer_call(
        runtime, call_transfer.CallTransferRequest("source", destination)
    )
    assert result.accepted
    expected = sip_transfer.SipReferTarget("sip:666@192.0.2.1:5070;transport=tcp")
    source.refer.assert_awaited_once_with(expected)
    assert "127.0.0.2" not in expected.uri
    assert runtime.directory.snapshot() == original_directory
    await calls.shutdown()


def test_automation_transfer_without_extension_uses_listener_fallback():
    import json
    listener = SimpleNamespace(local_ip="192.0.2.1", local_sip_port=5060)
    runtime = SimpleNamespace(
        transport_config={"advertise_host": "ha.example.test", "sip_port": 5080},
        sip=SimpleNamespace(component=lambda name: listener if name == "udp_listener" else None),
        directory=PhoneDirectory(parse_roster_json(json.dumps([
            {"id": "Wakeup-Caller", "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}},
        ]))),
    )
    original_directory = runtime.directory.snapshot()
    target = call_transfer._blind_target(runtime, "sip:bedroom@192.0.2.20", "Wakeup-Caller")
    assert target.uri == "sip:Wakeup-Caller@ha.example.test:5080"
    assert runtime.directory.snapshot() == original_directory


def test_automation_transfer_without_reachable_ha_address_fails_explicitly():
    import json
    from custom_components.voip_stack.core import sip
    runtime = SimpleNamespace(
        transport_config={}, sip=SimpleNamespace(component=lambda _: None),
        directory=PhoneDirectory(parse_roster_json(json.dumps([
            {"id": "Wakeup", "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}},
        ]))),
    )
    with pytest.raises(sip.SipError, match="Home Assistant SIP address is unavailable"):
        call_transfer._blind_target(runtime, "sip:bedroom@192.0.2.20", "Wakeup")


@pytest.mark.parametrize("destination", ["Room speaker", "321"])
def test_transfer_uses_address_contact_route_not_current_peer(destination):
    import json
    runtime = SimpleNamespace(
        endpoints=_unrelated_phone_registry(),
        directory=PhoneDirectory(parse_roster_json(json.dumps([
            {"id": "room-speaker", "name": "Room speaker", "address": "192.0.2.30",
             "port": 5070, "extension": "321", "metadata": {"sip_transport": "udp"}},
        ]))),
    )
    target = call_transfer._blind_target(runtime, "sip:old@192.0.2.20:5060", destination)
    assert target.uri == "sip:room-speaker@192.0.2.30:5070;transport=udp"


def test_attended_transfer_addresses_the_known_gruu_instance():
    consultation = _established("consult", "remote", "desk")
    consultation.dialog.remote_target_uri = "sip:desk@pbx.example;gr=instance-a"
    from custom_components.voip_stack.sip_leg_control import attended_target
    target = attended_target(consultation)
    assert target.uri == "sip:desk@pbx.example;gr=instance-a"
    assert target.replaces.call_id == "consult"


@pytest.mark.parametrize("kind", ["esphome", "sip_account", "browser"])
def test_named_phone_transfer_retains_local_dialplan_over_current_contact(kind):
    import json
    from custom_components.voip_stack.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.phone_endpoint import PhoneEndpoint, EndpointKind
    phones = EndpointRegistry()
    phones.register(PhoneEndpoint(endpoint_id="logical-desk", device_id="managed-desk",
        name="Logical desk", username="physical-user", extension="223", kind=EndpointKind(kind)))
    runtime = SimpleNamespace(endpoints=phones,
        sip=SimpleNamespace(component=lambda _: None),
        transport_config={"advertise_host": "127.0.0.1", "sip_port": 5090},
        directory=PhoneDirectory(parse_roster_json(json.dumps([
            {"id": "physical-user", "name": "Logical desk", "extension": "223",
             "sip_uri": "sip:physical-user@127.0.0.2:5080;transport=tcp",
             "metadata": {"endpoint_id": "logical-desk", "endpoint_kind": kind, "registered": True}},
        ]))))
    target = call_transfer._blind_target(runtime, "sip:original-peer@127.0.0.3:5070", "Logical desk")
    assert target.uri == "sip:physical-user@127.0.0.1:5090"
    assert call_transfer._blind_target(runtime, "sip:original-peer@127.0.0.3:5070",
        "sip:explicit-contact@127.0.0.2:5080;transport=tcp").uri == "sip:explicit-contact@127.0.0.2:5080;transport=tcp"
