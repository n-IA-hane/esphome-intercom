"""Replacement admission keeps the actual live browser participation.

These tests use the real session, registry, claims and replacement membership.
The browser admission tests stop before media preparation; they open no sockets
and do not stand in for the native HA/Chromium handoff witness.
"""

import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest


pytestmark = pytest.mark.unit


@pytest.fixture
def replacement_modules(monkeypatch):
    package_name = "voip_stack_browser_replacement_participant_test"
    package = ModuleType(package_name)
    package.__path__ = [str(Path(__file__).resolve().parents[1]
                           / "custom_components" / "voip_stack")]
    monkeypatch.setitem(sys.modules, package_name, package)

    def install(name, **values):
        module = ModuleType(f"{package_name}.{name}")
        module.__dict__.update(values)
        monkeypatch.setitem(sys.modules, module.__name__, module)

    def forbidden_allocation(*_args, **_kwargs):
        raise AssertionError("The rejected participant reached media allocation")

    install("call_projection", publish_phone_projection=lambda *_args, **_kwargs: None)
    install("media_ports", allocate_sip_rtp_port=forbidden_allocation,
            reserve_sip_video_media=forbidden_allocation)
    install("media_reservation", release_media_reservation=lambda _descriptor: None)
    install("endpoint_lifecycle", call_registry=lambda hass: hass.calls)
    install("sip_runtime", sip_servers=lambda _hass: ())
    records = importlib.import_module(f"{package_name}.sip_server_state")
    install("sip_listener", SipInviteResult=records.SipInviteResult)
    modules = SimpleNamespace(**{name: importlib.import_module(f"{package_name}.{name}")
        for name in ("endpoint_session", "endpoint_registry", "phone_endpoint",
                     "pbx_runtime", "call_replaces", "browser_replacement")})
    yield modules
    for name in tuple(sys.modules):
        if name.startswith(package_name + "."):
            monkeypatch.delitem(sys.modules, name, raising=False)


def conversations(modules, *, history="closed", duplicate=False):
    sessions = modules.endpoint_session
    phones = modules.phone_endpoint
    directory = modules.endpoint_registry.EndpointRegistry()
    directory.register(phones.PhoneEndpoint(endpoint_id="browser", name="Browser",
        kind=phones.EndpointKind.BROWSER, availability=phones.EndpointAvailability.AVAILABLE,
        capabilities=frozenset({"audio"})))
    calls = modules.pbx_runtime.SipEndpointRuntime(allow_dark_sessions=True)
    calls.bind_endpoint_registry(directory)
    original = calls.upsert("C1", state="in_call", owner="bridge")
    source = original.add_leg(sessions.CallLeg("old-source", sessions.LegKind.SIP,
        phase=sessions.LegPhase.ANSWERED, dialog=SimpleNamespace(
            dialog_ids=SimpleNamespace(call_id="old-source", local_tag="local", remote_tag="remote"),
            dialog=object(), incoming_refer_dialog=None, _incoming_refer_task=None, _closing=False)))
    consultation = calls.upsert("C2", state="in_call", owner="bridge",
                                dest_endpoint_id="browser")
    historic = consultation.add_leg(sessions.CallLeg("browser:history", sessions.LegKind.BROWSER,
        endpoint_id="browser", phase=(sessions.LegPhase.CLOSING if history == "closing"
            else sessions.LegPhase.ANSWERED if history == "sip_backed" else sessions.LegPhase.CLOSED),
        dialog=object() if history == "sip_backed" else None))
    active = consultation.add_leg(sessions.CallLeg("browser:current", sessions.LegKind.BROWSER,
        endpoint_id="browser", phase=sessions.LegPhase.ANSWERED, state="in_call"))
    if duplicate:
        consultation.add_leg(sessions.CallLeg("browser:duplicate", sessions.LegKind.BROWSER,
            endpoint_id="browser", phase=sessions.LegPhase.ANSWERED, state="in_call"))
    assert calls.claim_endpoint(consultation.call_id, "browser", role="destination")
    descriptor = {"endpoint_id": "browser", "media_client_id": "answered-document"}
    calls.own_resource(consultation.call_id, "softphone_media:C2", descriptor, lambda _reason: None)
    grant = modules.call_replaces.ReplacementGrant(original, consultation, "retained-source", None)
    grant.attach()
    invite = SimpleNamespace(call_id="new-wire", trunk_id="")
    return SimpleNamespace(calls=calls, original=original, consultation=consultation,
        source=source, historic=historic, active=active, grant=grant, invite=invite,
        hass=SimpleNamespace(calls=calls), runtime=SimpleNamespace(sip=calls, endpoints=directory))


class PreparationReached(Exception):
    """Stop before socket/media allocation while observing the admitted object."""


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["closed", "closing", "sip_backed"])
async def test_browser_replacement_selects_live_participant_after_history(
    replacement_modules, monkeypatch, history,
):
    modules = replacement_modules
    context = conversations(modules, history=history)
    selected = []

    def prepare(_hass, _runtime, _invite, _grant, destination):
        selected.append(destination)
        raise PreparationReached

    monkeypatch.setattr(modules.call_replaces, "ReplacementParticipants", prepare)
    try:
        with pytest.raises(PreparationReached):
            await modules.browser_replacement.prepare_browser_replacement(
                context.hass, context.runtime, context.invite, "127.0.0.1",
                context.consultation, context.grant)
        assert selected == [context.active]
        assert context.consultation.legs[context.historic.leg_id] is context.historic
        assert context.consultation.legs[context.active.leg_id] is context.active
        assert context.runtime.endpoints.require("browser").active_call_id == "C2"
        assert not context.original.absorbed_call_ids
    finally:
        await context.calls.shutdown()


@pytest.mark.asyncio
async def test_browser_replacement_rejects_ambiguous_live_participants_before_preparation(
    replacement_modules, monkeypatch,
):
    modules = replacement_modules
    context = conversations(modules, duplicate=True)

    def forbidden_preparation(*_args):
        raise AssertionError("An ambiguous participant reached preparation")

    monkeypatch.setattr(modules.call_replaces, "ReplacementParticipants", forbidden_preparation)
    try:
        result = await modules.browser_replacement.prepare_browser_replacement(
            context.hass, context.runtime, context.invite, "127.0.0.1",
            context.consultation, context.grant)
        assert result.status == 488
        assert not context.grant.current() and not context.grant.pending_call_id
        assert context.runtime.endpoints.require("browser").active_call_id == "C2"
        assert context.original.live and context.consultation.live
        assert not context.original.absorbed_call_ids
    finally:
        await context.calls.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["closing", "closed"])
async def test_prepared_replacement_rejects_destination_retirement_without_moving_calls(
    replacement_modules, phase,
):
    modules = replacement_modules
    context = conversations(modules)
    participants = modules.call_replaces.ReplacementParticipants(context.hass, context.runtime,
        context.invite, context.grant, context.active)
    participants.stage()
    try:
        participants.validate()
        context.active.phase = modules.endpoint_session.LegPhase(phase)
        for action in (participants.validate, participants.commit):
            with pytest.raises(RuntimeError, match="replacement dialog ownership changed"):
                action()
        assert context.original.legs[context.source.leg_id] is context.source
        assert not context.original.retired_signaling_ids
        assert not context.original.absorbed_call_ids
        assert not context.consultation.absorbed_into_call_id
        assert context.consultation.legs[context.active.leg_id] is context.active
        assert context.runtime.endpoints.require("browser").active_call_id == "C2"
        assert context.original.live and context.consultation.live
    finally:
        await participants.rollback()
        assert context.invite.call_id not in context.original.legs
        await context.calls.shutdown()
