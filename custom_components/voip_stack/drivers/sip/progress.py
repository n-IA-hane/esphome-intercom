# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate provisional SDP into the pending Dial's common media selection."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ...pbx.call.leg_driver import LegDriver
    from ...pbx.call.operations import CallOperation
    from .sip_participation_driver import SipLegDriver


from .media_leg_updates import prepare_accepted_leg_update
from ...pbx.bridge.early_media import prepare_early_media, selected_early_media
from ...pbx.call.phases import LegKind
from ...pbx.call.session import SessionHandoff
from .sip_client_types import PreparedDialogMediaUpdate
from .sip_local_media import admit_local_offer
from .hold import adopt_sip_media


class SipOfferProgress:
    def __init__(self, destination: SipLegDriver, source: LegDriver, operation: CallOperation) -> None:
        self.destination, self.source, self.operation = destination, source, operation
        self.client, self.session = destination.client, destination.session
        if self.client is None:
            raise ValueError("An outgoing SIP offer requires its UAC driver")
        self.closed = False
        self.selection = None
        self.final_contract = None
        self.answered_progress = None
        self._progress_input = None
        self._progress_audio = None
        self._progress_tag = ""
        self._remove_audio_observer = None
        self._preparations: set[asyncio.Task[PreparedDialogMediaUpdate | None]] = set()
        self.callback = self.prepare
        self.retry_callback = self.retire_transaction
        if self.client.on_provisional_media is not None:
            raise RuntimeError("The offered leg already has a provisional media owner")
        self.client.on_provisional_media = self.callback
        self.client.on_initial_invite_retry = self.retry_callback

    async def indicate(self, status: int) -> None:
        """Forward progress without fabricating alerting or duplicating a selected SDP."""
        if (self.closed or not self.operation.current or self.session.answer_committed
                or not self.source.current() or not self.destination.current()
                or selected_early_media(self.session) is not None):
            return
        if status == 181:
            await self.source.indicate("forwarded")
        elif status == 182:
            await self.source.indicate("queued")
        elif status == 183:
            await self.source.indicate("progress")

    def _stop_observing_audio(self):
        if self._remove_audio_observer is not None:
            self._remove_audio_observer()
            self._remove_audio_observer = None

    def _observe_initial_audio(self, audio):
        """Only the calling document needs notification of the first decoded RTP audio."""
        selected = self.selection
        if self.source.leg.kind != LegKind.BROWSER or selected.received_audio:
            return

        def received(pcm, _fmt):
            if audio.receiver.comfort_noise_active or not any(pcm):
                return
            self._stop_observing_audio()
            if (not self.closed and self.operation.current and not self.session.answer_committed
                    and selected_early_media(self.session) is selected and not selected.adopted):
                selected.received_audio = True
                self.session.state_changed()

        # Packet counters include silence and do not establish that the
        # caller has heard audio. The document also observes its playout.
        self._remove_audio_observer = audio.observe_pcm(received)

    async def prepare(self, candidate):
        """Keep a provisional READY wait owned by this exact Call operation.

        Retiring the offer cancels its media preparation, not the SIP response
        pump. The latter must remain able to settle CANCEL/487 or a late 2xx.
        """
        if self.closed or not self.operation.current:
            return None
        task = self.operation.spawn(self._prepare(candidate), name=f"provisional-media:{id(self):x}")
        self._preparations.add(task)
        try:
            return await task
        except asyncio.CancelledError:
            if task.cancelled() and (self.closed or not self.operation.current):
                return None
            raise
        finally:
            self._preparations.discard(task)

    async def _prepare(self, candidate):
        if self.closed:
            return None
        if self.session.answer_committed:
            if self.answered_progress is not None:
                return await self._prepare_progress_input(candidate)
            return None
        self.operation.require_current()
        self.destination.require_current()
        self.source.require_current()
        current = selected_early_media(self.session)
        if current is not None and (
            current is not self.selection
            or candidate.remote_tag != self.destination.leg.early_dialog_tag
        ):
            return None
        admission = await admit_local_offer(self.session)
        prepared = update = None
        previous = self.selection

        def validate():
            admission.validate()
            self.operation.require_current()
            self.destination.require_current()
            self.source.require_current()
            if (self.closed or self.client.on_provisional_media is not self.callback
                    or self.client.dialog is not None
                    or self.client.early_dialogs.get(candidate.remote_tag) is not candidate):
                raise RuntimeError("The provisional SIP dialog changed")
            if previous is not None:
                previous.validate()
                if self.destination.leg.early_dialog_tag != candidate.remote_tag:
                    raise RuntimeError("Another early SIP dialog owns the selected media")

        try:
            validate()
            if previous is None:
                audio = self.destination.acquire_audio(candidate)
                destination = self.destination.ports.create_media_endpoint(
                    self.session.call_id, self.destination.leg_id, audio, candidate)
                prepared = await prepare_early_media(self.session, self.source,
                    self.destination, destination, operation=self.operation)
                if prepared is None:
                    admission.release()
                    return None
            else:
                update = await prepare_accepted_leg_update(self.destination.registry,
                    self.session.call_id, candidate, candidate, validate_owner=validate,
                    before_commit=lambda: self.operation.commit(previous.validate),
                    include_video=False)
            validate()
        except BaseException:
            try:
                if prepared is not None:
                    await prepared.rollback()
                if update is not None:
                    await update.rollback()
            finally:
                admission.release()
            raise

        async def commit():
            try:
                validate()
                if prepared is not None:
                    self.selection = prepared.commit()
                else:
                    await update.commit()
                value = self.selection
                value.validate()
                await self.source.indicate("progress", media=value.backend)
                prime = getattr(value.relay, "prime_silence", None)
                if prime is not None:
                    prime("right")
            except BaseException:
                admission.release()
                raise

        def commit_accepted(actual):
            try:
                validate()
                if actual is not candidate:
                    raise RuntimeError("The accepted early media contract changed")
                with SessionHandoff(self.session.state_runtime, self.session):
                    if update is not None and update.commit_accepted is not None:
                        update.commit_accepted(actual)
                    else:
                        adopt_sip_media(self.destination, actual)
                    self.operation.commit(
                        lambda: self.destination.leg.observe_early_media(actual.remote_tag)
                    )
                    if prepared is not None:
                        self._observe_initial_audio(audio)
            finally:
                admission.release()

        async def rollback():
            try:
                if update is not None:
                    await update.rollback()
                if prepared is not None:
                    await prepared.rollback()
            finally:
                admission.release()

        return PreparedDialogMediaUpdate(commit, rollback=rollback, validate=validate,
            media_contract=candidate, commit_accepted=commit_accepted)

    def release_progress_input(self):
        token, self._progress_input = self._progress_input, None
        self._progress_tag = ""
        if token is not None:
            token.detach()
            self.answered_progress.release(self)

    async def _prepare_progress_input(self, candidate):
        """Decode only this offered leg. No caller consumer, RTP or keypad is connected."""
        from ...core.audio_format import LOCAL_PCM_FORMAT
        from .audio_contract import audio_contract_from_negotiated

        if self._progress_tag and self._progress_tag != candidate.remote_tag:
            return None
        allowed = (candidate.local_audio_direction in {"recvonly", "sendrecv"}
            and candidate.remote_audio_direction in {"sendonly", "sendrecv"}
            and not candidate.remote_audio_connection_held)

        def validate():
            self.operation.require_current()
            self.source.require_current()
            self.destination.require_current()
            if (self.closed or self.client.dialog is not None
                    or self.client.on_provisional_media is not self.callback
                    or self.client.early_dialogs.get(candidate.remote_tag) is not candidate):
                raise RuntimeError("The offered progress dialog changed")

        validate()
        audio = self.destination.acquire_audio(candidate)
        if audio.attachment is not self._progress_input:
            return None
        self._progress_audio = audio
        await audio.start(reporting=False)
        validate()
        update = None
        if audio.contract != audio_contract_from_negotiated(candidate):
            update = await prepare_accepted_leg_update(self.destination.registry,
                self.session.call_id, candidate, candidate, validate_owner=validate,
                reporting=False, include_video=False)

        def received(pcm, fmt):
            if (self.closed or self.client.dialog is not None or not self.operation.current
                    or self._progress_input is None or not self._progress_input.current
                    or not self.source.current() or not self.destination.current()
                    or audio.receiver.comfort_noise_active):
                return
            self.answered_progress.receive(self, pcm, fmt)

        async def commit():
            validate()
            if update is not None:
                await update.commit()

        def accepted(actual):
            validate()
            if actual is not candidate or audio.attachment is not self._progress_input:
                raise RuntimeError("The provisional receiver changed")
            if update is not None:
                update.commit_accepted(actual)
            else:
                adopt_sip_media(self.destination, actual)
            if not allowed:
                self.release_progress_input()
            elif self._progress_input is None:
                prepared = audio.prepare_consumer(self, on_pcm=received,
                    pcm_format=LOCAL_PCM_FORMAT, on_dtmf=lambda _report: None)
                self._progress_input = prepared.commit(flush=False)
                self._progress_tag = actual.remote_tag
                audio.flush_pending()

        return PreparedDialogMediaUpdate(commit, rollback=update.rollback if update is not None else None,
            validate=validate, media_contract=candidate, commit_accepted=accepted)

    async def _accept_progress_final(self, candidate):
        """An answered offer can change its provisional codec, address and direction."""
        from .audio_contract import audio_contract_from_negotiated

        self.release_progress_input()
        audio = self._progress_audio
        if audio is not self.client.audio_media:
            raise RuntimeError("The provisional receiver has been replaced")
        if audio.contract == audio_contract_from_negotiated(candidate):
            return

        def validate():
            self.operation.require_current()
            self.destination.require_current()
            if self.closed or self.client.dialog is not candidate or audio.attachment is not None:
                raise RuntimeError("The provisional receiver lost ownership")

        validate()
        update = await prepare_accepted_leg_update(self.destination.registry, self.session.call_id,
            candidate, candidate, validate_owner=validate, include_video=False)
        try:
            await update.commit()
            update.commit_accepted(candidate)
        except BaseException:
            await update.rollback()
            raise

    async def accept_final(self) -> None:
        """Apply the final peer SDP on the already allocated early media leg."""
        self._stop_observing_audio()
        value, candidate = self.selection, self.client.dialog
        if self._progress_audio is not None and candidate is not None and candidate is not self.final_contract:
            await self._accept_progress_final(candidate)
            self.final_contract = candidate
            return
        if value is None or value.adopted or candidate is self.final_contract:
            return
        admission = await admit_local_offer(self.session)
        update = None

        def validate():
            admission.validate()
            value.validate()
            if self.closed or self.client.dialog is not candidate or candidate is None:
                raise RuntimeError("The final SIP answer changed during media preparation")

        try:
            validate()
            update = await prepare_accepted_leg_update(self.destination.registry,
                self.session.call_id, candidate, candidate, validate_owner=validate,
                before_commit=lambda: self.operation.commit(validate))
            validate()
            await update.commit()
            if update.commit_accepted is not None:
                update.commit_accepted(candidate)
            self.final_contract = candidate
        except BaseException:
            if update is not None:
                await update.rollback()
            raise
        finally:
            admission.release()

    async def close(self):
        self.closed = True
        if self.client.on_provisional_media is self.callback:
            self.client.on_provisional_media = None
        if self.client.on_initial_invite_retry is self.retry_callback:
            self.client.on_initial_invite_retry = None
        await self.retire_transaction()

    async def retire_transaction(self):
        """Drain rejected early media while retaining this Dial, driver and socket."""
        self._stop_observing_audio()
        self.release_progress_input()
        self.final_contract = None
        preparations = tuple(self._preparations)
        for task in preparations:
            if not task.done():
                task.cancel()
        failures = []
        if preparations:
            outcomes = await asyncio.gather(*preparations, return_exceptions=True)
            failures.extend(error for error in outcomes
                if isinstance(error, BaseException)
                and not isinstance(error, asyncio.CancelledError))
        captured, self.selection = self.selection, None
        if captured is not None:
            try:
                await captured.close()
            except BaseException as error:
                failures.append(error)
        if failures:
            raise BaseExceptionGroup("Provisional media retirement failed", failures)
