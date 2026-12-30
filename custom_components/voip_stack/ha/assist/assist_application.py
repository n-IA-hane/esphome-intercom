# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose the Assist policy and HA pipeline on the common application owner."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import ClassVar, TYPE_CHECKING

from ..media.local_application import LocalCallApplication
from ...apps.assist import Assist
if TYPE_CHECKING:
    from .assist_pipeline import AssistConversation
    from .receptionist import TelephoneAgent
    from ..configuration.assist_profiles import AssistProfile


@dataclass(slots=True)
class AssistCall(LocalCallApplication):
    """No-answer keeps the existing conversation, context and RTP consumer."""

    owner: ClassVar[str] = "assist"
    resource_prefix: ClassVar[str] = "assist_application"
    # Keep the caller's first syllable across the quiet end of synthesized speech.
    reply_preroll_ms: ClassVar[int] = 160
    conversation: AssistConversation | None = None
    consumer_task: asyncio.Task[None] | None = None
    policy: Assist | None = None
    profile: AssistProfile | None = None
    telephone_agent: TelephoneAgent | None = None

    async def resume(self):
        self.require_current()

    def ringing_audio(self, country):
        destination = self.session.metadata.get("assist_transfer_destination", "")
        if (self.conversation is not None and self.telephone_agent is None
                and self.session.metadata.get("assist_transfer_result") == "pending"):
            return self.conversation.transfer_audio(country, destination)
        return super(AssistCall, self).ringing_audio(country)

    async def release_media_for_forward(self):
        if self.policy is not None:
            self.policy.stopping("forwarded")
        if self.conversation is not None:
            self.conversation.detached = True
            await self.conversation.stop_turn()
        await LocalCallApplication.release_media_for_forward(self)

    async def close(self, reason):
        if self.policy is not None:
            self.policy.stopping(reason)
        if self.conversation is not None:
            self.conversation.detached = True
            await self.conversation.stop_turn()
        if self.media is not None and self.consumer_task is not None:
            await self.media.stop_consumer(expected=self.consumer_task)
