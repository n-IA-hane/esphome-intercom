"""An account offers its existing SIP contacts and HA transport together."""

from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointAvailability, EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .routing_test_inputs import routing as routing

pytestmark = pytest.mark.ha


@pytest.fixture
async def account_registry():
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry

    endpoints = EndpointRegistry()
    calls = CallRegistry()
    calls.bind_endpoint_registry(endpoints)
    calls.activate()
    yield calls, endpoints
    await calls.shutdown()


async def test_account_fork_requires_ha_receiver_and_real_contact(monkeypatch, hass):
    from custom_components.voip_stack.ha.directory import account_dialing
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from pytest_homeassistant.common import MockConfigEntry
    configured = MockConfigEntry(domain="voip_stack", version=7, minor_version=7,
        data=initialize_duration_config({"service_timeouts": {"contact_step_timeout": 23}}))
    configured.add_to_hass(hass)

    endpoint = PhoneEndpoint(endpoint_id="sip:shared", name="Shared", username="shared",
                             kind=EndpointKind.SIP_ACCOUNT, availability=EndpointAvailability.AVAILABLE)
    entry = RosterEntry(id="shared", name="Shared", metadata={"sip_contacts": [
        {"uri": "sip:shared@127.0.0.1:25060", "transport": "udp"}]})
    monkeypatch.setattr(account_dialing, "account_has_ha_receiver", lambda *_: False)
    assert account_dialing.select_account_plan(hass, endpoint, entry) is None
    monkeypatch.setattr(account_dialing, "account_has_ha_receiver", lambda *_: True)
    assert account_dialing.select_account_plan(hass, endpoint, RosterEntry(id="shared")) is None
    fork = account_dialing.select_account_plan(hass, endpoint, entry)
    assert fork.endpoint_id == endpoint.endpoint_id
    assert fork.route_kind == "direct"
    assert fork.step_timeout == 23
    assert entry.group is None


@pytest.mark.asyncio
async def test_live_document_offer_does_not_hide_sip_contact_candidates(account_registry):
    from custom_components.voip_stack.ha.composition.routing.group_candidates import (
        GroupCandidateRuntime, GroupCandidates, async_prepare_group_candidates,
    )
    from custom_components.voip_stack.pbx.plan.dial_plan import RingPolicy
    from custom_components.voip_stack.drivers.ws.dial import BrowserLeg

    endpoint = PhoneEndpoint(endpoint_id="sip:shared", name="Shared", username="shared",
                             kind=EndpointKind.SIP_ACCOUNT, availability=EndpointAvailability.AVAILABLE)
    registry, directory = account_registry
    directory.register(endpoint)
    prepared = []

    def prepare(**kwargs):
        prepared.append(kwargs)
        return SimpleNamespace(endpoint_id=endpoint.endpoint_id, **{
            key: kwargs[key] for key in ("candidate_id", "tier", "order")})

    row = RosterEntry(id="shared", name="Shared", metadata={
        "endpoint_id": endpoint.endpoint_id,
        "sip_contacts": [{"uri": "sip:shared@127.0.0.1:25060", "transport": "udp"}],
    })
    result = GroupCandidates()
    await async_prepare_group_candidates(result, GroupCandidateRuntime(
        registry, directory,
        lambda *_: (BrowserLeg("shared", endpoint.endpoint_id, "Shared", ""),), prepare,
        lambda *_: endpoint,
    ), call_id="one-call", invite=SimpleNamespace(call_id="wire-source", caller="caller", source_host="127.0.0.2"),
        members=["shared"], peers=[], roster_entries=[row], local_name="Caller",
        ring_policy=RingPolicy())
    assert len(result.browser_legs) == 1
    assert len(result.attempts) == 1
    assert prepared[0]["uri_override"] == "sip:shared@127.0.0.1:25060"
    assert result.claims == {endpoint.endpoint_id: registry.endpoint_claim_receipt("one-call", endpoint.endpoint_id)}
    assert result.claims[endpoint.endpoint_id].current


@pytest.mark.parametrize("ingress", [True, False], ids=["real-ingress-wrapper", "application-session"])
async def test_ingress_and_application_share_contact_admission(monkeypatch, ingress, account_registry):
    from custom_components.voip_stack.ha.composition.routing import group_candidates
    from custom_components.voip_stack.pbx.plan.dial_plan import RingPolicy
    from custom_components.voip_stack.drivers.ws.dial import BrowserLeg

    endpoint = PhoneEndpoint(endpoint_id="sip:shared", name="Shared", username="shared",
                             kind=EndpointKind.SIP_ACCOUNT, availability=EndpointAvailability.AVAILABLE)
    row = RosterEntry(id="shared", metadata={"endpoint_id": endpoint.endpoint_id, "sip_contacts": [
        {"uri": "sip:shared@127.0.0.1:25060", "transport": "udp"},
        {"uri": "sip:shared@127.0.0.1:25061;transport=tcp", "transport": "tcp"},
    ]})
    prepared, shared_calls = [], []
    registry, directory = account_registry
    directory.register(endpoint)
    def prepare(**kwargs):
        prepared.append(kwargs)
        return SimpleNamespace(endpoint_id=endpoint.endpoint_id, **{
            key: kwargs[key] for key in ("candidate_id", "tier", "order")})
    runtime = group_candidates.GroupCandidateRuntime(registry, directory,
        lambda *_: (BrowserLeg("shared", endpoint.endpoint_id, "Shared", ""),), prepare, lambda *_: endpoint)
    implementation = group_candidates.async_prepare_account_candidates
    async def observe(*args, **kwargs):
        shared_calls.append(kwargs)
        return await implementation(*args, **kwargs)
    monkeypatch.setattr(group_candidates, "async_prepare_account_candidates", observe)
    result = group_candidates.GroupCandidates()
    arguments = dict(members=["shared"], peers=[], roster_entries=[row], local_name="Caller",
                     ring_policy=RingPolicy())
    if ingress:
        invite = SimpleNamespace(call_id="one-call", caller="caller", source_host="127.0.0.2")
        await group_candidates.async_prepare_group_candidates(result, runtime,
            call_id="one-call", invite=invite, **arguments)
        assert all(value["invite"] is invite for value in prepared)
    else:
        await group_candidates.async_prepare_account_candidates(result, runtime,
            call_id="one-call", source=group_candidates.GroupOfferSource(rtp_port_index=0), **arguments)
        assert all(value["invite"] is None for value in prepared)
        assert all(value["local_rtp_port_index"] == 0 for value in prepared)
    assert len(shared_calls) == 1
    assert len(result.browser_legs) == 1 and len(result.attempts) == 2
    assert {value["uri_override"] for value in prepared} == {
        "sip:shared@127.0.0.1:25060", "sip:shared@127.0.0.1:25061;transport=tcp"}
    assert result.claims == {endpoint.endpoint_id: registry.endpoint_claim_receipt("one-call", endpoint.endpoint_id)}
    assert result.claims[endpoint.endpoint_id].current


@pytest.mark.parametrize("retain_all", [False, True], ids=["normal-first", "paging-all"])
async def test_shared_offer_builder_preserves_selected_answer_contract(retain_all):
    import asyncio
    from custom_components.voip_stack.pbx.dial.dial_fork import DialCandidate, DialDisposition, DialForkController, DialOutcome
    from custom_components.voip_stack.pbx.call.session import CallSession
    from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
    from custom_components.voip_stack.ha.composition.routing.ring_group_fork import build_offer_candidates

    session = CallSession("one-account", 1)
    sip_ready, browser_committed = asyncio.Event(), asyncio.Event()
    closed, committed = [], []
    attempts = [SimpleNamespace(candidate_id=f"sip:{index}", endpoint_id="sip:shared", tier=0, order=index,
        client=SimpleNamespace(dialog_ids=SimpleNamespace(call_id=f"dialog-{index}"))) for index in range(2)]
    browser = BrowserLeg("shared", "sip:shared", "Shared", "")
    async def dial_sip(_attempt):
        await sip_ready.wait()
        return DialOutcome(DialDisposition.ANSWERED)
    async def close_sip(attempt, mode):
        closed.append((attempt.candidate_id, mode))
    def browser_candidate(leg):
        async def ready():
            return DialOutcome(DialDisposition.ANSWERED)
        async def close(mode):
            closed.append(("browser:shared", mode))
        return DialCandidate("browser:shared", ready, close, endpoint_id=leg.endpoint_id)
    candidates, payloads = build_offer_candidates(attempts=attempts, browser_legs=[browser],
        preflight_failures=[], dial_sip=dial_sip, close_sip=close_sip, browser_candidate=browser_candidate)
    assert {candidate.endpoint_id for candidate in candidates} == {"sip:shared"}
    assert payloads["browser:shared"] is browser
    def commit(candidate, _outcome):
        committed.append(candidate.candidate_id)
        if candidate.candidate_id == "browser:shared":
            browser_committed.set()
        return session.live
    controller = DialForkController(session, candidates, overall_timeout=2)
    task = asyncio.create_task(controller.run_all(commit) if retain_all else controller.run(commit))
    await asyncio.wait_for(browser_committed.wait(), 1)
    if retain_all:
        assert not task.done() and committed == ["browser:shared"] and not closed
        sip_ready.set()
        result = await task
        assert {candidate.candidate_id for candidate in result.answered} == {"sip:0", "sip:1", "browser:shared"}
        assert not closed
    else:
        result = await task
        assert result.winner.candidate_id == "browser:shared"
        assert {identity for identity, _mode in closed} == {"sip:0", "sip:1"}
        assert committed == ["browser:shared"]


async def test_normal_ring_group_adapts_into_the_same_offer_builder(monkeypatch):
    import asyncio
    from custom_components.voip_stack.ha.composition.routing import ring_group_fork
    calls = []
    implementation = ring_group_fork.build_offer_candidates
    def observe(**kwargs):
        calls.append(kwargs)
        return implementation(**kwargs)
    monkeypatch.setattr(ring_group_fork, "build_offer_candidates", observe)
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("offered-account", state="ringing", owner="router")
    future = asyncio.get_running_loop().create_future()
    candidates, _payloads, attempt = ring_group_fork.build_ring_group_fork(
        sip_port=5060, session=session, document_current=lambda _: False,
        prepare_browser=None, route_future=future, attempts=[], browser_legs=[], preflight_failures=[])
    assert len(calls) == 1
    assert len(candidates) == 1 and candidates[0].control
    await candidates[0].close(None)
    await attempt.close()
    await registry.shutdown()


async def test_resolved_browser_endpoint_uses_the_shared_live_documents_without_roster(hass, routing):
    from custom_components.voip_stack.ha.composition.routing.endpoint_dialing import EndpointDialer
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
    from custom_components.voip_stack.pbx.plan.peer import Peer
    from .browser_document_test_inputs import connect_browser

    runtime, _events = routing
    browser = PhoneEndpoint(endpoint_id="rowless-browser", name="Card", username="card",
                            kind=EndpointKind.BROWSER, availability=EndpointAvailability.AVAILABLE)
    runtime.endpoints.register(browser)
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    dialer = EndpointDialer(hass=hass, local_ip="127.0.0.1", config={}, route_resolver=resolver,
                          sip_uri_transport=lambda _: "UDP", enable_reused_tcp_connection=lambda *_: False)
    assert dialer.browser_legs_for_member("card", [], []) == ()
    assert dialer.browser_legs_for_endpoint(browser, "card") == ()
    contact = connect_browser(runtime, browser.endpoint_id)
    resolved, = dialer.browser_legs_for_endpoint(browser, "card")
    assert resolved.endpoint_id == browser.endpoint_id and resolved.member == "card"
    assert resolved.presence_record is contact and resolved.media_client_id == contact.document_id
    peer = Peer(name="card", host="", endpoint_id=browser.endpoint_id)
    ordinary, = dialer.browser_legs_for_member("card", [peer], [])
    assert ordinary == resolved
    assert dialer.browser_legs_for_endpoint(None, "missing") == ()
    managed = PhoneEndpoint(endpoint_id="sip:managed", name="Account", username="managed",
                            kind=EndpointKind.SIP_ACCOUNT, availability=EndpointAvailability.AVAILABLE)
    runtime.endpoints.register(managed)
    assert dialer.browser_legs_for_endpoint(managed, "managed") == ()
    connect_browser(runtime, managed.endpoint_id)
    managed_leg, = dialer.browser_legs_for_endpoint(managed, "managed")
    assert managed_leg.endpoint_id == managed.endpoint_id


@pytest.mark.parametrize("with_policy", [True, False])
async def test_registered_group_member_respects_account_availability_by_internal_id(account_registry, with_policy):
    from custom_components.voip_stack.ha.composition.routing import group_candidates as groups
    from custom_components.voip_stack.ha.composition.routing.live_account import _registered_entry
    from tests.support.live_account import LiveAccountFixture

    registered = LiveAccountFixture()
    registrar = registered.registrar
    row = _registered_entry(registrar, registered.row, registrar.registered_contacts("desk"))
    registry, directory = account_registry
    directory.register(PhoneEndpoint("phone", "Desk", EndpointKind.SIP_ACCOUNT, username="desk",
                                     availability=EndpointAvailability.OFFLINE, presence_away=True))
    runtime = groups.GroupCandidateRuntime(registry, directory, lambda *_: (), registered.prepare)

    async def prepare():
        result = groups.GroupCandidates()
        await groups.async_prepare_account_candidates(result, runtime, call_id="incoming",
            members=["phone"], peers=[], roster_entries=[row], local_name="Caller",
            ring_policy=groups.RingPolicy() if with_policy else None)
        return result

    offline = await prepare()
    registered.prepare.assert_not_called()
    assert not offline.claims and not offline.attempts
    if with_policy:
        assert offline.preflight_failures[0][1:3] == ("phone", groups.DialDisposition.UNAVAILABLE)
    assert registered.registrar.registered_contacts("desk") == (registered.binding,)
    directory.update("phone", availability=EndpointAvailability.AVAILABLE, presence_away=False)
    online = await prepare()
    assert len(online.attempts) == 1
    assert str(online.attempts[0].uri) == registered.binding.contact_uri
