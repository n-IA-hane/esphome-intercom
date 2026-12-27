# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Adapter for the optional Companion Lab protocol. Dial still awards the call."""

from __future__ import annotations

from inspect import signature
from uuid import uuid4


class CallParticipant:
    """Attach the same WebRTC peer used by the existing Companion Phone client."""

    def __init__(self, owner, receiver):
        self.owner = owner
        self.receiver = receiver
        self.invitation = None
        self.peer = None
        self._shared = False

    def ring(self, hub, device_id, caller, timeout, call_ids):
        """Share a random reference for this Dial without exposing its PBX identity."""
        group = getattr(self.receiver, "offer_group", None)
        options = {}
        # Check before dispatch. Retrying a failed ring could send a second wake.
        if group is not None and "call_id" in signature(hub.ring).parameters:
            self._shared = True
            if group not in call_ids:
                call_ids[group] = uuid4()
            options["call_id"] = call_ids[group]
        self.invitation = hub.ring(device_id, self.receiver.user_id, caller, timeout, self, **options)
        return self if self.invitation is not None else None

    async def async_answer(self):
        await self.receiver.async_answer()

    async def async_offer(self, sdp):
        factory = await self.owner.audio_factory()
        if not self.receiver.current():
            raise ConnectionError("Receiver withdrawn")
        self.peer = factory(self.owner.hass, self.receiver, self._disconnected)
        return (await self.peer.negotiate(sdp))["sdp"]

    def _disconnected(self):
        self.invitation.stop("failed")

    async def async_candidate(self, fields):
        await self.peer.candidate(fields)

    async def async_ready(self):
        await self.peer.connected.wait()
        if self.peer.connection_state != "connected":
            raise ConnectionError("Audio connection unavailable")
        try:
            await self.receiver.async_ready()
        except ConnectionError:
            if self.receiver.answered_elsewhere():
                return False
            raise
        await self.peer.activate()
        return True

    async def async_close(self, reason, *, withdraw):
        try:
            if withdraw:
                await self.receiver.async_hangup()
        finally:
            if self.peer is not None:
                await self.peer.close()

    async def cancel(self):
        if self.receiver.answered_elsewhere():
            reason = "answered_elsewhere"
        elif self._shared:
            reason = self.receiver.withdrawal_reason()
        else:
            reason = "cancelled"
        await self.invitation.end(reason)

    async def end(self):
        await self.invitation.end("hangup")
