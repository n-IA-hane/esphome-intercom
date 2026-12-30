# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Call-owned local media shared by Automation and mailbox applications."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from ...drivers.ws.browser_playback import BrowserPlayback
from ...pbx.call.session import CleanupStage, CallSession, SessionHandoff
from .local_call_media import LocalCallMedia
from ...core.media.application_source import ApplicationCallSource

if TYPE_CHECKING:
    from ...drivers.ws.browser_application_source import BrowserApplicationSource
    from ...pbx.call.application_receipt import ApplicationCommitReceipt
    from ...pbx.plan.roster import RosterEntry
    from ...pbx.call.control import CallControl
    from ...pbx.call.application import ApplicationDriver
    from ...pbx.bridge.membership import MembershipChange


@dataclass(frozen=True, slots=True)
class ApplicationRef:
    kind: str
    identity: str


@dataclass(frozen=True, slots=True)
class ApplicationPreparation:
    """The exact provisional attachment which can still be abandoned."""

    receipt: ApplicationCommitReceipt
    previous_control: CallControl
    media_binding: tuple | None
    source_paused: bool | None


def rollback_application_preparation(application) -> bool:
    """Release an uncommitted application without reclaiming a successor.

    Media publication replaces the initial receipt. Once that happens the
    accepted attachment owns completion and this preparation cannot undo it.
    The identity checks run after cleanup awaits; only this application's
    resource and, while still current, its provisional control are changed.
    """
    preparation = application._preparation
    if preparation is None or application.commit_receipt is not preparation.receipt:
        return False
    session = application.session
    registry = session.state_runtime
    if (not session.live or registry.get_session(
            session.call_id, generation=session.generation) is not session):
        return False
    receipt = preparation.receipt
    owns_control = session.control is receipt.control
    if owns_control and not receipt.current:
        return False
    with SessionHandoff(registry, session) as handoff:
        handoff.preserve(application, "_preparation")
        registry.release_resource(session.call_id, application.resource_name,
            value=application, generation=session.generation)
        if owns_control:
            session.restore_control(preparation.previous_control)
            if preparation.media_binding is not None:
                media, values = preparation.media_binding
                if media.application is application:
                    names = ("application", "on_dtmf", "on_dtmf_fallback", "private_dtmf")
                    handoff.preserve(media, *names)
                    for name, value in zip(names, values, strict=True):
                        setattr(media, name, value)
            if preparation.source_paused is not None:
                source = application.local_source
                handoff.preserve(source, "paused")
                source.paused = preparation.source_paused
        application._preparation = None
    return True


@dataclass(slots=True)
class LocalCallApplication:
    """Use the session's media resources; application subclasses own policy."""

    owner: ClassVar[str] = "application"
    resource_prefix: ClassVar[str] = ""
    cleanup_stage: ClassVar[CleanupStage] = CleanupStage.MEDIA
    hass: HomeAssistant
    session: CallSession
    invite: ApplicationCallSource | None
    contact: RosterEntry
    local_ip: str
    media: LocalCallMedia | None = None
    playback: BrowserPlayback | None = None
    answered: bool = False
    outgoing: bool = False
    local_source: BrowserApplicationSource | None = None
    source_client: object | None = None
    resource_key: str = ""
    commit_receipt: ApplicationCommitReceipt | None = None
    source_driver: ApplicationDriver[LocalCallMedia] | None = None
    membership_change: MembershipChange | None = None
    _preparation: ApplicationPreparation | None = field(default=None, repr=False, compare=False)
    _answer_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)

    @property
    def connected_party(self) -> str:
        """The accepted host presentation used by the common installer."""
        return self.contact.display_name

    @property
    def prepared_control(self) -> CallControl | None:
        """The exact authority retained by an uncommitted attachment."""
        return self._preparation.previous_control if self._preparation is not None else None

    def publish_media(self, media: LocalCallMedia) -> None:
        """Bind the concrete descriptor inside the installer's transaction."""
        self.media, self.invite = media, media.invite
        media.bind_application(self)

    @property
    def application_media(self) -> LocalCallMedia | None:
        """The current consumer available to this application's PCM policy."""
        return self.media

    def ringing_audio(self, country):
        """Local audio for a new offer after this application answered."""
        from ...core.waiting_tone import ringback_audio
        return ringback_audio(country)

    def start_ringback(self, country, *, announce):
        media = self.media
        if (media is None or not media.can_send or media.application is not self
                or media.output_playback.active is not None):
            return None
        # A replacement branch can ring after the first one's announcement.
        from ...core.waiting_tone import ringback_audio
        audio = self.ringing_audio if announce else ringback_audio
        lease = media.output_playback.start(self, lambda: audio(country), name="answered-call-ringback")
        return lease.interrupt

    async def retire_for_route(self, *, pending_browser=False):
        await self.close("forwarded")
        self.session.state_runtime.release_resource(self.session.call_id,
            self.resource_name, value=self)

    def authorizes_browser_answer(self, session, endpoint_id):
        return False

    async def reenter_route(self, decision, invite, local_ip):
        """Return a reused successor only when this application owns reentry."""
        return None

    def route_resolved(self, destination):
        """Observe the effective destination after the Plan applied its continuations."""

    @property
    def ref(self):
        return ApplicationRef(self.owner, self.contact.service.identity if self.contact.service is not None else self.contact.id)

    @property
    def resource_name(self):
        kind = self.resource_prefix or self.owner
        return self.resource_key or f"{kind}:{self.session.call_id}"

    def require_current(self, generation: int | None = None) -> None:
        registry = self.session.state_runtime
        if (
            not registry.is_generation_current(
                self.session.call_id, self.session.generation
            )
            or self.session.control.application is not self
            or (generation is not None and generation != self.session.generation)
            or (self.resource_key and not any(resource.name == self.resource_name and resource.value is self
                                             for resource in self.session.resources))
        ):
            raise ServiceValidationError(
                "This call has ended or changed owner"
            )

    def handle_dtmf(self, side, digit, transport):
        from ..sip.in_dialog import call_digits

        if (not self.session.live or self.session.control.application is not self
                or self.media is None or self.media.application is not self):
            return
        call_digits(self.hass).receive(call_id=self.session.call_id, dest_call_id="",
                           caller=self.session.caller, callee=self.session.callee,
                           side="right" if self.outgoing else side, digit=digit, transport=transport)

    async def send_dtmf_info(self, digit: str, *, duration_ms: int) -> bool:
        """Use signaling after the PCM owner has selected its fallback."""
        self.require_current()
        registry = self.session.state_runtime
        media = self.media
        if media is None or registry.resource_for(self.session.call_id, "relay") is not media:
            return False
        if self.source_driver is None:
            from ..runtime.participants import application_driver
            self.source_driver = application_driver(self.hass, self.session, media.invite,
                local_source=self.local_source, source_client=self.source_client,
                selected_leg_id=media.owner_leg_id)
        return bool(await self.source_driver.send_signaling_dtmf(digit, duration_ms=duration_ms))

    async def release_media_for_forward(self) -> None:
        """Retire the application's consumer without releasing its signaling leg."""
        if self.media is None:
            return
        media = self.media
        self.media = None
        if media.application is not self:
            # A successor may reuse the same PCM attachment. Retirement keeps
            # its captured reference but has no right to stop the new consumer.
            return
        await media.stop()
        self.session.state_runtime.release_resource(
            self.session.call_id, f"relay:{self.session.call_id}", value=media,
            generation=self.session.generation,
        )

    async def answer(self) -> None:
        """Connect one application when the runner and forwarder both await it."""
        async with self._answer_lock:
            try:
                await self._answer_media()
            except BaseException:
                rollback_application_preparation(self)
                raise

    async def _answer_media(self) -> None:
        self.require_current()
        if (self.answered and self.media is not None
                and (self.membership_change is None or self.membership_change.committed)):
            return
        if self.outgoing:
            raise ServiceValidationError("The outgoing automation call is not ready")
        from ...pbx.application import install_application
        from .media_connections import publish_application_connection
        from ..runtime.participants import application_driver

        if self.source_driver is None:
            self.source_driver = application_driver(self.hass, self.session, self.invite,
                local_source=self.local_source, source_client=self.source_client)
        await install_application(self, self.source_driver, destination_id=self.contact.id,
            publish_connection=lambda session, media, **kwargs:
                publish_application_connection(self.hass, session, media, **kwargs),
            membership_change=self.membership_change)
