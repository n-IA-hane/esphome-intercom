# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Settle a locally accepted SIP answer on its permanent media owner.

Refreshes and optional image-size retries use the same path on both SIP roles.
An accepted answer is either applied completely, compensated with a fresh
answer that is itself applied, or retired by the existing dialog lifecycle.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING

from ...core.task_runtime import create_deferred_task
from ...core.sip_dialog import (
    AcceptedMediaCommitResult,
    commit_accepted_media,
    notify_media_commit,
)
from ...core.task_cleanup import async_wait_for_cleanup
from ...pbx.bridge.media_leg import StaleMediaConnection
from .sip_client_types import PreparedDialogMediaUpdate
from .sip_server_state import SipInviteResult


if TYPE_CHECKING:
    from ...pbx.call.control import CallControl
    from ...pbx.call.session import CallSession, CallToken


_LOGGER = logging.getLogger(__name__)
_LOCAL_ADMISSION: ContextVar[LocalOfferAdmission | None] = ContextVar("voip_local_offer_admission", default=None)


def same_media_contract(previous, candidate):
    """Compare the full accepted contract without selecting any new codec."""
    fields = (
        "send_format", "recv_format", "send_formats", "recv_formats",
        "match_received_codec", "audio_payloads", "video_payloads",
        "dtmf_direction", "send_dtmf_formats", "recv_dtmf_formats",
        "remote_rtp_host", "remote_rtp_port", "local_rtp_port", "signaling_host", "source_host",
        "remote_audio_rtcp_host", "remote_audio_rtcp_port", "audio_rtcp_min_interval",
        "audio_rtcp_allowed", "remote_audio_direction", "local_audio_direction",
        "remote_audio_connection_held", "send_video_format", "recv_video_format", "answer_video_format",
        "remote_video_rtp_host", "remote_video_rtp_port", "local_video_rtp_port",
        "remote_video_rtcp_host", "remote_video_rtcp_port", "remote_video_rtcp_mux",
        "remote_video_payload_types", "remote_video_connection_held", "local_video_direction",
    )
    # The primary is compared above. A legacy empty tuple and a one-entry
    # tuple both mean that no alternate receive payload was negotiated.
    return (getattr(previous, "recv_video_formats", ())[1:] == getattr(candidate, "recv_video_formats", ())[1:]
            and getattr(previous, "send_video_formats", ())[1:] == getattr(candidate, "send_video_formats", ())[1:]
            and all(getattr(previous, key, None) == getattr(candidate, key, None) for key in fields))


@dataclass(slots=True)
class LocalOfferAdmission:
    session: CallSession
    token: CallToken
    control: CallControl
    released: bool = False

    def validate(self) -> None:
        registry = self.session.state_runtime
        if (self.released or not self.session.owns(self.token) or registry is None
                or registry.get_session(self.token.call_id, generation=self.token.generation) is not self.session
                or self.session.control is not self.control or not self.session.video_intent_lock.locked()):
            raise StaleMediaConnection("The local offer no longer owns its call intention")

    def release(self) -> None:
        if not self.released:
            self.released = True
            self.session.video_intent_lock.release()


async def admit_local_offer(session: CallSession | None) -> LocalOfferAdmission:
    """Acquire the captured Call's media intention before sending a local offer."""
    if session is None or not session.live:
        raise StaleMediaConnection("The local offer has no live call")
    token, control = session.token, session.control
    await session.video_intent_lock.acquire()
    admission = LocalOfferAdmission(session, token, control)
    try:
        admission.validate()
        return admission
    except BaseException:
        admission.release()
        raise


def local_offer_is_admitted(session):
    """Permit reentry only through this task's exact, still-held capability."""
    admission = _LOCAL_ADMISSION.get()
    if admission is None or admission.session is not session:
        return False
    admission.validate()
    return True


class _OfferAborted(Exception):
    pass


class _AcceptedOwnerSuperseded(Exception):
    """Accepted wire obligations no longer grant upper-layer commit rights."""


class _AcceptedPublicationFailed(Exception):
    """The exact accepted dialog was retired after required publication failed."""


async def apply_endpoint_local_offer(endpoint, prepare, *, call_id=None, initial_owner=None):
    """Prepare, apply and settle one local offer, draining caller cancellation.

    ``prepare`` returns the complete accepted candidate from the SIP owner.
    The application callback cannot rewrite an answer already sent by a peer.
    A compensating offer remains staged until its actual answer is applied.
    """
    active = endpoint.active_dialogs.get(call_id) if call_id is not None else None
    previous = active.invite if active is not None else endpoint.dialog if call_id is None else None
    if previous is None:
        return False
    callback = endpoint.on_media_update
    previous_local = (active.local_sdp_body or active.answer_sdp) if active is not None else previous.local_sdp_body
    cancel_requested = asyncio.Event()

    def current():
        if call_id is None:
            return endpoint.dialog
        return active.invite if endpoint.active_dialogs.get(call_id) is active else None

    def validate(expected, admission):
        if current() is not expected or endpoint.on_media_update is not callback:
            raise _OfferAborted("The SIP dialog or media owner changed")
        if admission is not None:
            admission.validate()
        if initial_owner is not None and (call_id is not None or callback is not None
                or endpoint._invite_task is not initial_owner or initial_owner.done()):
            raise _OfferAborted("The initial INVITE no longer owns its media handoff")

    def publish(baseline, candidate, notification, required):
        args = (baseline, candidate) if call_id is None else (call_id, baseline, candidate)
        if not endpoint.commit_prepared_reinvite(*args):
            raise _OfferAborted("The accepted SIP answer became obsolete")
        try:
            publication = commit_accepted_media(required, candidate)
        except Exception as error:
            terminate(candidate)
            raise _AcceptedPublicationFailed("Accepted owner publication failed") from error
        if publication is AcceptedMediaCommitResult.SUPERSEDED:
            raise _AcceptedOwnerSuperseded("The accepted media owner was replaced")
        notify_media_commit(notification, candidate)

    def terminate(expected):
        if current() is expected:
            # Do not join the refresh task from its own termination path.
            endpoint.bye() if call_id is None else endpoint.send_bye(call_id)

    async def run():
        admission = None
        context_token = None
        candidate = None
        update = None
        applied = False
        notification = required = None
        factory = (getattr(callback, "local_offer_admission", None)
            or getattr(getattr(callback, "__self__", None), "local_offer_admission", None))

        async def discard():
            nonlocal update
            owned, update = update, None
            if not applied and owned is not None and getattr(owned, "rollback", None) is not None:
                await owned.rollback()

        async def apply(baseline, accepted, *, compensating=False):
            nonlocal update, applied, notification, required
            update, applied, notification, required = None, False, None, None
            validate(baseline, admission)
            if callback is not None:
                update = await callback(baseline, accepted, "LOCAL_OFFER")
            validate(baseline, admission)
            if callback is None:
                if initial_owner is None and not same_media_contract(baseline, accepted):
                    raise _OfferAborted("A changed accepted answer has no media owner")
            elif update is None or not 200 <= getattr(update, "status", 200) < 300:
                raise _OfferAborted("The media owner rejected an accepted answer")
            admitted = getattr(update, "media_contract", None)
            if admitted is not None and not same_media_contract(accepted, admitted):
                raise _OfferAborted("The media owner rewrote an already accepted answer")
            if cancel_requested.is_set() and not compensating:
                raise _OfferAborted("The local offer caller cancelled before application")
            preflight = getattr(update, "validate", None)
            if preflight is not None:
                preflight()
            commit = getattr(update, "commit", update if callable(update) else None)
            if commit is not None:
                await commit()
            finalize = getattr(update, "finalize", None)
            if finalize is not None:
                await finalize()
            validate(baseline, admission)
            applied = True
            notification = getattr(update, "on_committed", None)
            required = (update.commit_accepted
                if isinstance(update, (PreparedDialogMediaUpdate, SipInviteResult)) else None)
            if cancel_requested.is_set() and not compensating:
                raise _OfferAborted("The local offer caller cancelled during application")
            publish(baseline, accepted, notification, required)

        try:
            if factory is not None:
                admission = await factory(previous.call_id)
                context_token = _LOCAL_ADMISSION.set(admission)
            validate(previous, admission)
            if cancel_requested.is_set():
                return False
            candidate = await prepare()
            if candidate is None:
                return False
            try:
                await apply(previous, candidate)
                return True
            except (_AcceptedOwnerSuperseded, _AcceptedPublicationFailed):
                # The complete accepted answer remains installed. A stale
                # operation cannot issue another offer on its successor.
                await discard()
                return False
            except BaseException as error:
                # Only uncommitted staging may be discarded. An applied
                # revision is replaced by the complete compensation answer.
                await discard()
                if current() is not previous and current() is not candidate:
                    return False
                if endpoint.on_media_update is not callback:
                    terminate(current())
                    return False
                if applied and current() is previous:
                    publish(previous, candidate, notification, required)
                args = (previous, candidate) if call_id is None else (call_id, previous, candidate)
                kwargs = {} if call_id is None else {"previous_local_sdp": previous_local}
                restored = await endpoint.restore_prepared_reinvite(*args, commit=False, **kwargs)
                if restored is None:
                    return False
                try:
                    await apply(candidate, restored, compensating=True)
                except BaseException:
                    await discard()
                    terminate(candidate)
                if isinstance(error, asyncio.CancelledError):
                    raise
                return False
        except asyncio.CancelledError:
            # Internal cancellation still retires any uncommitted callback.
            await discard()
            if candidate is not None and current() is candidate:
                terminate(candidate)
            raise
        except Exception:
            await discard()
            if candidate is not None and (current() is previous or current() is candidate):
                terminate(current())
            _LOGGER.exception("Local SIP media settlement failed call_id=%s", previous.call_id)
            return False
        finally:
            if context_token is not None:
                _LOCAL_ADMISSION.reset(context_token)
            if admission is not None:
                admission.release()

    task = create_deferred_task(run(), name=f"voip-local-media-{previous.call_id}")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel_requested.set()
        try:
            await async_wait_for_cleanup(task)
        finally:
            raise
