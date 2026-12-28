"""Executable capacity and retransmission guards for inbound routing."""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.voip_stack.ha.sip import invite_router
from custom_components.voip_stack.core.sdp import RtpPcmFormat
from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.runtime.entry import (
    VoipStackRuntime,
    require_runtime_data,
)


pytestmark = pytest.mark.ha


def _invite() -> SipInvite:
    """One parsed INVITE after admission has identified its account."""
    audio = RtpPcmFormat(8, "PCMA", 8000, 1)
    return SipInvite(
        source_host="192.0.2.10",
        source_port=5060,
        request_uri=parse_sip_uri("sip:Casa@192.0.2.1"),
        caller_uri=parse_sip_uri("sip:alice@192.0.2.10"),
        target="Casa",
        caller="Alice",
        call_id="call-1",
        cseq="1 INVITE",
        remote_sdp=b"",
        send_format=audio,
        recv_format=audio,
        remote_rtp_host="192.0.2.10",
        remote_rtp_port=40000,
        identified_source_endpoint_id="source",
    )


def _runtime() -> invite_router.InviteRuntime:
    from custom_components.voip_stack.ha.automation.automation_routing import has_native_route_window
    from custom_components.voip_stack.ha.automation.inbound import request_route_override
    endpoints = EndpointRegistry()
    endpoints.register(
        PhoneEndpoint(
            endpoint_id="source",
            name="Alice",
            username="route-source",
            kind=EndpointKind.SIP_ACCOUNT,
        )
    )
    calls = CallRegistry(allow_dark_sessions=True)
    calls.bind_endpoint_registry(endpoints)
    config = {}
    runtime = VoipStackRuntime(
        transport_config=config,
        assist_config={},
        trunk_config={},
        endpoints=endpoints,
        phones=None,
        sip=calls,
    )
    entry = SimpleNamespace(runtime_data=runtime)
    hass = SimpleNamespace(
        data={},
        config_entries=SimpleNamespace(async_entries=lambda _domain: (entry,)),
    )
    return invite_router.InviteRuntime(
        hass=hass,
        config=config,
        local_ip="192.0.2.1",
        registrar=SimpleNamespace(registration_matches_source=Mock(return_value=False)),
        get_trunk_config=Mock(return_value={}),
        is_trunk_invite=Mock(return_value=False),
        is_ha_target=Mock(return_value=False),
        ha_router_decision=Mock(),
        inbound_route_decision=Mock(
            return_value=RouteDecision(RouteAction.ANSWER_HA, target="Casa")
        ),
        build_peer_snapshot=AsyncMock(return_value=[]),
        native_route_window=has_native_route_window,
        request_route_override=request_route_override,
        trunk_router=Mock(),
        parking_lot=Mock(),
        application_source=Mock(),
    )


def _patch_route_prefix(
    monkeypatch: pytest.MonkeyPatch,
    *,
    runtime: invite_router.InviteRuntime | None = None,
    pending_routes: dict[str, object] | None = None,
    pending_invites: dict[str, object] | None = None,
) -> invite_router.InviteRuntime:
    from custom_components.voip_stack.ha.sip import trunk_selection

    # This routing unit has no configured trunks; public trunk-name parsing
    # has its own native configuration tests.
    monkeypatch.setattr(
        trunk_selection,
        "parse_public_trunk_destination",
        lambda _hass, target: ("", target),
    )
    monkeypatch.setattr(
        invite_router,
        "_registered_roster_entries",
        Mock(return_value=[]),
    )
    monkeypatch.setattr(invite_router, "_roster_from_peers", Mock(return_value=[]))
    runtime = runtime or _runtime()
    calls = require_runtime_data(runtime.hass).sip
    for call_id, invite in (pending_invites or {}).items():
        calls.observe_session(call_id)
        calls.set_pending_invite(call_id, invite)
    for call_id in pending_routes or {}:
        PendingRoute().publish(calls, call_id)
    return runtime


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "trunk",
        "ended",
        "generation",
        "claim",
        "account",
        "leg",
        "flow",
        "missing_browser",
        "retired_browser",
    ],
)
@pytest.mark.parametrize("leg_id", ["call-1", "uac:call-1"])
async def test_local_browser_source_requires_current_account_generation_and_owned_client(
    monkeypatch, invalid, leg_id
):
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from custom_components.voip_stack.drivers.sip.sip_ingress import owned_local_call_source
    from custom_components.voip_stack.drivers.ws.participants import find_document_participant
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.call.phases import SessionPhase
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry

    runtime = _runtime()
    runtime.config["sip_port"] = 5060
    client = SimpleNamespace(
        matches_local_invite_source=Mock(return_value=invalid != "flow")
    )
    endpoints = EndpointRegistry()
    endpoints.register(
        PhoneEndpoint(
            endpoint_id="source",
            name="Alice",
            username="alice",
            kind=EndpointKind.BROWSER,
        )
    )
    registry = CallRegistry(allow_dark_sessions=True)
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert(
        "call-1", owner='browser_phone', state="calling", source_endpoint_id="source"
    )
    registry.claim_endpoint(
        session.call_id,
        "source",
        role="destination" if invalid == "claim" else "source",
    )
    registry.observe_leg(
        session.call_id,
        leg_id,
        kind=LegKind.SIP, role="callee",
        sip_call_id=session.call_id,
        bind_signaling=SipClientBinding(client),
        state="calling",
    )
    if invalid == "leg":
        session.legs[leg_id].phase = LegPhase.CLOSING
    if invalid != "missing_browser":
        registry.observe_leg(
            session.call_id,
            "browser:source",
            kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="source",
            state="cancelled" if invalid == "retired_browser" else "calling",
        )
    if invalid == "account":
        endpoints.release_call("source", session.call_id, remaining_call_id="another")
    if invalid == "ended":
        session.phase = SessionPhase.TERMINATED
    if invalid == "generation":
        current_session = registry.get_session
        monkeypatch.setattr(
            registry,
            "get_session",
            lambda call_id, generation=None: (
                None if generation is not None else current_session(call_id)
            ),
        )
    endpoint = endpoints.require("source")
    invite = replace(_invite(), received_via_trunk=invalid == "trunk")
    correlated = owned_local_call_source(
        invite,
        registry,
        endpoints,
        document_for=find_document_participant, listener_hosts={runtime.local_ip, "127.0.0.1", "::1"},
        listener_port=5060,
    )
    assert correlated is (endpoint if invalid is None else None)
    if invalid is None:
        client.matches_local_invite_source.assert_called_once_with(
            invite,
            listener_hosts={runtime.local_ip, "127.0.0.1", "::1"},
            listener_port=5060,
        )


@pytest.mark.asyncio
async def test_route_retransmit_keeps_pending_decision(
    monkeypatch: pytest.MonkeyPatch,
    caplog,
) -> None:
    caplog.set_level(logging.DEBUG, logger=invite_router._LOGGER.name)
    runtime = _patch_route_prefix(monkeypatch, pending_routes={"call-1": object()})

    result = await invite_router.route_invite(runtime, _invite())

    assert result.status == 100
    assert result.reason == "Trying"
    assert not any(record.getMessage().startswith("PBX |") for record in caplog.records)


@pytest.mark.asyncio
async def test_discovery_does_not_reselect_listener_authoritative_audio(monkeypatch):
    from custom_components.voip_stack.core.media import negotiator
    from custom_components.voip_stack.pbx.plan.peer import Peer

    runtime = _patch_route_prefix(monkeypatch, pending_routes={"call-1": object()})
    known = Peer(
        name="Alice",
        host="192.0.2.10",
        device={
            "sip_audio_tx_formats": ("L16/16000/1/10",),
            "sip_audio_rx_formats": ("L16/48000/1/10",),
        },
    )
    runtime.build_peer_snapshot.return_value = [known]
    authoritative = _invite()
    reject_reselection = Mock(
        side_effect=AssertionError("routing cannot renegotiate audio")
    )
    monkeypatch.setattr(negotiator, "answer_offer", reject_reselection)
    monkeypatch.setattr(negotiator, "apply_answer", reject_reselection)

    result = await invite_router.route_invite(runtime, authoritative)

    assert result.status == 100
    reject_reselection.assert_not_called()
    assert (
        authoritative.send_format.encoding
        == authoritative.recv_format.encoding
        == "PCMA"
    )


@pytest.mark.asyncio
async def test_route_retransmit_keeps_existing_ringing_invite(
    monkeypatch: pytest.MonkeyPatch,
    caplog,
) -> None:
    caplog.set_level(logging.DEBUG, logger=invite_router._LOGGER.name)
    runtime = _patch_route_prefix(monkeypatch, pending_invites={"call-1": object()})

    result = await invite_router.route_invite(runtime, _invite())

    assert result.status == 180
    assert result.defer_final is True
    assert not any(record.getMessage().startswith("PBX |") for record in caplog.records)


@pytest.mark.asyncio
async def test_route_capacity_rejects_before_allocating_more_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = {f"other-{index}": object() for index in range(64)}
    runtime = _patch_route_prefix(monkeypatch, pending_invites=pending)

    result = await invite_router.route_invite(runtime, _invite())

    assert result.status == 503
    assert result.decline_reason == "capacity_exhausted"
    assert len(pending) == 64
    calls = require_runtime_data(runtime.hass).sip
    assert set(calls.sessions) == set(pending)
    assert dict(calls.artifact_items("pending_invite")) == pending


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.asyncio
async def test_direct_trunk_preserves_called_target_and_uses_fallback_only_if_unknown(
    monkeypatch, known, caplog
):
    caplog.set_level(logging.DEBUG, logger=invite_router._LOGGER.name)
    from dataclasses import replace
    from custom_components.voip_stack.ha.automation.inbound import AutomationRoute
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInviteResult

    runtime = _patch_route_prefix(monkeypatch)
    original = replace(
        _invite(),
        request_uri=parse_sip_uri("sip:601@192.0.2.1"),
        target="601",
        target_route="601",
        received_via_trunk=True,
        called_number="601",
        called_number_raw="601",
        called_number_source="request_uri",
    )
    destination = RosterEntry("Bedroom", extension="601")
    fallback = RosterEntry("Assistant", extension="777")
    initial = RouteDecision(
        RouteAction.FORWARD if known else RouteAction.TRUNK,
        target="Bedroom" if known else "601",
        entry=destination if known else None,
    )
    selected_fallback = RouteDecision(
        RouteAction.ASSIST, target="Assistant", entry=fallback
    )
    runtime.is_trunk_invite = Mock(return_value=True)
    runtime.is_ha_target = Mock(return_value=False)
    runtime.get_trunk_config = Mock(
        return_value={
            "name": "Office",
            "trunk_inbound_mode": "direct",
            "trunk_inbound_default_target": "Assistant",
            "automation_routing_enabled": True,
        }
    )

    def route(invite, *_, lookup_target=None):
        target = invite.routing_target if lookup_target is None else lookup_target
        return initial if target == "601" else selected_fallback

    runtime.inbound_route_decision = Mock(side_effect=route)
    runtime.ha_router_decision = Mock(return_value=selected_fallback)
    runtime.hass.data = {
        "voip_stack": {"registration": SimpleNamespace(route_trigger_filters={})}
    }
    request = AsyncMock(return_value=AutomationRoute(action="decline"))
    monkeypatch.setattr(runtime, "request_route_override", request)
    monkeypatch.setattr(
        invite_router,
        "automation_rejection",
        lambda **kw: SipInviteResult(603, "Decline", to_tag=""),
    )
    execute = AsyncMock(
        side_effect=AssertionError("declined route must not execute a Plan")
    )
    monkeypatch.setattr(invite_router, "execute_sip_route", execute)

    result = await invite_router.route_invite(runtime, original)

    assert result.status == 603
    request.assert_awaited_once()
    assert request.await_args.kwargs["invite"] is original
    assert request.await_args.kwargs["invite"].routing_target == "601"
    assert request.await_args.kwargs["decision"] == (
        initial if known else selected_fallback
    )
    execute.assert_not_awaited()
    assert runtime.inbound_route_decision.call_args_list[0].kwargs == {
        "lookup_target": "601"
    }
    assert runtime.inbound_route_decision.call_count == 1
    if known:
        runtime.ha_router_decision.assert_not_called()
    else:
        runtime.ha_router_decision.assert_called_once_with("Assistant", [])
    assert (
        "Trunk Office received number 601, normalized to 601 from request_uri"
        in caplog.text
    )
    assert "routing mode=direct" in caplog.text
    assert ("configured fallback is Assistant" in caplog.text) is not known


@pytest.mark.parametrize(
    ("override", "collected"), [(False, False), (True, False), (True, True)]
)
async def test_restricted_registered_caller_cannot_egress_after_route_override(
    monkeypatch, override, collected
):
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    runtime = _patch_route_prefix(monkeypatch)
    if not collected:
        runtime.config["external_call_blocked_endpoints"] = ["sip:alice"]
    runtime.registrar.registration_matches_source.return_value = True
    route = RouteDecision(RouteAction.TRUNK, target="441234567890")
    runtime.inbound_route_decision.return_value = (
        RouteDecision(RouteAction.FORWARD, target="Desk", sip_uri="sip:desk@192.0.2.20")
        if override
        else route
    )
    runtime.ha_router_decision.return_value = route
    runtime.get_trunk_config.return_value = {"trunk_server": "provider.example"}
    caller = PhoneEndpoint(
        endpoint_id="sip:alice",
        username="alice",
        name="Alice",
        kind=EndpointKind.SIP_ACCOUNT,
    )
    require_runtime_data(runtime.hass).endpoints.register(caller)
    runtime.hass.data = {
        "voip_stack": {"registration": SimpleNamespace(route_trigger_filters={})}
    }
    monkeypatch.setattr(
        runtime,
        "request_route_override",
        AsyncMock(
            return_value=SimpleNamespace(
                action="forward" if override else "",
                destination="441234567890" if override else "",
                ringing_timeout=None,
                selection=(
                    DestinationSelection.collected("441234567890")
                    if collected
                    else DestinationSelection("441234567890")
                ),
            )
        ),
    )
    monkeypatch.setattr(invite_router, "automation_rejection", lambda **_: None)
    monkeypatch.setattr(
        invite_router,
        "resolve_phone_target",
        lambda **kwargs: SimpleNamespace(
            failure=None,
            decision=kwargs["decision"],
            endpoint=None,
        ),
    )
    monkeypatch.setattr(
        "custom_components.voip_stack.ha.sip.trunk_selection.select_call_trunk",
        Mock(side_effect=AssertionError("forbidden call must not attempt line selection")),
    )
    execute = AsyncMock(
        side_effect=AssertionError("forbidden call must not execute a Plan")
    )
    monkeypatch.setattr(invite_router, "execute_sip_route", execute)
    result = await invite_router.route_invite(
        runtime, replace(_invite(), identified_source_endpoint_id=caller.endpoint_id)
    )
    assert result.status == 403
    assert result.decline_reason == (
        "collected_external_destination_denied"
        if collected
        else "external_calls_disabled"
    )
    execute.assert_not_awaited()
