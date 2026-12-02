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

from .core.sip_dialog import notify_media_commit
from .session_cleanup import async_wait_for_cleanup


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
    return all(getattr(previous, key, None) == getattr(candidate, key, None) for key in fields)


@dataclass(slots=True)
class LocalOfferAdmission:
    registry: object
    session: object
    token: object
    control: object
    released: bool = False

    def validate(self):
        if (self.released or not self.session.owns(self.token)
                or self.registry.get_session(self.token.call_id, generation=self.token.generation) is not self.session
                or self.session.control is not self.control or not self.session.video_intent_lock.locked()):
            raise RuntimeError("The local offer no longer owns its call intention")

    def release(self):
        if not self.released:
            self.released = True
            self.session.video_intent_lock.release()


async def admit_local_offer(hass, call_id):
    """Hold the call's media intention before a local offer reaches the wire."""
    from .runtime_data import require_runtime_data

    registry = require_runtime_data(hass).sip
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None or not session.live:
        raise RuntimeError("The local offer has no live call")
    token, control = session.token, session.control
    await session.video_intent_lock.acquire()
    admission = LocalOfferAdmission(registry, session, token, control)
    try:
        admission.validate()
        return admission
    except BaseException:
        admission.release()
        raise


def bind_local_offer_admission(callback, hass, call_id):
    async def acquire(_wire_id):
        return await admit_local_offer(hass, call_id)
    callback.local_offer_admission = acquire
    return callback


def local_offer_is_admitted(session):
    """Permit reentry only through this task's exact, still-held capability."""
    admission = _LOCAL_ADMISSION.get()
    if admission is None or admission.session is not session:
        return False
    admission.validate()
    return True


class _OfferAborted(Exception):
    pass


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

    def publish(baseline, candidate, notification):
        args = (baseline, candidate) if call_id is None else (call_id, baseline, candidate)
        if not endpoint.commit_prepared_reinvite(*args):
            raise _OfferAborted("The accepted SIP answer became obsolete")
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
        notification = None
        factory = (getattr(callback, "local_offer_admission", None)
            or getattr(getattr(callback, "__self__", None), "local_offer_admission", None))

        async def discard():
            nonlocal update
            owned, update = update, None
            if not applied and owned is not None and getattr(owned, "rollback", None) is not None:
                await owned.rollback()

        async def apply(baseline, accepted, *, compensating=False):
            nonlocal update, applied, notification
            update, applied, notification = None, False, None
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
            if cancel_requested.is_set() and not compensating:
                raise _OfferAborted("The local offer caller cancelled during application")
            publish(baseline, accepted, notification)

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
                    publish(previous, candidate, notification)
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

    task = asyncio.create_task(run(), name=f"voip-local-media-{previous.call_id}")
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel_requested.set()
        try:
            await async_wait_for_cleanup(task)
        finally:
            raise
