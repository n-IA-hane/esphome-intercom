"""Shared LegDriver behavior at controlled transport boundaries.

SIP and Web are the production drivers. Their remote transports are fixtures;
this suite does not claim SIP interoperability, HTTP authorization or Chromium
qualification. Those remain the separate ingress suites.
"""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import bind_document_audio


from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from tests.support.module_loader import load_voip_stack_module
from tests.support.reference_driver import MemoryRelay, PortDriver, ReferencePort


runtime = load_voip_stack_module("pbx.runtime.registry")
sessions = load_voip_stack_module("pbx.call.session")
phases = load_voip_stack_module("pbx.call.phases")
termination = load_voip_stack_module("pbx.call.termination")
causes = load_voip_stack_module("pbx.call.causes")
contract = load_voip_stack_module("pbx.call.leg_driver")
media_caps = load_voip_stack_module("pbx.call.media_capabilities")
sip = load_voip_stack_module("drivers.sip.sip_participation_driver")
web = load_voip_stack_module("drivers.ws.web_participation_driver")
frames = load_voip_stack_module("drivers.ws.frame_audio_port")
formats = load_voip_stack_module("core.audio_format")


class SipSignalingBoundary:
    """Only the remote I/O consumed by the tested SIP hooks."""

    def __init__(self):
        self.dialog = None
        self.audio_media = None
        self.participation_media = None
        self.digits = []

    async def send_dtmf_info(self, digit, *, duration_ms):
        self.digits.append((digit, duration_ms))
        return True


class DocumentSourceBoundary:
    """A previously admitted source; no fabricated HA grant or admission."""

    def __init__(self, driver, port):
        self.driver, self.session, self.audio_leg = driver, driver.session, port
        self.leg = driver.leg
        self.call = SimpleNamespace(caller_endpoint_id=driver.endpoint_id, caller_media_owner_id=driver.leg.media_client_id)
        self.media = {"frame_audio": port}
        self.media_capabilities = media_caps.SourceMediaCapabilities(
            (port.input_format,), (port.output_format,))
        self.moves = []

    def reparent(self, session):
        self.moves.append(session)
        self.session = session


@dataclass
class DriverCase:
    technology: str
    registry: object
    session: object
    leg: object
    driver: object
    port: object
    wire: object = None
    source: object = None

    @property
    def closes(self):
        return self.port.closes if self.technology == "reference" else self.port.close.await_count


def participant(registry, session, technology, *, leg_id="participant", bind=True):
    from tests.permanent_media_support import sip_leg_ports
    if technology in {"reference", "web"}:
        leg_id = f"{'browser' if technology == 'web' else 'local'}:{leg_id}"
    wire = SipSignalingBoundary() if technology == "sip" else None
    registry.observe_leg(session.call_id, leg_id, kind=LegKind.SIP, role="caller", endpoint_id="desk",
        state="ringing", bind_signaling=SipClientBinding(wire))
    leg = session.legs[leg_id]
    if technology == "reference":
        driver = PortDriver(registry, session, leg)
        port = driver.port
    elif technology == "sip":
        driver = sip.SipLegDriver(sip_leg_ports(registry), registry, session, leg,
            local_ip=lambda: "127.0.0.1", incoming_invite=lambda _call: None)
        from tests.accepted_sip_test_inputs import accepted_sip_client
        from tests.permanent_media_support import make_memory_audio_leg
        port = make_memory_audio_leg(accepted_sip_client(leg_id).dialog)
        port.close = AsyncMock(wraps=port.close)
    else:
        driver = web.WebLegDriver(None, registry, session, leg)
        port = frames.FrameAudioPort(input_format=formats.AudioFormat(48000, "s16le", 1, 10),
            output_format=formats.AudioFormat(48000, "s16le", 1, 20))
        port.close = AsyncMock(wraps=port.close)
        bind_document_audio(leg, port)
    leg.bind_driver(driver)
    source = None
    if technology == "web":
        source = DocumentSourceBoundary(driver, port)
        driver.bind_source(source)
    if bind:
        registry.attach_leg_media(session.call_id, leg_id, "audio", port)
    return DriverCase(technology, registry, session, leg, driver, port, wire, source)


@pytest_asyncio.fixture(params=("reference", "sip", "web"))
async def case(request):
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("driver-call", state="ringing")
    result = participant(registry, session, request.param)
    try:
        yield result
    finally:
        await registry.shutdown()


def test_permanent_identity_and_current_owner(case):
    driver, leg = case.driver, case.leg
    assert driver.current() and driver.leg_id == leg.leg_id
    assert driver.endpoint_id == "desk" and leg.driver is driver
    assert leg.bind_driver(driver) is driver
    with pytest.raises(RuntimeError, match="permanent driver"):
        leg.bind_driver(PortDriver(case.registry, case.session, leg))
    assert leg.driver is driver
    removed = case.registry.remove_leg(case.session.call_id, leg.leg_id)
    assert removed is leg and not driver.current()
    with pytest.raises(RuntimeError, match="ended or moved"):
        driver.require_current()
    # Restore the captured leg through the registry so teardown still owns it.
    case.session.add_leg(leg)
    case.registry.leg_index[leg.leg_id] = case.session.call_id
    assert driver.current() and leg.driver is driver


def test_journal_revokes_the_first_driver_binding_even_if_leg_and_call_survive(case):
    from tests.permanent_media_support import sip_leg_ports
    registry, session = case.registry, case.session
    staged_leg = registry.add_leg(session.call_id, "existing-unbound-leg", kind=LegKind.SIP, role="caller", state="ringing")
    if case.technology == "sip":
        obsolete = sip.SipLegDriver(sip_leg_ports(registry), registry, session, staged_leg,
            local_ip=lambda: "127.0.0.1", incoming_invite=lambda _wire: None)
    elif case.technology == "web":
        obsolete = web.WebLegDriver(None, registry, session, staged_leg)
    else:
        obsolete = PortDriver(registry, session, staged_leg)
    assert staged_leg.driver is None and not obsolete.current()
    with pytest.raises(ValueError, match="abort publication"):
        with sessions.SessionHandoff(registry, session):
            staged_leg.bind_driver(obsolete)
            assert obsolete.current()
            raise ValueError("abort publication")
    assert session.legs[staged_leg.leg_id] is staged_leg and staged_leg.driver is None
    successor = staged_leg.bind_driver(PortDriver(registry, session, staged_leg))
    assert successor.current() and not obsolete.current()
    with pytest.raises(RuntimeError, match="ended or moved"):
        obsolete.require_current()
    assert case.driver.current()


def test_answered_tracks_adopted_leg_phase(case):
    assert not case.driver.answered
    case.registry.observe_leg(case.session.call_id, case.leg.leg_id,
        kind=LegKind.SIP, role="caller", state="in_call")
    assert case.driver.answered and case.leg.phase is phases.LegPhase.ANSWERED
    case.registry.observe_leg(case.session.call_id, case.leg.leg_id,
        kind=LegKind.SIP, role="caller", state="held")
    assert case.driver.answered and case.leg.phase is phases.LegPhase.HELD


@pytest.mark.asyncio
async def test_retained_answered_sip_driver_preserves_committed_membership_facts():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("retained-driver", state="in_call", owner="bridge",
        caller="Retained peer", callee="New recipient")
    retained = participant(registry, session, "sip")
    registry.observe_leg(session.call_id, retained.leg.leg_id, kind=LegKind.SIP, role="caller", state="in_call")
    session.answer_committed = True
    previous, control = session.committed_state, session.control
    records = []
    registry.subscribe_committed(records.append)
    try:
        # Completion is idempotent for this already answered participation.
        # It needs neither a new wire answer nor the former source contract.
        result = await retained.driver.answer(connected_party="Stale recipient",
            route_kind="old_route")
        assert result.committed and not result.response_sent
        assert session.committed_state is previous and not records
        assert session.control is control and session.owner == "bridge"
        assert (session.caller, session.callee) == ("Retained peer", "New recipient")
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_document_source_rejects_equal_endpoint_across_calls_and_restores_only_its_descriptor():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    first = registry.upsert("first-document-call", state="calling")
    second = registry.upsert("second-document-call", state="calling")
    original = participant(registry, first, "web", leg_id="first-leg")
    other = participant(registry, second, "web", leg_id="other-leg")
    driver = original.driver
    try:
        assert other.driver.endpoint_id == driver.endpoint_id
        with pytest.raises(RuntimeError, match="different participation"):
            driver.bind_source(other.source)
        assert driver.bound_source is original.source

        # The grant/Leg and audio port all survive; one descriptor is replaced.
        staged = DocumentSourceBoundary(driver, original.port)
        successor = DocumentSourceBoundary(driver, original.port)
        with pytest.raises(ValueError, match="abort publication"):
            with sessions.SessionHandoff(registry, first):
                driver.bind_source(staged)
                assert driver.bound_source is staged
                raise ValueError("abort publication")
        assert driver.bound_source is original.source
        driver.bind_source(staged)
        driver.bind_source(successor)
        driver.restore_document_source(original.source, withdrawn_descriptor=staged.media)
        assert driver.bound_source is successor
        driver.restore_document_source(original.source, withdrawn_descriptor=successor.media)
        assert driver.bound_source is original.source
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_failed_document_source_acquisition_leaves_the_exact_grant_available_for_retry():
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from tests.browser_document_test_inputs import connect_browser
    from tests.permanent_media_support import attach_runtime

    registry = runtime.CallRegistry(allow_dark_sessions=True)
    hass = SimpleNamespace(data={})
    entry = attach_runtime(hass, registry, compose_drivers=True)
    registry.bind_endpoint_registry(entry.endpoints)
    session = registry.upsert("document-source-retry", state="calling")
    entry.endpoints.register(PhoneEndpoint("desk", "Desk", kind=EndpointKind.BROWSER))
    connect_browser(entry, "desk", document_id="admitted-tab")
    admission = prepare_document_endpoint(hass, session, "desk", "admitted-tab")
    leg, driver = admission.leg, admission.leg.driver
    owner, grant = leg.media, session.controllers.document_grant_for(leg.leg_id)
    try:
        # Descriptor, grant and permanent driver survive a lost media owner.
        leg.media = None
        with pytest.raises(RuntimeError, match="source changed"):
            driver.document_source()
        assert driver.bound_source is None and "invite" not in admission.descriptor
        leg.media = owner
        # Corrupt diagnostic text must never become camera authorization.
        admission.descriptor["camera_send_authorized"] = "false"
        with pytest.raises(ValueError, match="authorization must be boolean"):
            driver.document_source()
        assert driver.bound_source is None and "invite" not in admission.descriptor
        admission.descriptor["camera_send_authorized"] = False
        source = driver.document_source()
        assert source.leg is leg and source.audio_leg is admission.audio
        assert source.media is admission.descriptor and source.invite is admission.descriptor["invite"]
        assert source.validate() is session and driver.document_source() is source
        assert session.controllers.document_grant_for(leg.leg_id) is grant
    finally:
        leg.media = owner
        await registry.shutdown()
        entry.browser_documents.close()


@pytest.mark.asyncio
async def test_document_progress_is_observed_without_reversing_an_accepted_answer():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("progress-call", state="calling")
    document = participant(registry, session, "web")
    try:
        registry.observe_leg(session.call_id, document.leg.leg_id,
            kind=LegKind.SIP, role="caller", state="connecting")
        await document.driver.indicate("ringing")
        assert document.leg.state == "remote_ringing"
        assert document.leg.phase is phases.LegPhase.RINGING
        registry.observe_leg(session.call_id, document.leg.leg_id,
            kind=LegKind.SIP, role="caller", state="in_call")
        await document.driver.indicate("ringing")
        await document.driver.indicate("progress")
        assert document.leg.state == "in_call" and document.driver.answered
        assert document.leg.media.audio is document.port
        assert not document.port.closed
    finally:
        await registry.shutdown()


def test_permanent_media_binding_rejects_transport_replacement(case):
    owner = case.leg.media
    assert owner.audio is case.port
    assert case.registry.attach_leg_media(case.session.call_id,
        case.leg.leg_id, "audio", case.port) is owner
    replacement = ReferencePort()
    with pytest.raises(RuntimeError, match="replace its transport"):
        case.registry.attach_leg_media(case.session.call_id,
            case.leg.leg_id, "audio", replacement)
    assert case.leg.media is owner and owner.audio is case.port
    assert not owner.closed and not case.port.closed
    if case.wire is not None:
        assert case.wire.audio_media is case.port


def test_media_binding_joins_outer_rollback(case):
    other = participant(case.registry, case.session, case.technology,
        leg_id="rollback-participant", bind=False)
    with pytest.raises(ValueError, match="outer publication failed"):
        with sessions.SessionHandoff(case.registry, case.session):
            owner = case.registry.attach_leg_media(case.session.call_id,
                other.leg.leg_id, "audio", other.port)
            assert other.leg.media is owner and owner.audio is other.port
            if other.wire is not None:
                assert other.wire.audio_media is other.port
            raise ValueError("outer publication failed")
    assert other.leg.media is None
    assert case.registry.get_leg_media(case.session.call_id, other.leg.leg_id) is None
    assert not other.port.closed, "The preparer still owns its uncommitted allocation"
    if other.wire is not None:
        assert other.wire.audio_media is None


def test_reparent_moves_exact_driver_leg_and_media_owner(case):
    target = case.registry.upsert("retained-call", state="ringing")
    old_identity = case.leg.media.identity
    owner = case.leg.media
    with pytest.raises(RuntimeError, match="membership owner"):
        case.driver.reparent(target)
    case.registry.move_participation(case.session, target, case.leg)
    assert case.leg.driver is case.driver and case.driver.session is target
    assert case.driver.current() and target.legs[case.leg.leg_id] is case.leg
    assert case.leg.leg_id not in case.session.legs
    assert case.registry.media_legs[owner.identity] is owner
    if owner.identity != old_identity:
        assert old_identity not in case.registry.media_legs
    assert case.registry.get_leg_media(target.call_id, case.leg.leg_id) is owner
    assert owner.audio is case.port and not case.port.closed
    if case.source is not None:
        assert case.source.session is target and case.source.moves == [target]


@pytest.mark.asyncio
async def test_hangup_closes_once_and_old_driver_cannot_end_reused_identity(case):
    intent = termination.TerminationIntent(causes.TerminalReason.LOCAL_HANGUP)
    await case.driver.hangup(intent)
    assert not case.driver.current() and case.leg.closed
    assert case.port.closed and case.closes == 1
    successor = participant(case.registry, case.session, case.technology)
    assert successor.driver.current() and not successor.port.closed
    with pytest.raises(RuntimeError, match="ended or moved"):
        await case.driver.hangup(intent)
    await case.leg.close("late cleanup")
    assert successor.driver.current() and successor.leg.media.audio is successor.port
    assert not successor.port.closed and case.closes == 1
    assert case.registry.get_leg_media(case.session.call_id, successor.leg.leg_id) is successor.leg.media


@pytest.mark.asyncio
async def test_dtmf_uses_driver_transport_and_rejects_stale_participant(case):
    supported = case.technology != "web"
    assert (contract.DriverCapability.DTMF in case.driver.capabilities) is supported
    assert await case.driver.send_dtmf("5", duration_ms=180) is supported
    if supported:
        digits = case.wire.digits if case.wire is not None else case.port.digits
        assert digits == [("5", 180)]
    else:
        assert isinstance(case.port, frames.FrameAudioPort)
        assert case.port.tx_packets == 0 and case.port.queued_pcm_frames == 0
    await case.driver.hangup(termination.TerminationIntent(causes.TerminalReason.LOCAL_HANGUP))
    with pytest.raises(RuntimeError, match="ended or moved"):
        await case.driver.send_dtmf("6", duration_ms=240)
    if supported:
        assert digits == [("5", 180)]
    else:
        assert case.port.tx_packets == 0 and case.port.queued_pcm_frames == 0


def test_declared_capabilities_and_media_formats(case):
    values = case.driver.capabilities
    assert isinstance(values, frozenset)
    assert all(isinstance(value, contract.DriverCapability) for value in values)
    assert {contract.DriverCapability.ANSWER, contract.DriverCapability.APPLICATION,
        contract.DriverCapability.INDICATE} <= values
    assert (contract.DriverCapability.DTMF in values) == (case.technology != "web")
    assert (contract.DriverCapability.REFER in values) == (case.technology == "sip")
    assert (contract.DriverCapability.VIDEO in values) == (case.technology != "reference")
    if case.technology == "sip":
        # A controlled negotiated-source boundary; no SDP or RTP claim.
        case.driver._source = SimpleNamespace(audio_leg=case.port,
            invite=SimpleNamespace(video_format=None, local_video_format=None))
    supported = case.driver.media_capabilities
    assert supported.audio_send == (case.port.input_format,)
    assert supported.audio_receive == (case.port.output_format,)
    assert supported.video_direction == "inactive"


@pytest.mark.asyncio
async def test_sip_confirmed_dialog_can_precede_common_answered_phase():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("confirmed-sip-call", state="ringing")
    item = participant(registry, session, "sip", bind=False)
    assert item.leg.phase is phases.LegPhase.RINGING and not item.driver.answered
    item.wire.dialog = object()
    assert item.driver.answered
    item.wire.dialog = None
    assert not item.driver.answered
    await registry.shutdown()


@pytest.mark.asyncio
async def test_reference_application_stages_consumer_without_call_policy():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("reference-application", state="ringing")
    item = participant(registry, session, "reference")
    old = MemoryRelay(item.port)
    old.media_connection.commit()
    publications = []
    prepared = await item.driver.prepare_application(lambda: None)
    item.port.dispatch(b"before", None)
    assert old.received == [b"before"] and prepared.media.received == []
    assert not session.answer_committed and item.driver.answers == 0
    with sessions.SessionHandoff(registry, session):
        prepared.commit(publish=publications.append)
    item.port.dispatch(b"after", None)
    assert publications == [prepared.media] and prepared.media.received == [b"after"]
    assert old.received == [b"before"] and not session.answer_committed
    await prepared.rollback()
    item.port.dispatch(b"restored", None)
    assert old.received == [b"before", b"restored"] and item.driver.current()
    await registry.shutdown()

@pytest.mark.asyncio
async def test_document_retirement_completions_follow_the_exact_websocket_release():
    from tests.permanent_media_support import attach_runtime
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner

    registry = runtime.CallRegistry(allow_dark_sessions=True)
    hass = SimpleNamespace(data={})
    entry = attach_runtime(hass, registry)
    session = registry.upsert("document-retirement", state="in_call")
    document = participant(registry, session, "web")
    from custom_components.voip_stack.ha.media.document import HADocumentServices
    document.driver.services = HADocumentServices(hass, entry)
    document.leg.media_client_id = "captured-tab"
    lease = MediaWebSocketOwner(client_id="captured-tab")
    owner_key = f"{document.driver.endpoint_id}|{session.call_id}"
    entry.media.owners_for("audio")[owner_key] = lease
    retirement = document.driver.prepare_retirement()
    observed = []
    async def first():
        observed.append(("first", document.leg.closed, document.port.closed))
    async def second():
        observed.append(("second", document.leg.closed, document.port.closed))
    try:
        with sessions.SessionHandoff(registry, session):
            retirement.commit()
        retirement.retire(after=first)
        retirement.retire(after=first)
        retirement.retire(after=second)
        assert lease.handoff_requested.is_set() and not lease.released.is_set()
        assert not observed and not document.port.closed
        successor = MediaWebSocketOwner(client_id="new-tab")
        entry.media.owners_for("audio")[owner_key] = successor
        lease.released.set()
        await retirement.close()
        assert observed == [("first", True, True), ("second", True, True)]
        assert entry.media.owners_for("audio")[owner_key] is successor
        assert not successor.handoff_requested.is_set()
    finally:
        lease.released.set()
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["reattach", "reparent", "replacement", "application", "unanswered", "hangup"])
async def test_web_audio_resume_deadline_belongs_to_the_detached_participation(event):
    import asyncio
    from tests.support.virtual_clock import VirtualClock

    registry = runtime.CallRegistry(allow_dark_sessions=True)
    clock = registry.clock = VirtualClock()
    session = registry.upsert("resume-call", state="ringing")
    item = participant(registry, session, "web")
    try:
        if event != "unanswered":
            registry.observe_leg(session.call_id, item.leg.leg_id,
                kind=LegKind.SIP, role="caller", state="in_call")
        tasks = set(session.tasks)
        item.driver.audio_detached(item.port)
        expiry, = session.tasks - tasks
        await asyncio.sleep(0)
        clock.advance(web.AUDIO_RESUME_SECONDS - .1)
        await asyncio.sleep(0)
        assert session.live
        if event == "reattach":
            item.driver.audio_attached()
            # A second disconnect immediately gets its full own interval.
            item.driver.audio_detached(item.port)
        elif event == "reparent":
            target = registry.upsert("moved", state="ringing")
            registry.move_participation(session, target, item.leg)
        elif event == "replacement":
            item.leg.media_client_id = "another-document"
        elif event == "application":
            session.install_conversation_control()
        elif event == "hangup":
            await registry.terminate_call_wait(session.call_id, reason=causes.TerminalReason.LOCAL_HANGUP)
        clock.advance(.2)
        await asyncio.wait_for(asyncio.gather(expiry, return_exceptions=True), 1)
        assert not session.task_failure_count
        if event == "application":
            await asyncio.wait_for(session.terminated.wait(), 1)
            assert session.terminal_reason == causes.TerminalReason.MEDIA_ERROR
        elif event == "hangup":
            assert session.terminal_reason == causes.TerminalReason.LOCAL_HANGUP
        else:
            assert session.live and item.driver.current()
            if event == "reattach":
                clock.advance(web.AUDIO_RESUME_SECONDS)
                await asyncio.wait_for(session.terminated.wait(), 1)
                assert session.terminal_reason == causes.TerminalReason.MEDIA_ERROR
    finally:
        await registry.shutdown()
    assert not clock.pending
