"""Protocol-free driver and media boundaries for common-core conformance.

This test transport owns bytes, captured consumers and completion gates only.
Plan selection, Call publication, membership, rollback and retirement policy
remain production implementations. It neither imports nor simulates HA/SIP.
"""

from __future__ import annotations

import asyncio

from custom_components.voip_stack.pbx.call.leg_driver import DriverCapability
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call import media_capabilities as capabilities
from custom_components.voip_stack.pbx.bridge import media_leg as media
from custom_components.voip_stack.pbx.call import participation as leg_ownership
from custom_components.voip_stack.pbx.bridge import participation
from custom_components.voip_stack.pbx.bridge.video import ConnectionVideoUpgrade
from custom_components.voip_stack.core import audio_format as formats, transactions
from custom_components.voip_stack.pbx.call.answer import AnswerCommitResult
from custom_components.voip_stack.pbx.call.retirement import RetirementActions
from custom_components.voip_stack.pbx.runtime import registry as runtime


class ReferencePort(media.MediaPort):
    """Native in-memory frames; no addresses, SDP or socket negotiation."""

    input_format = output_format = formats.AudioFormat(16000, "s16le", 1, 20)

    def __init__(self):
        super().__init__()
        self.digits = []
        self.closes = 0

    def send_dtmf(self, digit, *, duration_ms):
        self.validate_binding()
        self.digits.append((digit, duration_ms))
        return True

    async def close(self):
        if not self.closed:
            self.quiesce()
            self.closed = True
            self.closes += 1


class Gate:
    def __init__(self):
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def wait(self):
        self.entered.set()
        await self.release.wait()


class PortDriver(participation.ParticipantDriver):
    """An in-process port, with no SIP, WS, frame format or HA behavior."""

    capabilities = frozenset({participation.DriverCapability.APPLICATION,
        participation.DriverCapability.ANSWER, participation.DriverCapability.INDICATE,
        participation.DriverCapability.DTMF})

    def __init__(self, registry, session, leg):
        super().__init__(registry, session, leg)
        self.port = ReferencePort()
        self.acquire_gate = self.answer_gate = None
        self.answers = 0
        self.activations = 0
        self.indications = []

    async def acquire_source(self):
        self.require_current()
        if self.acquire_gate is not None:
            await self.acquire_gate.wait()
        return self.port

    async def prepare_answer(self):
        self.require_current()

    def media_source(self):
        self.require_current()
        return self.port

    @property
    def media_capabilities(self):
        return capabilities.SourceMediaCapabilities(
            (self.port.input_format,), (self.port.output_format,))

    def application_context(self):
        self.require_current()
        return {"source_driver": self}

    async def prepare_application(self, on_complete, *, validate_source=None, caller=None):
        self.require_current()
        if validate_source is not None:
            validate_source()
        return PreparedPortApplication(self, on_complete, validate_source)

    async def answer(self, *, connected_party, route_kind, owner=None, media=None):
        self.require_current()
        self.answers += 1
        if self.answer_gate is not None:
            await self.answer_gate.wait()
        self.require_current()
        if not self.session.answer_committed:
            assert self.session.claim_answer(self.session.token, lambda: True)
        self.registry.transition(self.session.call_id, state="in_call", callee=connected_party,
                                 route_kind=route_kind, owner=owner)
        self.registry.observe_leg(self.session.call_id, self.leg_id,
            kind=self.leg.kind, role=self.leg.role, state="in_call", generation=self.session.generation)
        return AnswerCommitResult(True, False)

    async def indicate(self, indication, *, media=None):
        self.require_current()
        if indication not in {"ringing", "progress"}:
            raise ValueError("Unsupported reference progress indication")
        self.indications.append(indication)
        return True

    async def send_dtmf(self, digit, *, duration_ms):
        self.require_current()
        return self.port.send_dtmf(digit, duration_ms=duration_ms)

    def activate_membership(self):
        self.require_current()
        self.activations += 1

    @property
    def advertise_address(self):
        return ""

    def preserve_membership(self, handoff):
        self.require_current()

    def publish_membership(self):
        self.require_current()

    def prepare_retirement(self, *, transaction=None):
        return PortRetirement(self, transaction)


class DocumentPortDriver(PortDriver):
    """Reference port that participates in authenticated document control."""

    capabilities = PortDriver.capabilities | {DriverCapability.DOCUMENT_CONTROL}


class PortRetirement:
    """Driver-side release of an in-process port; no membership policy."""

    def __init__(self, driver, transaction):
        self.driver, self.session, self.leg = driver, driver.session, driver.leg
        self.transaction = transaction
        self.name = f"retired_test_port:{id(self):x}"
        self.committed = False
        self.task = None
        self.actions = RetirementActions()

    def validate(self):
        self.driver.require_current()
        if self.committed:
            raise RuntimeError("The test port already retired")

    def preserve_handoff(self, handoff):
        handoff.preserve(self, "committed")

    def commit(self):
        self.validate()
        leg_ownership.commit_leg_retirement(self.driver.registry, self.session,
            self.leg, self, name=self.name, closer=self.close)
        self.committed = True

    def retire(self, *, after=None) -> None:
        """Drain this exact in-memory participant after common PBX commit."""
        if not self.committed:
            raise RuntimeError("The test port has not retired")
        self.actions.add(after)
        if self.task is None:
            async def finish():
                if self.transaction is not None:
                    await asyncio.shield(self.transaction)
                await self.actions.run(self.close)
            self.task = self.session.create_cleanup_task(finish(), name=self.name)

    async def close(self, reason="forwarded"):
        if (self.committed and self.driver.session is self.session
                and self.session.legs.get(self.leg.leg_id) is not self.leg):
            await self.leg.close(reason)
            self.session.release_resource(self.name, value=self)


class MemoryRelay:
    """Only a pair of media attachments and its captured-resource stop."""

    def __init__(self, *ports):
        self.received = []
        self.prepared_attachments = tuple(
            port.prepare_consumer(self, lambda data, _address: self.received.append(data))
            for port in ports
        )
        self.media_connection = media.MediaConnection(*self.prepared_attachments)
        self.stops = 0
        self.stop_gate = None
        self.stop_error = None
        self.video_upgrade = ConnectionVideoUpgrade()

    async def stop(self):
        self.video_upgrade.close()
        self.stops += 1
        if self.stop_gate is not None:
            await self.stop_gate.wait()
        self.media_connection.detach()
        if self.stop_error is not None:
            raise self.stop_error


class PreparedMemoryBackend:
    """Technical preparation; core owns all Call and membership decisions."""

    def __init__(self, left, right):
        self.relay = MemoryRelay(left, right)
        self.committed = False
        self.rollbacks = 0

    def validate(self):
        self.relay.media_connection.validate()

    def commit(self, *, commit_owner, ownership_sessions):
        transactions.preserve(self, "committed")
        self.relay.media_connection.commit(flush=False)
        self.committed = True
        commit_owner(self.relay)
        self.relay.media_connection.flush()

    async def rollback(self):
        self.rollbacks += 1
        self.relay.media_connection.rollback()
        self.committed = False


class BackendFactory:
    def __init__(self):
        self.gate = None
        self.prepared = []

    async def __call__(self, _session, _left_driver, _right_driver, left, right, *, provisional=False):
        prepared = PreparedMemoryBackend(left, right)
        self.prepared.append(prepared)
        if self.gate is not None:
            await self.gate.wait()
        return prepared


class PreparedPortApplication:
    """One staged test consumer; publication is delegated to the core caller."""

    def __init__(self, driver, on_complete, validate_source):
        self.driver = driver
        self.on_complete = on_complete
        self.validate_source = validate_source
        self.media = MemoryRelay(driver.port)
        self.committed = False

    def validate(self):
        self.driver.require_current()
        if self.validate_source is not None:
            self.validate_source()
        self.media.media_connection.validate()

    def commit(self, *, publish=None):
        self.validate()
        transactions.preserve(self, "committed")
        self.media.media_connection.commit(flush=False)
        self.committed = True
        if publish is not None:
            publish(self.media)
        self.media.media_connection.flush()
        return self.media

    async def rollback(self):
        self.media.media_connection.rollback()
        self.committed = False

    async def retire_previous(self):
        if not self.committed:
            raise RuntimeError("The reference consumer has not committed")




class BrokenDescriptor(dict):
    def get(self, name, default=None):
        if name == "video_requested":
            raise ValueError("descriptor snapshot failed")
        return super().get(name, default)


def connection_fixture(*, separate_calls=False, capture_view_facts=None,
                       source_kind=LegKind.SIP, destination_kind=LegKind.SIP):
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    registry.capture_view_facts = capture_view_facts
    source = registry.upsert("C1", state="ringing")
    destination = registry.upsert("C2", state="ringing") if separate_calls else source
    drivers = []
    for session, leg_id, kind, role in (
        (source, "source", source_kind, "caller"),
        (destination, "destination", destination_kind, "callee"),
    ):
        registry.observe_leg(session.call_id, leg_id, kind=kind, role=role, state="ringing")
        leg = session.legs[leg_id]
        # The immutable leg kind supplies a public diagnostic. Media and
        # membership always go through this same reference driver.
        driver = leg.bind_driver(PortDriver(registry, session, leg))
        registry.attach_leg_media(session.call_id, leg_id, "audio", driver.port)
        drivers.append(driver)
    factory = BackendFactory()
    registry.connection_factory = factory
    return registry, source, destination, *drivers, factory


async def prepare_connection(session, left, right):
    from custom_components.voip_stack.pbx.bridge import connection as connection
    return await connection.prepare_participant_connection(session, left, right)

