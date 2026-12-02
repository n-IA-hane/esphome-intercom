"""Participant drivers for topology operations.

A feature supplies the participant to retain and the application to install.
Only this boundary resolves a SIP dialog, a browser frame owner or its accepted
media contract. The transaction below is shared by every driver: prepare the
replacement, commit the owned graph once, then drain retired transports.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace

from .endpoint_session import LegKind, LegPhase, SessionHandoff
from .runtime_data import require_runtime_data
from .fsm import TerminalReason


def release_browser_participant(hass, session, *, endpoint_id, cause, destination=""):
    """Retire a current browser participation from committed domain facts."""
    from .call_activity import CallActivityKind

    if not isinstance(cause, TerminalReason):
        raise TypeError("A participant release requires a canonical cause")
    registry = require_runtime_data(hass).sip
    if (session is None or not session.live
            or registry.get_session(session.call_id, generation=session.generation) is not session
            or endpoint_id not in session.endpoint_claims):
        return False
    leg = session.browser_participant(endpoint_id)
    if leg is None:
        return False
    with registry.state_operation():
        if not registry.release_endpoint_claim(session.call_id, endpoint_id):
            return False
        registry.observe_leg(session.call_id, leg.leg_id, role=leg.role,
            endpoint_id=endpoint_id, state="cancelled", generation=session.generation)
        session.record_activity(CallActivityKind.PARTICIPANT_RELEASED,
            endpoint_id=endpoint_id, cause=cause, destination=destination)
    return True


class ParticipantUnavailable(ValueError):
    """The selected live participant cannot supply the requested operation."""


@dataclass(slots=True)
class ApplicationBinding:
    """An application attachment, without exporting SIP-role decisions."""

    driver: object
    media: object

    def attach(self, application_type, contact, **settings):
        from .local_application import attach_local_application

        driver = self.driver
        application = attach_local_application(application_type,
            driver.hass, driver.session, self.media.invite, contact, driver.local_ip,
            local_source=driver.local_source, source_client=driver.source_client,
            **settings)
        application.media, application.answered = self.media, True
        self.media.bind_application(application)
        return application


@dataclass(slots=True)
class ApplicationHandoff:
    control: object
    driver: object
    prepared: object
    committed: bool = False
    _committed_control: object = field(default=None, init=False, repr=False)
    _application: object = field(default=None, init=False, repr=False)

    @property
    def operator_endpoint_id(self):
        return self.driver.endpoint_id

    @property
    def departing_selection(self):
        return self.driver.departing_selection

    def commit(self, install):
        """The sole application cutover, common to SIP and browser participants."""
        from .media_connections import publish_application_connection
        from .routing_facts import CallPermissions

        control, driver = self.control, self.driver
        control.require_current()
        driver.validate()
        registry, session = driver.registry, driver.session
        permissions = CallPermissions.inherit(session)
        application = None

        def publish(media):
            nonlocal application
            driver.publish(media)
            session.caller = driver.caller
            session.update_metadata(event_only=False,
                source_endpoint_id=driver.retained_endpoint,
                endpoint_id=driver.retained_endpoint,
                dest_endpoint_id="", target_endpoint_id="", ring_endpoint_ids=(),
                media_client_id="", **permissions.as_metadata())
            publish_application_connection(driver.hass, session, media,
                previous_connection=driver.previous_connection)
            application = install(ApplicationBinding(driver, media))
            driver.publish_departure(media, application.contact.display_name)

        with SessionHandoff(registry, session) as handoff:
            driver.preserve(handoff)
            self.prepared.commit(publish=publish)
            # Capture before publication can run an observer and before the
            # retired transport yields. A successor can retain this same
            # session/application/media while revoking our control.
            committed_control = session.control
        self._committed_control = committed_control
        self._application = application
        self.committed = True
        return application

    def owns_committed_application(self):
        """Whether a failed retirement still belongs to this exact cutover."""
        registry, session = self.driver.registry, self.driver.session
        application = self._application
        return (self.committed and application is not None and session.live
            and registry.get_session(session.call_id, generation=session.generation) is session
            and session.control is self._committed_control
            and session.control.application is application
            and application.media is self.prepared.media
            and registry.resource_for(session.call_id, "relay") is self.prepared.media
            and any(resource.name == application.resource_name and resource.value is application
                for resource in session.resources))

    async def finish(self, connected_party):
        if not self.committed:
            raise RuntimeError("The retained participant has not committed")
        await self.driver.retire(self.prepared.media, connected_party)

    async def rollback(self):
        if self.committed:
            return
        try:
            await self.prepared.rollback()
        finally:
            self.driver.withdraw()


class _ParticipantDriver:
    def __init__(self, hass, control, endpoint_id):
        self.hass = hass
        self.control = control
        self.session = control.session
        self.registry = require_runtime_data(hass).sip
        self.endpoint_id = endpoint_id
        self.previous_connection = self.registry.resource_for(self.session.call_id, "relay")
        self.source_client = self.local_source = None
        departing = self.session.browser_participant(endpoint_id)
        self.departing_selection = departing.selection if departing is not None else None

    def validate(self):
        self.control.require_current()
        if (self.session.state != "in_call"
                or self.registry.resource_for(self.session.call_id, "relay") is not self.previous_connection):
            raise RuntimeError("The conversation changed before the handoff")

    def preserve(self, handoff):
        pass

    def withdraw(self):
        pass

    def publish_departure(self, media, connected_party):
        """Publish driver-specific participant departure in the same cutover."""


class _BrowserParticipant(_ParticipantDriver):
    """Retain one established frame participant through its permanent adapters."""

    def __init__(self, hass, control, endpoint_id, source):
        super().__init__(hass, control, endpoint_id)
        self.local_source = source
        self.previous_source = self.registry.resource_for(self.session.call_id, "browser_source")
        self.retained_endpoint = source.call.caller_endpoint_id
        self.local_ip = source.invite.source_host
        self.caller = source.invite.caller

    @classmethod
    def from_connection(cls, hass, control, endpoint_id, snapshot):
        from .local_softphone_runtime import PendingLocalSource

        if endpoint_id not in {snapshot.caller_endpoint_id, snapshot.callee_endpoint_id}:
            raise RuntimeError("The selected phone does not own this conversation")
        retained = (snapshot.callee_endpoint_id
            if endpoint_id == snapshot.caller_endpoint_id else snapshot.caller_endpoint_id)
        source = PendingLocalSource(hass, snapshot, "127.0.0.1",
            int(require_runtime_data(hass).transport_config["sip_port"]),
            retained_endpoint_id=retained)
        return cls(hass, control, endpoint_id, source)

    @classmethod
    def from_sip_participant(cls, hass, control, leg, *, transaction=None):
        from .browser_source_control import RetainedBrowserSource

        source = RetainedBrowserSource.from_participant(hass, control.session, leg,
            transaction=transaction)
        driver = cls(hass, control, leg.endpoint_id, source)
        driver.departing_selection = leg.selection
        return driver

    async def prepare(self, on_complete):
        from .media_connections import prepare_local_application
        return await prepare_local_application(self.local_source, on_complete)

    def validate(self):
        super().validate()
        if self.registry.resource_for(self.session.call_id, "browser_source") is not self.previous_source:
            raise RuntimeError("The retained browser source changed before the handoff")

    def preserve(self, handoff):
        self.local_source.preserve_handoff(handoff)

    def publish(self, media):
        if self.previous_source is not None and self.previous_source is not self.local_source:
            self.registry.release_resource(self.session.call_id,
                f"browser_source:{self.session.call_id}", value=self.previous_source)
        self.registry.own_resource(self.session.call_id,
            f"browser_source:{self.session.call_id}", self.local_source, None)

    async def retire(self, media, connected_party):
        self.local_source.connected(connected_party, self.session.route_kind)


class _SipPeerOfBrowser(_ParticipantDriver):
    """Retain the real SIP leg while withdrawing its browser media consumer."""

    def __init__(self, hass, control, endpoint_id):
        from .owned_sip_source import OwnedSipSource

        super().__init__(hass, control, endpoint_id)
        try:
            self.source = OwnedSipSource.capture(hass, self.session, endpoint_id)
        except RuntimeError as error:
            raise ParticipantUnavailable(str(error)) from error
        if self.source is None:
            raise ParticipantUnavailable("The retained SIP participant is unavailable")
        self.source_client = self.source.client
        self.retained_endpoint = self.source.peer_endpoint_id
        endpoint = require_runtime_data(hass).endpoints.get(self.retained_endpoint)
        self.caller = endpoint.name if endpoint is not None else self.source.invite.caller
        self.local_ip = str(self.source.client.local_ip if self.source.client is not None
            else self.source.server.local_ip)

    def validate(self):
        super().validate()
        self.source.validate(media_idle=False)

    async def prepare(self, on_complete):
        from .media_connections import prepare_source_application
        return await prepare_source_application(self.source, on_complete,
            validate_source=self.validate)

    def preserve(self, handoff):
        handoff.preserve(self.source, "previous_watcher", "previous_connection",
            "retired_descriptor", "retired_preanswered", "retired_media_owners", "adopted", "successor")

    def publish(self, media):
        self.source._commit_resources()
        self.source.adopted, self.source.successor = True, media

    def publish_departure(self, media, connected_party):
        self.source.release_to_session(media, connected_party=connected_party)

    async def retire(self, media, connected_party):
        await self.source._retire_browser_connection()

    def withdraw(self):
        self.registry.release_resource(self.session.call_id,
            f"owned_sip_source:{self.session.call_id}", value=self.source,
            generation=self.session.generation)


class _SipParticipant(_ParticipantDriver):
    """Retain a selected dialog; UAC/UAS retirement belongs to SipLegControl."""

    def __init__(self, hass, control, endpoint_id, *, wire_id, referrer, transaction):
        from .sip_leg_control import inbound_sip_dialog, prepare_leg_retirement

        super().__init__(hass, control, endpoint_id)
        session, registry = self.session, self.registry
        destination_id = registry.bridge_link_for(session.call_id)
        destination_client = registry.sip_client_for(destination_id)
        destination = (registry.client_leg_for(destination_client, call_id=session.call_id)
            if destination_client is not None else session.legs.get(destination_id))
        if destination is None:
            raise RuntimeError("The selected call has no receiving participant")
        from_callee = (destination.dialog is referrer if referrer is not None else
            wire_id == destination_id or bool(endpoint_id
                and endpoint_id == session.metadata.get("dest_endpoint_id")))
        if (not from_callee and referrer is None and endpoint_id
                and endpoint_id != session.metadata.get("source_endpoint_id")):
            raise RuntimeError("The selected phone does not own this call")
        caller = next((leg for leg in session.legs.values()
            if leg.role == "caller" and leg is not destination), None)
        self.retained = caller if from_callee else destination
        retiring = destination if from_callee else caller
        if self.retained is None or retiring is None or self.previous_connection is None:
            raise RuntimeError("The established participants are no longer available")
        if not endpoint_id:
            if referrer is None and wire_id not in {retiring.leg_id, retiring.sip_call_id, session.call_id}:
                raise RuntimeError("The referring dialog does not own this call")
            self.endpoint_id = retiring.endpoint_id or str(session.metadata.get(
                "dest_endpoint_id" if from_callee else "source_endpoint_id") or "")
        self.departing_selection = retiring.selection
        self.retirement = prepare_leg_retirement(hass, session, retiring, transaction=transaction)
        self.destination_id = destination_id
        self.participants = tuple((key, leg, leg.dialog) for key, leg in session.legs.items())
        self.retained_endpoint = str(session.metadata.get("source_endpoint_id" if from_callee else "dest_endpoint_id") or "")
        self.caller = session.caller if from_callee else session.callee
        self.source_client = self.retained.dialog
        self.wire_id = self.retained.sip_call_id or self.retained.leg_id
        server, _wire, _uri = inbound_sip_dialog(require_runtime_data(hass), self.wire_id)
        if self.source_client is None and server is None:
            raise RuntimeError("The retained participant has no live signaling driver")
        self.local_ip = str(self.source_client.local_ip if self.source_client is not None else server.local_ip)
        self.replace_watcher = not from_callee and self.source_client is not None

    def validate(self):
        super().validate()
        if (self.registry.bridge_link_for(self.session.call_id) != self.destination_id
                or any(self.session.legs.get(key) is not leg or leg.dialog is not dialog
                    for key, leg, dialog in self.participants)):
            raise RuntimeError("The selected participants changed before the handoff")
        self.retirement.validate()

    async def prepare(self, on_complete):
        from .media_connections import prepare_leg_application
        prepared = await prepare_leg_application(self.hass, self.session, self.retained.leg_id,
            on_complete, validate_source=self.validate)
        prepared.media.update_source(replace(prepared.media.invite,
            caller=self.caller, call_id=self.session.call_id))
        return prepared

    def preserve(self, handoff):
        self.retirement.preserve_handoff(handoff)

    def publish(self, media):
        self.retirement.commit()
        self.registry.forget_bridge_link(self.session.call_id)
        self.retained.role = "caller"
        self.retained.endpoint_id = self.retained_endpoint
        if self.endpoint_id:
            self.registry.release_endpoint_claim(self.session.call_id, self.endpoint_id)

    async def retire(self, media, connected_party):
        from .bridge_manager import async_watch_owned_sip_dialog
        self.retirement.after_refer()
        previous = None
        if self.replace_watcher:
            previous = self.registry.cancel_task(self.session.call_id, f"client_watcher:{self.wire_id}")
            self.session.create_task(async_watch_owned_sip_dialog(self.registry,
                self.session.call_id, self.source_client, self.session.generation),
                name=f"client_watcher:{self.wire_id}")
        if self.previous_connection is not None:
            await self.previous_connection.stop()
        if previous is not None:
            await asyncio.gather(previous, return_exceptions=True)


async def prepare_application_handoff(hass, control, endpoint_id, on_complete, *,
                                       wire_id="", referrer=None, transaction=None):
    """Select participant drivers once, then use one shared topology transaction."""
    runtime = require_runtime_data(hass)
    from .browser_media_descriptor import browser_media_descriptor
    session = control.session
    control.require_current()
    if session.state != "in_call" or control.application is not None:
        raise RuntimeError("Select an established conversation")
    connection = runtime.sip.resource_for(session.call_id, "browser_connection")
    if connection is not None and not connection.closed.is_set():
        snapshot = runtime.local_bridge.get_call(session.call_id)
        if snapshot is None:
            raise RuntimeError("The browser frame connection changed")
        driver = _BrowserParticipant.from_connection(hass, control, endpoint_id, snapshot)
    elif (session.browser_participant(endpoint_id) is not None
            or browser_media_descriptor(runtime.sip, session.call_id, endpoint_id) is not None):
        driver = _SipPeerOfBrowser(hass, control, endpoint_id)
    else:
        browsers = [leg for leg in session.legs.values()
            if leg.kind is LegKind.BROWSER and leg.dialog is None
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and leg.endpoint_id in session.endpoint_claims]
        if browsers:
            participants = [leg for leg in session.legs.values()
                if leg.kind in {LegKind.SIP, LegKind.TRUNK, LegKind.ESPHOME}
                and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                and (leg.dialog is referrer if referrer is not None else
                    leg.endpoint_id == endpoint_id if endpoint_id else
                    wire_id in {leg.leg_id, leg.sip_call_id})]
            if len(browsers) != 1 or len(participants) != 1:
                raise ParticipantUnavailable("The selected phone has no unique retained browser")
            driver = _BrowserParticipant.from_sip_participant(hass, control,
                participants[0], transaction=transaction)
        else:
            driver = _SipParticipant(hass, control, endpoint_id,
                wire_id=wire_id, referrer=referrer, transaction=transaction)
    prepared = None
    try:
        prepared = await driver.prepare(on_complete)
        driver.validate()
        return ApplicationHandoff(control, driver, prepared)
    except BaseException:
        try:
            if prepared is not None:
                await prepared.rollback()
        finally:
            driver.withdraw()
        raise


def browser_recording_endpoint(runtime, session):
    """Resolve the actual browser audio attachment, not an account's transports."""
    from .browser_media_descriptor import browser_media_descriptor
    if not session.live or session.control.application is not None:
        return ""
    candidates = [leg.endpoint_id for leg in session.legs.values()
        if leg.kind is LegKind.BROWSER and leg.dialog is None
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
        and leg.endpoint_id in session.endpoint_claims
        and browser_media_descriptor(runtime.sip, session.call_id, leg.endpoint_id) is not None]
    return candidates[0] if len(candidates) == 1 else ""


def recording_observer(runtime, session, endpoint_id):
    """Bind a tap to the committed connection; never create a second receiver."""
    bridge = runtime.local_bridge
    local = bridge.get_call(session.call_id) if bridge is not None else None
    if local is not None:
        from .local_softphone_runtime import LOCAL_AUDIO_FORMAT
        return lambda recording: bridge.observe_audio(session.call_id,
            lambda sender, pcm: recording.capture("left" if sender == local.caller_endpoint_id else "right",
                pcm, LOCAL_AUDIO_FORMAT), recording.end)
    relay = runtime.sip.resource_for(session.call_id, "relay")
    if relay is not None and hasattr(relay, "observe_audio"):
        return lambda recording: relay.observe_audio(recording.capture, recording.end)
    endpoint = browser_recording_endpoint(runtime, session)
    audio = runtime.media.sessions_for("audio").get((session.call_id, endpoint))
    if audio is not None and audio.observe_audio is not None:
        if audio.call_token != session.token:
            raise RuntimeError("The call audio belongs to an earlier generation")
        return lambda recording: audio.observe_audio(recording.capture, recording.end)
    if endpoint:
        return lambda recording: None
    raise RuntimeError("The call has no observable audio connection")


def pickup_source(hass, session, incoming, local_ip):
    """Resolve an incoming pickup's source at the participant boundary."""
    from .pending_sip_destination import PendingSipDestination
    from .media_connections import local_pickup_source
    registry = require_runtime_data(hass).sip
    application = session.control.application
    if application is not None and application.media is not None and application.answered:
        application.require_current()
        return application.media.invite, None, None, application
    native = PendingSipDestination.capture(hass, registry, session)
    source = (native.invite if native is not None else session.artifacts.pending_invite
        or session.artifacts.caller_invite or (session.artifacts.pending_route or {}).get("invite"))
    local = registry.resource_for(session.call_id, "browser_source")
    connection = registry.resource_for(session.call_id, "browser_connection")
    if connection is not None or (source is None and session.state == "remote_ringing"
            and any(leg.kind is LegKind.BROWSER for leg in session.legs.values())):
        local = local_pickup_source(hass, session, incoming, local_ip)
        source = local.invite
    return source, local, native, session.control.application
