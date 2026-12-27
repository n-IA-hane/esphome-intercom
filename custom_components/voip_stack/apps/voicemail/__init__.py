# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Mailbox deposit policy over one revocable Call and an explicit archive port."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
import logging
import math
import struct
from typing import Protocol

from ...core.audio_format import AudioFormat
from ...core.media_archive import MediaArchive, ArchiveWriter, ArchiveEntry
from ...pbx.call.application import AudioStream
from ...pbx.application import ApplicationCall, ApplicationFacts
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from ...pbx.call.operations import OperationRevoked

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MailboxAccess:
    enabled: bool
    pin_hash: str = ""


class MailboxServices(Protocol):
    archive: MediaArchive
    def audio(self, reference: str) -> AudioStream: ...
    def speech(self, text: str) -> AudioStream: ...
    def prompt(self, language: str, key: str, **values: object) -> str: ...
    def resolve(self, number: str) -> str: ...
    def access(self, identity: str) -> MailboxAccess: ...
    async def verify_pin(self, pin: str, encoded: str) -> bool: ...
    async def received(self, identity: str, entry: ArchiveEntry) -> None: ...
    def changed(self, identity: str) -> None: ...
    def deleted(self, facts: ApplicationFacts, identity: str, message: str) -> None: ...


@dataclass(frozen=True, slots=True)
class DepositSettings:
    max_seconds: float
    greeting_timeout: float
    greeting_media: str = ""
    account_name: str = ""
    audio_format: str = "wav"
    greeting_text: str = ""


async def recording_tone() -> AsyncGenerator[bytes, None]:
    """Generate the mailbox recording cue as finite signed PCM frames."""
    for start in range(0, 3200, 320):
        yield struct.pack("<320h", *(int(4000 * math.sin(2 * math.pi * index / 16)
            * min(1, index / 80, (3199 - index) / 80)) for index in range(start, start + 320)))


@dataclass(slots=True)
class VoicemailDeposit:
    call: ApplicationCall
    services: MailboxServices
    mailbox_id: str
    settings: DepositSettings
    recorded_caller: str = ""
    skip_greeting: bool = False
    caller_number: str = ""
    caller_name: str = ""
    caller_origin: str = ""
    writer: ArchiveWriter | None = None
    detach_capture: Callable[[], None] | None = None
    removed: bool = False

    async def open_writer(self) -> ArchiveWriter:
        """Open this deposit on the current call before admitting any audio."""
        self.call.require_current()
        self.writer = await self.services.archive.begin(self.mailbox_id,
            caller=self.recorded_caller or self.call.facts.caller,
            caller_number=self.caller_number, caller_name=self.caller_name, caller_origin=self.caller_origin,
            account_name=self.settings.account_name, audio_format=self.settings.audio_format)
        self.call.require_current()
        return self.writer

    async def run(self) -> None:
        """Play the greeting and record accepted caller audio into this mailbox."""
        try:
            writer = await self.open_writer()
            deadline = self.call.time() + self.settings.greeting_timeout

            async def spoken_greeting() -> None:
                async with aclosing(self.services.speech(self.settings.greeting_text)) as chunks:
                    await self.call.play(chunks)

            async def greet() -> None:
                await self.call.answer()
                if not self.call.can_receive:
                    raise ValueError("The caller cannot send voicemail audio")
                await self.call.wait_ready()
                if not self.call.can_send:
                    # A sendonly caller can leave a message without hearing the cue.
                    return
                if not self.skip_greeting and (self.settings.greeting_media or self.settings.greeting_text):
                    try:
                        if self.settings.greeting_media:
                            async with aclosing(self.services.audio(self.settings.greeting_media)) as chunks:
                                await self.call.play(chunks)
                        else:
                            # Keep 200 ms each for the cue, its playout tail
                            # and cancellation of a stalled speech producer.
                            remaining = deadline - self.call.time() - 0.6
                            if remaining > 0:
                                speech = self.call.spawn(spoken_greeting(), name="voicemail-speech")
                                await self.call.wait_operation(speech, timeout=remaining)
                    except OperationRevoked:
                        raise
                    except Exception:
                        self.call.discard_output()
                        _LOGGER.warning("Mailbox greeting unavailable; using recording tone mailbox=%s", self.mailbox_id)
                await self.call.play(recording_tone())
            greeting = self.call.spawn(greet(), name="voicemail-greeting")
            await self.call.wait_operation(greeting, timeout=self.settings.greeting_timeout)
            started = self.call.time()
            def record(pcm: bytes, format: AudioFormat) -> None:
                writer.offer(pcm, format, offset=self.call.time() - started)
            self.detach_capture = self.call.capture(record)
            self.call.record(CallActivityKind.VOICEMAIL_RECORDING, activity_account=self.mailbox_id)
            try:
                failed = self.call.spawn(writer.failed.wait(), name="voicemail-writer-failure")
                await self.call.wait_operation(failed, timeout=self.settings.max_seconds or None)
            except TimeoutError:
                pass
            self.call.finish(TerminationIntent(TerminalReason.COMPLETED,
                observation=CallState.IDLE, detail="voicemail_complete"))
        except OperationRevoked:
            return
        except asyncio.CancelledError:
            self.call.finish(TerminationIntent(TerminalReason.CANCELLED,
                observation=CallState.IDLE, detail="voicemail_cancelled"))
            raise
        except Exception:
            _LOGGER.exception("Voicemail application failed call_id=%s", self.call.facts.call_id)
            self.call.finish(TerminationIntent(TerminalReason.UNAVAILABLE,
                initiator=TerminationInitiator.APPLICATION, observation=CallState.IDLE,
                detail="voicemail_unavailable"))
        finally:
            if self.detach_capture is not None:
                self.detach_capture()
                self.detach_capture = None

    def stopping(self, reason: str) -> None:
        """Remember mailbox removal so a late write cannot announce new mail."""
        self.removed = self.removed or reason == "phone_removed"

    async def close(self) -> None:
        """Detach capture and finish its writer before announcing the stored message."""
        if self.detach_capture is not None:
            self.detach_capture()
            self.detach_capture = None
        if self.writer is not None:
            entry = await self.writer.finish()
            if entry is not None and not self.removed:
                await self.services.received(self.mailbox_id, entry)
