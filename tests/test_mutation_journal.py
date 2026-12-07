"""Outer publication owns both facts and the real media consumer swap."""

from custom_components.voip_stack.drivers.ws.participants import bind_document_controller


from dataclasses import dataclass

import pytest

from tests.support.module_loader import load_voip_stack_module

runtime = load_voip_stack_module('pbx.runtime.registry')
view_adapter = load_voip_stack_module("ha.presentation.call_snapshot")
sessions = load_voip_stack_module('pbx.call.session')
media = load_voip_stack_module("pbx.bridge.media_leg")
transactions = load_voip_stack_module("core.transactions")


class BrokenDescriptor(dict):
    """Fault at the actual descriptor serialization boundary."""

    def get(self, name, default=None):
        if name == "video_requested":
            raise ValueError("descriptor publication failed")
        return super().get(name, default)


@dataclass
class Adoption:
    accepted: bool = False


def fixture():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    registry.capture_view_facts = view_adapter.capture_call_view
    session = registry.upsert("transaction", state="ringing", source_endpoint_id="original")
    port = media.MediaPort()
    received = []
    old = port.prepare_consumer(object(), lambda data, _address: received.append(data)).commit()
    return registry, session, port, old, received


@pytest.mark.parametrize("grouped", [False, True])
def test_outer_snapshot_failure_undoes_successful_inner_media_and_fact_commit(grouped):
    registry, session, port, old, received = fixture()
    prepared = port.prepare_consumer(object(), lambda _data, _address: None)
    connection = media.MediaConnection(prepared) if grouped else None
    adoption = Adoption()
    notifications = []
    seen = []
    registry.subscribe_state(seen.append)
    previous_snapshot = session.committed_state
    previous_context = session.event_context.sequence, session.event_context.state
    operation = session.executor.admit("cutover")

    with pytest.raises(ValueError, match="descriptor publication"):
        with registry.state_operation():
            with sessions.SessionHandoff(registry, session):
                transactions.preserve(adoption, "accepted")
                if grouped:
                    connection.commit()
                else:
                    prepared.commit()
                adoption.accepted = True
                operation.commit(lambda: session.update_participants(source_endpoint_id="new"))
                transactions.after_commit(lambda: notifications.append("adopted"))
                session.add_resource("softphone_media:transaction", BrokenDescriptor(), lambda _reason: None)
            # The inner body and exit succeeded; only outer snapshot creation fails.
            assert port.attachment is prepared.attachment and adoption.accepted
            assert notifications == []

    assert port.attachment is old and old.current and not prepared.attachment.current
    assert prepared.committed is None
    if grouped:
        assert connection.attachments == ()
    assert session.participants.source_endpoint_id == "original"
    assert session.resources == [] and operation.current
    assert session.committed_state is previous_snapshot
    assert (session.event_context.sequence, session.event_context.state) == previous_context
    assert not adoption.accepted and notifications == [] and seen == []
    port.dispatch(b"still connected", None)
    assert received == [b"still connected"]


def test_nested_success_releases_waiters_only_after_outer_commit():
    registry, session, port, old, _received = fixture()
    prepared = port.prepare_consumer(object(), lambda _data, _address: None)
    events = []
    with registry.state_operation():
        with sessions.SessionHandoff(registry, session):
            media.MediaConnection(prepared).commit()
            session.update_participants(source_endpoint_id="new")
            transactions.after_commit(lambda: events.append(session.committed_state.topology))
        assert events == []
    assert events == [session.committed_state.topology]
    assert port.attachment is prepared.attachment and not old.current


def test_caught_inner_failure_rolls_back_only_that_scope():
    value = Adoption()
    events = []
    with transactions.MutationJournal():
        transactions.preserve(value, "accepted")
        value.accepted = True
        transactions.after_commit(lambda: events.append("outer"))
        with pytest.raises(RuntimeError, match="inner"):
            with transactions.MutationJournal():
                transactions.preserve(value, "accepted")
                value.accepted = False
                transactions.after_commit(lambda: events.append("inner"))
                raise RuntimeError("inner")
        assert value.accepted and events == []
    assert value.accepted and events == ["outer"]


@pytest.mark.asyncio
async def test_terminal_revocation_cannot_be_undone_by_a_failed_cutover():
    registry, session, port, _old, _received = fixture()
    operation = session.executor.admit("cutover")
    successor = port.prepare_consumer(object(), lambda _data, _address: None)
    with pytest.raises(RuntimeError, match="after termination"):
        with sessions.SessionHandoff(registry, session):
            media.MediaConnection(successor).commit()
            session.claim_termination(sessions.TerminationIntent(sessions.TerminalReason.LOCAL_HANGUP))
            raise RuntimeError("after termination")
    assert session.phase is sessions.SessionPhase.TERMINATING
    assert not operation.current and successor.attachment.current
    await session.start_termination(session.termination_intent)
    assert session.phase is sessions.SessionPhase.TERMINATED


@pytest.mark.asyncio
@pytest.mark.parametrize("publication_failure", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
async def test_participant_move_preserves_driver_task_document_grant_and_media_index(publication_failure, indexed):
    import asyncio
    from contextlib import nullcontext

    participation = load_voip_stack_module("pbx.bridge.participation")
    endpoint_types = load_voip_stack_module("pbx.account.phone_endpoint")
    directory_types = load_voip_stack_module("pbx.account.endpoint_registry")
    frames = load_voip_stack_module("drivers.ws.frame_audio_port")
    from custom_components.voip_stack.core.audio_format import AudioFormat

    registry = runtime.CallRegistry(allow_dark_sessions=True)
    registry.capture_view_facts = view_adapter.capture_call_view
    directory = directory_types.EndpointRegistry()
    directory.register(endpoint_types.PhoneEndpoint("web", "Web", kind="browser"))
    registry.bind_endpoint_registry(directory)
    source = registry.upsert("C2", state="in_call", source_endpoint_id="web")
    target = registry.upsert("C1", state="in_call")
    assert registry.claim_endpoint(source.call_id, "web", role="source")
    observe = registry.add_leg if indexed else registry.observe_leg
    observe(source.call_id, "browser:web:document", kind=sessions.LegKind.BROWSER, role='browser_phone',
        endpoint_id="web", state="in_call")
    leg = source.legs["browser:web:document"]
    original_index = registry.leg_index.get(leg.leg_id)
    leg.media_client_id = "document"
    binding = bind_document_controller(registry, source.call_id, leg_id=leg.leg_id,
        document_id="document", user_id="user")
    format = AudioFormat(16000, frame_ms=20)
    port = frames.FrameAudioPort(input_format=format, output_format=format)
    owner = registry.attach_leg_media(source.call_id, leg.leg_id, "audio", port)
    original_identity = owner.identity
    started = asyncio.Event()
    async def protocol_observer():
        started.set()
        await asyncio.Event().wait()
    task = source.create_task(protocol_observer(), name="test-participant-lifetime")
    class LifetimeProbe(participation.ParticipantDriver):
        @property
        def lifetime_task(self):
            return task

        def reparent(self, session):
            previous = self.session
            super().reparent(session)
            if previous is not session and previous.release_task(task):
                session.own_task(task, name="test-participant-lifetime")
    driver = leg.bind_driver(LifetimeProbe(registry, source, leg))
    await started.wait()
    try:
        error = pytest.raises(ValueError, match="descriptor publication") if publication_failure else nullcontext()
        with error:
            with registry.state_operation():
                with sessions.SessionHandoff(registry, source, target):
                    assert registry.move_participation(source, target, leg) is leg
                    if publication_failure:
                        target.add_resource("softphone_media:C1", BrokenDescriptor(), lambda _reason: None)
                assert target.legs[leg.leg_id] is leg and driver.session is target
        expected, other = (source, target) if publication_failure else (target, source)
        assert expected.legs[leg.leg_id] is leg and leg.leg_id not in other.legs
        assert registry.leg_index.get(leg.leg_id) == (original_index if publication_failure else target.call_id)
        assert driver.session is expected and leg.driver is driver and not task.cancelled()
        assert task in expected.tasks and task not in other.tasks
        assert expected.controllers.document_grant_for(leg.leg_id) is binding.grant
        assert other.controllers.document_grant_for(leg.leg_id) is None
        assert owner.identity == (expected.call_id, leg.leg_id)
        assert registry.media_legs[owner.identity] is owner
        if not publication_failure:
            assert original_identity not in registry.media_legs
            assert not registry.restore_document_controller(binding)
            replacement_port = frames.FrameAudioPort(input_format=format, output_format=format)
            replacement = registry.attach_leg_media(source.call_id, leg.leg_id, "audio", replacement_port)
            await registry.close_leg(target.call_id, leg.leg_id, reason="cancelled")
            assert registry.media_legs[original_identity] is replacement
            assert owner.identity not in registry.media_legs
    finally:
        await registry.shutdown()
