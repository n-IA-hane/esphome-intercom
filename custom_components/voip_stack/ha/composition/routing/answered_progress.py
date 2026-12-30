# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Select one audible offer without changing a connected caller's ownership."""

from ....core.media.waiting_output import ProgressFrames, audible
from ....core.waiting_tone import ringback_audio
from ....pbx.bridge.conversation_wait import start_transfer_ringback, transfer_progress
from ....pbx.call.phases import LegPhase


class AnsweredProgress:
    def __init__(self, group):
        self.group = group
        self.selected = None
        self.closed = False
        self._feed = self._stop = None

    def receive(self, offer, pcm, fmt):
        if self.closed:
            return
        if self.selected is None:
            if not audible(pcm, fmt):
                return
            source = self.group.operation.source
            session = source.session
            if (not session.live or not session.answer_committed or session.control is not source.control
                    or session.control.application is not source.application):
                return
            if source.application is not None:
                media = source.application.media
                if (media is None or not media.can_send or media.application is not source.application
                        or media._attachment is None or not media._attachment.current):
                    return
                active = media.output_playback.active
                if active is not None and active.interrupt != self.group._stop_ringback:
                    return
                if active is not None:
                    active.interrupt()
                frames = ProgressFrames()
                lease = media.output_playback.start(source.application, frames.stream, name=f"answered-progress:{id(frames):x}")
                self._feed, self._stop = frames.feed, lease.interrupt
            else:
                result = transfer_progress(session, source.driver)
                if result is None:
                    return
                self._feed, self._stop = result
            self.group._stop_ringback = None
            self.selected = offer
        if offer is self.selected:
            self._feed(pcm)

    def release(self, offer):
        if self.selected is offer:
            self.selected = None
            self._stop()
            self._feed = self._stop = None
            if not self.closed and offer.client.dialog is None and offer.operation.current:
                self._resume_ringing(offer)

    def _resume_ringing(self, offer):
        # A losing branch can stop while another phone is still ringing.
        # Resume the cadence alone, without replaying the Assist greeting.
        group = self.group
        source = group.operation.source
        session = source.session
        if (not session.live or session.control is not source.control
                or session.control.application is not source.application
                or not any(leg is not offer.destination.leg and leg.phase is LegPhase.RINGING
                    and leg.offer_peer_leg_id == source.driver.leg_id for leg in session.legs.values())):
            return
        country = group.operation.runtime.hass.config.country or ""
        if source.application is None:
            group._stop_ringback = start_transfer_ringback(session, source.driver, country)
        else:
            media = source.application.media
            if (media is not None and media.can_send and media.application is source.application
                    and media.output_playback.active is None):
                lease = media.output_playback.start(source.application, lambda: ringback_audio(country),
                    name=f"answered-remaining-ringback:{id(offer):x}")
                group._stop_ringback = lease.interrupt

    def close(self):
        self.closed = True
        if self.selected is not None:
            self.release(self.selected)
        self.group = None
