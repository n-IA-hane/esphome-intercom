# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One optional Companion Phone offer attached directly to the PBX frame port."""

from __future__ import annotations

import asyncio
import logging
from uuid import uuid4

from ...drivers.ws.frame_ports import document_audio_port
from ...pbx.bridge.media_leg import StaleMediaConnection
from ...pbx.call.causes import TerminalReason
from ...pbx.call.route_selection import RouteChoice
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from ...pbx.plan.ringing_policy import resolve_ringing_timeout
from ..runtime.tasks import create_runtime_task
from ..sip.endpoint_termination import EndpointTerminationHandler

_LOGGER = logging.getLogger(__name__)


class CompanionReceiver:
    """The Companion adapter owns WebRTC. The existing Dial owns the result."""

    def __init__(self, provider, binding, endpoint):
        self.provider, self.binding, self.endpoint = provider, binding, endpoint
        self.manager = provider.manager
        self.user_id = binding.user_id
        self.client_id = uuid4().hex
        self.token = object()
        self.handoff_requested = asyncio.Event()
        self._attached = asyncio.Event()
        self._offer = self._handle = self._prepared = self._lease = None
        self._capture = bytearray()

    def current(self):
        return (not self.handoff_requested.is_set() and self.manager is self.provider.manager
                and self.provider.current(self.binding, self.endpoint.endpoint_id,
                                          require_push=self._prepared is None))

    async def ring(self, offer):
        self._offer = offer
        session = offer.owner.session
        timeout = resolve_ringing_timeout(self.provider.owner.runtime.transport_config, account=self.endpoint)
        caller = session.callee if offer.participant is not None and offer.participant.role == "callback" else session.caller
        self.provider.active.add(self)
        try:
            self._handle = await self.manager.ring_device(self.binding.device_id, caller, timeout, self)
            if self._handle is not None and self.current() and offer.owner.accepting:
                return True
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception:
            # Delivery errors can carry private notification URLs.
            _LOGGER.warning("Companion call delivery failed")
        await self.close()
        return False

    async def async_answer(self):
        """Accept only this offer. Media can be connected before Dial commits."""
        offer = self._offer
        if (not self.current() or offer is None or not offer.respond(RouteChoice(
                action="answer_ha", endpoint_id=offer.leg.endpoint_id,
                media_client_id=self.client_id, accept_video=False))):
            raise ConnectionError("The invitation has already ended")
        await self._attached.wait()
        if self._lease is None or not self._lease.current:
            raise ConnectionError("The audio offer was withdrawn")

    def attach(self, endpoint):
        """Bind the negotiated internal audio port, without a browser socket."""
        if self._prepared is not None or not self.current():
            raise ConnectionError("The receiver has already detached")
        self._prepared = endpoint
        self._lease = endpoint.audio.acquire_document(self, is_current=self._owns_port)
        endpoint.playback.attach(self)
        create_runtime_task(self.provider.hass, self._watch_port())
        self._attached.set()

    def _owns_port(self):
        prepared = self._prepared
        if prepared is None:
            return False
        session, leg = prepared.session, prepared.leg
        return (session.live and session.owns(prepared.token)
                and session.legs.get(leg.leg_id) is leg and not leg.closed
                and leg.media_client_id == self.client_id and document_audio_port(leg) is prepared.audio
                and session.controllers.document_grant_for(leg.leg_id) is prepared.controller_binding.grant)

    async def async_ready(self):
        """A usable WebRTC connection may now compete for the single answer."""
        if self._lease is None or not self._lease.current or not self.current():
            raise ConnectionError("The audio offer has ended")
        self._prepared.playback.ready(self)
        receipt = await asyncio.shield(self._offer.completion)
        if receipt is None or receipt.leg is not self._prepared.leg or not self._lease.current:
            raise ConnectionError("The call was answered elsewhere")

    @property
    def offer_group(self):
        """The exact Dial attempt owns all simultaneous offers, including callbacks."""
        return self._offer.owner

    def withdrawal_reason(self):
        """A single device declining does not decide the outcome for its siblings."""
        reason = self.offer_group.session.terminal_reason
        if reason == TerminalReason.DECLINED:
            return "declined_elsewhere"
        if reason in (TerminalReason.TIMEOUT, TerminalReason.NO_ANSWER):
            return "timeout"
        if reason in ("", TerminalReason.CANCELLED, TerminalReason.LOCAL_HANGUP,
                      TerminalReason.REMOTE_HANGUP, TerminalReason.FORWARDED):
            return "cancelled"
        return "failed"

    def answered_elsewhere(self):
        offer = self._offer
        return bool(offer and offer.owner.adoptions and not offer.owner.owns_adoption(offer.leg))

    async def async_decline(self):
        """Withdraw only this phone. Other clients of the same account keep ringing."""
        offer = self._offer
        if offer is None or offer.closed or not offer.owner.accepting:
            return
        if offer.choice is None and offer.respond(RouteChoice(action="decline",
                endpoint_id=offer.leg.endpoint_id, media_client_id=self.client_id, status=603,
                decline_reason=TerminalReason.DECLINED.value)):
            return
        await self.close()

    async def async_hangup(self):
        prepared = self._prepared
        if (prepared is not None and prepared.committed and self._owns_port()
                and self._offer.owner.owns_adoption(self._offer.leg)):
            session = prepared.session
            await EndpointTerminationHandler(self.provider.hass).terminate(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP, initiator=TerminationInitiator.LOCAL_USER,
                                  actor_endpoint_id=self.endpoint.endpoint_id),
                generation=prepared.token.generation)
        else:
            await self.async_decline()

    @property
    def audio_lease(self):
        return self._lease

    @property
    def audio_generation(self):
        return self._prepared.token.generation

    def receive_pcm(self, data: bytes):
        """Reframe continuous 48 kHz mono S16LE for the PBX capture clock."""
        if self._lease is None or not self._lease.current:
            raise ConnectionError("Audio capture is closed")
        size = self._prepared.audio.input_format.nominal_frame_bytes
        if len(data) % 2:
            raise ValueError("Incomplete audio sample")
        self._capture.extend(data)
        while len(self._capture) >= size:
            self._lease.send(bytes(self._capture[:size]))
            del self._capture[:size]

    async def send_pcm(self) -> bytes:
        if self._lease is None:
            raise ConnectionError("Audio playback is closed")
        try:
            return await self._lease.receive()
        except StaleMediaConnection as error:
            raise ConnectionError("Audio playback is closed") from error

    async def _watch_port(self):
        try:
            await self._lease.released.wait()
        finally:
            await self.close()

    async def close(self):
        self.handoff_requested.set()
        self._attached.set()
        self.provider.active.discard(self)
        if self._offer is not None:
            self._offer.receiver_withdrawn(self)
        if self._lease is not None:
            self._prepared.playback.detach(self)
            self._lease.release()
        handle, self._handle = self._handle, None
        if handle is not None:
            try:
                if self._offer.owner.owns_adoption(self._offer.leg):
                    await handle.end()
                else:
                    await handle.cancel()
            except Exception:
                _LOGGER.warning("Companion phone notification cleanup failed")
