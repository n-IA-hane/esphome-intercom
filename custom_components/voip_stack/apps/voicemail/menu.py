# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Telephone mailbox menu over the same restricted Call and archive providers."""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from functools import partial
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

from . import MailboxServices
from ...core.audio_format import AudioFormat, PcmFormat
from ...core.media_archive import ArchiveError, MediaArchive
from ...pbx.input.call_ivr import CallIVR
from ...pbx.plan.mailbox_address import message_selector
from ...pbx.application import ApplicationCall
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.operations import OperationRevoked

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MenuSettings:
    language: str | None
    setup_timeout: float
    prompt_timeout: float
    digit_timeout: float
    interdigit_timeout: float


@dataclass(slots=True)
class VoicemailMenu:
    call: ApplicationCall
    services: MailboxServices
    mailbox_id: str
    caller_endpoint_id: str
    settings: MenuSettings
    ivr: CallIVR | None = None
    message_ids: tuple[str, ...] = ()
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    selection: str = ""

    def _menu(self) -> CallIVR:
        if self.ivr is None:
            raise RuntimeError("The mailbox menu has not acquired keypad input")
        return self.ivr

    async def say(self, key: str, **values: object) -> bool:
        """Play a localized prompt unless queued keypad input already interrupts it."""
        ivr = self._menu()
        if ivr.has_digits:
            return False
        if self.settings.language is None:
            return True
        text = self.services.prompt(self.settings.language, key, **values)
        prompt = self.call.spawn(ivr.play(self.services.speech(text)), name="voicemail-menu-prompt")
        return await self.call.wait_operation(prompt, timeout=self.settings.prompt_timeout)

    async def _authorize(self) -> bool:
        ivr = self._menu()
        if self.settings.language is None and (not self.mailbox_id or self.caller_endpoint_id != self.mailbox_id):
            return False
        if not self.mailbox_id:
            await self.say("mailbox")
            number = await ivr.collect(terminator="#", require_terminator=False,
                timeout=self.settings.interdigit_timeout)
            identity = self.services.resolve(number) if number else ""
            if not identity:
                await self.say("denied")
                return False
            self.mailbox_id = identity
        settings = self.services.access(self.mailbox_id)
        if not settings.enabled:
            await self.say("denied")
            return False
        if self.caller_endpoint_id == self.mailbox_id:
            return True
        encoded = settings.pin_hash
        if encoded:
            for _attempt in range(3):
                await self.say("pin")
                pin = await ivr.collect(maximum=10, terminator="#", require_terminator=True,
                    timeout=self.settings.interdigit_timeout)
                if pin is not None:
                    verified = await self.services.verify_pin(pin, encoded)
                    self.call.require_current()
                    if verified:
                        return True
        await self.say("denied")
        return False

    async def _play_message(self, archive: MediaArchive, identity: str, number: int) -> None:
        ivr = self._menu()
        try:
            entry = archive.message(identity, self.mailbox_id)
        except ArchiveError:
            await self.say("missing")
            return
        if not await self.say("message", number=number, caller=entry["caller"]):
            return
        played = False
        for index, segment in enumerate(entry["segments"]):
            if ivr.has_digits:
                break
            fmt = AudioFormat(segment["sample_rate"], {2: PcmFormat.S16LE, 3: PcmFormat.S24LE, 4: PcmFormat.S32LE}[segment["sample_width"]],
                              segment["channels"], 20)

            async def chunks() -> AsyncGenerator[bytes, None]:
                nonlocal played
                async with aclosing(archive.pcm_frames(identity, self.mailbox_id, index)) as frames:
                    async for pcm in frames:
                        played = True
                        yield pcm

            if not await ivr.play(chunks(), source_format=fmt):
                break
        if played:
            try:
                self.call.require_current()
                await archive.mark_read(identity, self.mailbox_id,
                    on_committed=partial(self.services.changed, self.mailbox_id))
            except ArchiveError:
                return

    async def run(self) -> None:
        """Authorize access and interpret keypad commands against one message snapshot."""
        intent = TerminationIntent(TerminalReason.COMPLETED, detail="voicemail_menu_complete", observation=CallState.IDLE)
        try:
            ivr = self.call.menu()
            self.ivr = ivr
            async def setup() -> None:
                await self.call.answer()
                await self.call.wait_ready()
            admission = self.call.spawn(setup(), name="voicemail-menu-setup")
            await self.call.wait_operation(admission, timeout=self.settings.setup_timeout)
            if not await self._authorize():
                return
            self.call.require_current()
            archive = self.services.archive
            # Numbering is a snapshot. Another call's delete/new message never
            # turns this session's selected number into a different message.
            messages = self.message_ids = tuple(entry["id"] for entry in archive.list(self.mailbox_id))
            self.ready.set()
            self.call.record(CallActivityKind.VOICEMAIL_MENU_READY, activity_account=self.mailbox_id)
            selected, play = 0, True
            if self.selection:
                matches = [i for i, key in enumerate(messages) if message_selector(key) == self.selection]
                if len(matches) != 1:
                    await self.say("missing")
                    return
                selected = matches[0]
            elif not messages:
                await self.say("empty")
                return
            elif self.settings.language is None:
                # The card obtains this call's snapshot before sending 0<number>#.
                # Never start or delete the newest recording by default.
                play = False
            else:
                await self.say("count", count=len(messages))
            while self.call.current:
                if play:
                    await self._play_message(archive, messages[selected], selected + 1)
                    if self.settings.language is None and not ivr.has_digits:
                        return
                    await self.say("choices")
                digit = await ivr.next_digit(timeout=self.settings.digit_timeout)
                if self.settings.language is None and digit != "0" and not (play and digit == "2"):
                    return
                play = False
                if digit == "#":
                    break
                if digit == "0":
                    value = await ivr.collect(terminator="#", require_terminator=self.settings.language is None,
                        timeout=self.settings.interdigit_timeout)
                    if value and 1 <= int(value) <= len(messages):
                        selected, play = int(value) - 1, True
                    elif value is not None:
                        await self.say("invalid")
                elif digit == "1":
                    if selected + 1 < len(messages):
                        selected, play = selected + 1, True
                    else:
                        await self.say("last")
                elif digit == "2":
                    self.call.require_current()
                    message = messages[selected]
                    mailbox = self.mailbox_id
                    facts = self.call.facts

                    def deleted() -> None:
                        self.services.changed(mailbox)
                        self.services.deleted(facts, mailbox, message)

                    try:
                        await archive.delete(message, mailbox, on_committed=deleted)
                    except ArchiveError:
                        await self.say("missing")
                    else:
                        self.call.require_current()
                        await self.say("deleted")
                elif digit == "3":
                    play = True
                elif digit == "*":
                    await self.say("count", count=len(archive.list(self.mailbox_id)))
                    await self.say("choices")
                else:
                    await self.say("invalid")
        except TimeoutError:
            intent = TerminationIntent(TerminalReason.TIMEOUT, detail="voicemail_menu_timeout", observation=CallState.IDLE)
        except OperationRevoked:
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            intent = TerminationIntent(TerminalReason.APPLICATION_FAILED, detail="voicemail_menu_failed", observation=CallState.IDLE)
            _LOGGER.exception("Voicemail menu failed call_id=%s", self.call.facts.call_id)
        finally:
            self.ready.set()
            if self.ivr is not None:
                await self.ivr.close()
            self.call.finish(intent)

    def stopping(self, _reason: str) -> None:
        """Release any waiter still blocked on menu admission."""
        self.ready.set()

    async def close(self) -> None:
        """Release readiness waiters and close this menu's keypad and playback acquisition."""
        self.ready.set()
        if self.ivr is not None:
            await self.ivr.close()
