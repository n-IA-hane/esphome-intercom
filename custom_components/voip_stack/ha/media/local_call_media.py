# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose an application PCM attachment from the retained participant and its HA runtime."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from ipaddress import ip_address
from typing import Any

from homeassistant.core import HomeAssistant

from ...core.audio_format import LOCAL_PCM_FORMAT as LOCAL_PCM_FORMAT
from ...pbx.bridge.application_pcm import ApplicationPcmAttachment


class LocalCallMedia(ApplicationPcmAttachment):
    """Bind the negotiated source, permanent port and application offer policy."""

    def __init__(
        self, hass: HomeAssistant, *, invite, port, session_call_id: str, owner_leg_id: str,
        reservation, on_complete, prepare_signaling: Callable[[LocalCallMedia], object],
    ) -> None:
        self.hass = hass
        self.owner_leg_id = owner_leg_id
        self._source_invite = invite
        self._source_contract = None
        self.source_revision = 0
        self.reservation = reservation
        self._prepare_signaling = prepare_signaling
        self._source_projection = getattr(port, "application_source_revision", None)
        self.local_rtp_port = getattr(port, "local_port", 0)
        self.on_complete = on_complete
        self.on_dtmf_fallback = None
        self.private_dtmf = False
        super().__init__(port, session_call_id)

    def initial_output_wait(self) -> float:
        """Give a translated SIP phone a chance to establish symmetric RTP."""
        invite = self._source_invite
        if (not getattr(invite, "authenticated_username", None) or invite.received_via_trunk
                or not self.can_receive or self.audio_leg.counters.get("rtp_rx")
                or not invite.source_host or invite.source_host == self.remote_rtp_host):
            return 0.0
        # A receive-only or silent endpoint may never supply a return packet.
        # Bound the wait to one second, the existing outgoing PCM queue budget.
        return 1.0 if self.remote_rtp_host and ip_address(self.remote_rtp_host).is_private else 0.0

    @property
    def decoder(self):
        return getattr(self.audio_leg, "receiver", None)

    @property
    def encoder(self):
        return getattr(self.audio_leg, "encoder", None)

    @property
    def rtp_source(self):
        return getattr(self.audio_leg, "sender", None)

    @property
    def transport(self):
        return getattr(self.audio_leg, "transport", None)

    @property
    def rtcp(self):
        return getattr(self.audio_leg, "rtcp", None)

    @property
    def remote_rtp_host(self):
        return getattr(self.audio_leg, "remote_host", "")

    @property
    def remote_rtp_port(self):
        return getattr(self.audio_leg, "remote_port", 0)

    @property
    def remote_ssrc(self):
        return getattr(self.decoder, "source_ssrc", None)

    def bind_application(self, application):
        """Connect application events to its prepared PCM consumer."""
        if self.closed.is_set():
            raise RuntimeError("A retired PCM attachment cannot acquire another application")
        self.application = application
        self.on_dtmf = application.handle_dtmf
        self.on_dtmf_fallback = application.send_dtmf_info
        self.private_dtmf = getattr(application, "private_dtmf", False)

    def prepare_media_update(self, updated):
        return self.audio_leg.prepare_media_update(updated)

    def schedule_dtmf(self, digit: str, *, duration_ms: int = 160) -> Awaitable[bool] | None:
        schedule = getattr(self.audio_leg, "schedule_dtmf", None)
        if schedule is None:
            return None
        return schedule(digit, duration_ms=duration_ms,
                        connection=self._attachment, fallback=self.on_dtmf_fallback)

    def make_signaling(self) -> object:
        return self._prepare_signaling(self)

    @property
    def invite(self):
        if self._source_projection is not None:
            self._source_invite, self._source_contract = self._source_projection(
                self._source_invite, self._source_contract)
        return self._source_invite

    def update_source(self, invite):
        """Publish routing/video metadata while retaining the leg's audio contract."""
        from ...core.transactions import preserve
        preserve(self, "_source_invite", "_source_contract", "source_revision")
        self.source_revision += 1
        self._source_invite = invite
        self._source_contract = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "call_id": self.invite.call_id,
            "local_rtp_port": self.local_rtp_port,
            "remote_rtp_host": self.invite.remote_rtp_host,
            "remote_rtp_port": self.remote_rtp_port,
            "local_audio_direction": self.invite.local_audio_direction,
            "remote_connection_held": self.invite.remote_audio_connection_held,
            **self.audio_leg.counters,
            **self.counters,
        }
