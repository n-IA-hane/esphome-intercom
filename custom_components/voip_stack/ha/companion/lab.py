"""Adapter for the optional Companion Lab protocol. Dial still awards the call."""

from __future__ import annotations


class CallParticipant:
    """Attach the same WebRTC peer used by the existing Companion Phone client."""

    def __init__(self, owner, receiver):
        self.owner = owner
        self.receiver = receiver
        self.invitation = None
        self.peer = None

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
        if self.peer.pc.connectionState != "connected":
            raise ConnectionError("Audio connection unavailable")
        try:
            await self.receiver.async_ready()
        except ConnectionError:
            if self.receiver.answered_elsewhere():
                return False
            raise
        self.peer.ready.set()
        return True

    async def async_close(self, reason, *, withdraw):
        try:
            if withdraw:
                await self.receiver.async_hangup()
        finally:
            if self.peer is not None:
                await self.peer.close()

    async def cancel(self):
        reason = (
            "answered_elsewhere" if self.receiver.answered_elsewhere() else "cancelled"
        )
        await self.invitation.end(reason)

    async def end(self):
        await self.invitation.end("hangup")
