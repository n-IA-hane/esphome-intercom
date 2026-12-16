# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Participant drivers for topology operations.

A feature supplies the participant to retain and the application to install.
Only this boundary resolves a SIP dialog, a browser frame owner or its accepted
media contract. The transaction below is shared by every driver: prepare the
replacement, commit the owned graph once, then drain retired transports.
"""

from __future__ import annotations



from dataclasses import dataclass, field

from ...pbx.call.session import SessionHandoff
from ...pbx.call.application_receipt import ApplicationCommitReceipt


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
            self.media.hass, driver.session, self.media.invite, contact, driver.advertise_address,
            **driver.application_context(),
            **settings)
        application.media, application.answered = self.media, True
        self.media.bind_application(application)
        application.commit_receipt = ApplicationCommitReceipt.capture(driver.session, application,
            media=self.media)
        return application


@dataclass(slots=True)
class ApplicationHandoff:
    control: object
    driver: object
    prepared: object
    committed: bool = False
    _committed_control: object = field(default=None, init=False, repr=False)
    _application: object = field(default=None, init=False, repr=False)
    receipt: object = field(default=None, init=False, repr=False)
    connection_retirement: object = field(default=None, init=False, repr=False)

    @property
    def operator_endpoint_id(self):
        return self.driver.endpoint_id

    @property
    def departing_selection(self):
        return self.driver.departing_selection

    def commit(self, install):
        """The sole application cutover, common to SIP and browser participants."""
        from ..media.media_connections import publish_application_connection
        from ...core.transactions import preserve

        control, driver = self.control, self.driver
        control.require_current()
        driver.validate()
        registry, session = driver.registry, driver.session
        application = None

        def publish(media):
            nonlocal application
            driver.publish(media)
            self.connection_retirement = publish_application_connection(media.hass, session, media,
                previous_connection=driver.previous_connection)
            application = install(ApplicationBinding(driver.source_driver, media))
            driver.publish_departure(media, application.contact.display_name)
            self.receipt = application.commit_receipt = ApplicationCommitReceipt.capture(
                session, application, media=media)

        with SessionHandoff(registry, session) as handoff:
            preserve(self, "receipt", "connection_retirement", "_committed_control", "_application", "committed")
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
        return bool(self.committed and self.receipt is not None and self.receipt.current)

    async def finish(self, connected_party):
        if not self.committed:
            raise RuntimeError("The retained participant has not committed")
        if self.receipt.current:
            self.driver.source_driver.activate_membership()
        await self.driver.retire(self.prepared.media, connected_party,
            connection_retirement=self.connection_retirement)

    async def rollback(self):
        if self.committed:
            return
        try:
            if self.prepared is not None:
                await self.prepared.rollback()
        finally:
            self.driver.withdraw()


async def prepare_application_handoff(hass, control, endpoint_id, *,
                                       wire_id="", referrer=None, transaction=None):
    """Prepare one membership transaction through the permanent selected leg."""
    from ..runtime.participants import command_participant
    from ...pbx.bridge.membership import MembershipChange
    from ...pbx.call.phases import SessionPhase

    control.require_current()
    session = control.session
    if session.phase not in {SessionPhase.ESTABLISHED, SessionPhase.HELD} or control.application is not None:
        raise ParticipantUnavailable("Select an established conversation")
    try:
        operator = command_participant(hass, session, endpoint_id,
            wire_id=wire_id, referrer=referrer)
        membership = MembershipChange(control, operator, transaction=transaction)
    except RuntimeError as error:
        raise ParticipantUnavailable(str(error)) from error
    result = ApplicationHandoff(control, membership, None)

    async def complete(intent):
        if result.receipt is not None:
            result.receipt.terminate_if_current(intent)

    try:
        result.prepared = await membership.prepare(complete)
        membership.validate()
        return result
    except BaseException as error:
        await result.rollback()
        if (isinstance(error, RuntimeError) and (not session.live or session.control is not control
                or not membership.operator.driver.current() or not membership.source_driver.current())):
            raise ParticipantUnavailable("The selected conversation changed during preparation") from error
        raise
