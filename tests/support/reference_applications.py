"""Memory I/O around the production application installer and Call capability."""

import asyncio
from types import SimpleNamespace

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.bridge.attachment_playback import AttachmentPlayback
from custom_components.voip_stack.core.transactions import preserve
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.pbx.application import ApplicationCall, install_application
from custom_components.voip_stack.pbx.call.session import CleanupStage
from custom_components.voip_stack.pbx.call.application_receipt import ApplicationCommitReceipt
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from .reference_driver import PortDriver, Gate as Gate


class MemoryApplicationMedia:
    def __init__(self, driver, complete):
        self.invite = None
        self.application = None
        self.received, self.output, self.observers = [], [], []
        self.transmitted = []
        self.closed = asyncio.Event()
        self._attachment = None
        self.complete = complete
        self.stops = 0
        self.can_receive = True
        self.can_send = True
        self.counters = {"tx_error": 0, "tx_suppressed": 0}
        self.output_playback = AttachmentPlayback(self)
        self.prepared = driver.port.prepare_consumer(self, self._receive)
        self.connection = MediaConnection(self.prepared)

    def _receive(self, pcm, format):
        self.received.append(pcm)
        for callback in tuple(self.observers):
            callback(pcm, format)

    def bind_application(self, application):
        self.application = application

    def observe_pcm(self, callback):
        self.observers.append(callback)
        def remove():
            if callback in self.observers:
                self.observers.remove(callback)
        return remove

    async def play_pcm_stream(self, chunks, *, source_format=None):
        async for chunk in chunks:
            self.output.append(chunk)

    async def drain_output(self):
        self.transmitted.extend(self.output)
        self.output.clear()

    def discard_output(self):
        self.output.clear()

    async def stop(self):
        if not self.closed.is_set():
            self.stops += 1
            self.closed.set()
            self.connection.detach()


class PreparedMemoryApplication:
    def __init__(self, driver, complete, validate):
        self.driver, self.validate_owner = driver, validate
        self.media = MemoryApplicationMedia(driver, complete)
        self.committed = False
        self.rollbacks = 0

    def validate(self):
        self.driver.require_current()
        self.validate_owner()
        self.media.connection.validate()

    def commit(self, *, publish):
        self.validate()
        preserve(self, "committed")
        preserve(self.media, "_attachment", "application")
        self.media.connection.commit(flush=False)
        self.media._attachment = self.media.prepared.attachment
        self.committed = True
        publish(self.media)
        self.media.connection.flush()
        return self.media

    async def rollback(self):
        self.rollbacks += 1
        self.media.connection.rollback()
        await self.media.stop()


class ApplicationDriver(PortDriver):
    def __init__(self, *args):
        super().__init__(*args)
        self.preparations = []
        self.prepare_gate = None

    async def prepare_application(self, complete, *, validate_source, caller=None):
        self.require_current()
        prepared = PreparedMemoryApplication(self, complete, validate_source)
        self.preparations.append(prepared)
        if self.prepare_gate is not None:
            await self.prepare_gate.wait()
        return prepared


class ReferenceApplicationHost:
    """Host composition only; production code decides admission and publication."""

    def __init__(self, session, driver, *, kind="reference", events=()):
        self.session, self.driver, self.owner = session, driver, kind
        self.contact = SimpleNamespace(display_name=kind)
        self.resource_name = f"{kind}:{session.call_id}"
        self.media, self.invite, self.playback = None, None, None
        self.answered = False
        self.outgoing = False
        self.policy = None
        self.publication_error = None
        self.close_calls = 0
        session.add_resource(self.resource_name, self, self.close, stage=CleanupStage.RESERVATION)
        session.control.bind_application(self)
        self.commit_receipt = ApplicationCommitReceipt.capture(session, self)
        self.call = ApplicationCall(self, events=events)

    def require_current(self):
        self.call.require_current()

    @property
    def connected_party(self):
        return self.contact.display_name

    @property
    def prepared_control(self):
        return None

    def publish_media(self, media):
        self.media, self.invite = media, media.invite
        media.bind_application(self)

    @property
    def application_media(self):
        return self.media

    def publish(self, session, media, *, previous_connection):
        if self.publication_error == "before":
            raise ValueError("publication rejected")
        session.state_runtime.attach_relay(session.call_id, media)
        if self.publication_error == "after":
            raise ValueError("publication rejected")
        if previous_connection is not None:
            return session.create_cleanup_task(previous_connection.stop(), name="reference-retirement")
        return None

    async def answer(self):
        await install_application(self, self.driver, destination_id=self.owner, publish_connection=self.publish)

    async def close(self, reason):
        self.close_calls += 1
        if self.policy is not None:
            self.policy.stopping(reason)
            await self.policy.close()


def application_fixture(*, kind="reference", events=(), terminal=None, clock=None):
    registry = CallRegistry(allow_dark_sessions=True, clock=clock)
    if terminal is not None:
        registry.bind_termination_observer(terminal)
    session = registry.upsert("C1", state="ringing", caller="Reference caller",
        source_endpoint_id="source")
    registry.observe_leg(session.call_id, "source", kind=LegKind.SIP, role="caller", state="ringing", endpoint_id="source")
    driver = session.legs["source"].bind_driver(ApplicationDriver(registry, session, session.legs["source"]))
    registry.attach_leg_media(session.call_id, "source", "audio", driver.port)
    host = ReferenceApplicationHost(session, driver, kind=kind, events=events)
    return registry, session, driver, host
