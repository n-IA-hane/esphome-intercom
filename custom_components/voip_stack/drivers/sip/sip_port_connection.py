# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP negotiation of a permanent audio port connected to native frame media.

The peer owns its accepted SDP and transports. Its PCM consumer can change
without forcing the other endpoint to adopt a shared codec or RTP identity.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
import logging
from typing import Protocol, TYPE_CHECKING

from ...core.media.update import MediaUpdateRefusal
from ...core.sdp import build_answer_directional
from ...pbx.bridge.media_leg import StaleMediaConnection
from .dialog_signaling import MediaStrategy


if TYPE_CHECKING:
    from ...core.media_address import MediaEndpoint
    from .sip_client_types import SipDialog
    from .sip_server_state import SipInvite


class PortVideoAdmission(Protocol):
    @property
    def current(self) -> bool: ...

    async def admit_remote_video[Contract: (SipInvite, SipDialog)](
        self, candidate: Contract, /
    ) -> tuple[Contract, Mapping[str, MediaEndpoint] | None]: ...

    def remote_video_committed(self, contract: SipInvite | SipDialog, method: str, /) -> None: ...


_LOGGER = logging.getLogger(__name__)


def prepare_port_strategy(
    driver, connection, prepared, *, side: str, current_video: Callable[[], PortVideoAdmission | None],
    publish_identity: Callable[[str, str], None],
) -> None:
    attachment = prepared.attachment

    def validate():
        if not driver.current():
            raise StaleMediaConnection("The SIP port's participation changed")
        session = driver.session
        if (not attachment.current
                or driver.registry.resource_for(session.call_id, "relay") is not connection):
            raise StaleMediaConnection("The SIP port's conversation changed")
        return True

    async def prepare_update(previous, candidate, method, *, local_ip=None):
        from .media_leg_updates import decline_video_contract, prepare_accepted_leg_update
        from .sip_local_media import admit_local_offer
        validate()
        session = driver.session
        # A remote re-offer cannot lift a local participant's hold. Permit
        # refreshes that preserve the hold direction and keep video inactive.
        if (method != "LOCAL_OFFER" and any(
                item.accepted_media is not None and item.accepted_media.local_hold_requested
                for item in session.legs.values())
                and (candidate.remote_audio_direction != "inactive"
                     and not (candidate.remote_audio_direction == "recvonly" and previous.local_audio_direction == "sendonly")
                     or candidate.video_format is not None and candidate.video_format.direction != "inactive")):
            return MediaUpdateRefusal.PEER_REFUSED
        if method != "LOCAL_OFFER" and session.video_intent_lock.locked():
            return MediaUpdateRefusal.NEGOTIATION_PENDING
        admission = None if method == "LOCAL_OFFER" else await admit_local_offer(session)
        result = relation = None
        def current():
            validate()
            if admission is not None:
                admission.validate()
            if relation is not None and not relation.current:
                raise StaleMediaConnection("The document receiving the SIP offer changed")
        def release():
            if admission is not None:
                admission.release()
        try:
            current()
            owner = driver.leg.media
            accepted = candidate
            endpoints = None
            if method != "LOCAL_OFFER":
                relation = current_video()
                if relation is not None:
                    accepted, endpoints = await relation.admit_remote_video(candidate)
            # Only a composed document adapter may admit a new video stream
            # on this audio connection. Other backends retain their own policy.
            if method != "LOCAL_OFFER" and relation is None and candidate.video_format is not None and owner.video is None:
                accepted = decline_video_contract(candidate)
            answer = ""
            if local_ip is not None:
                from .sip_server_state import answered_media_contract
                video = {}
                if accepted.video_format is not None and owner.video is not None:
                    video = {"video_port": owner.video.local_port,
                        "video_format": accepted.answer_video_format}
                    if relation is not None:
                        video["video_direction"] = accepted.answer_video_format.direction
                answer = build_answer_directional(local_ip, local_ip, owner.audio.local_port,
                    accepted.send_format, accepted.recv_format, recv_formats=accepted.recv_formats,
                    send_formats=accepted.send_formats, remote_sdp=accepted.remote_sdp,
                    audio_rtcp=accepted.audio_rtcp_min_interval > 0,
                    dtmf_direction=accepted.dtmf_direction, **video)
                accepted = answered_media_contract(accepted, answer)
            result = await prepare_accepted_leg_update(driver.registry, session.call_id,
                previous, accepted, validate_owner=current)
        except BaseException:
            release()
            raise
        async def rollback():
            try:
                await result.rollback()
            finally:
                release()
        def commit_accepted(actual):
            try:
                result.commit_accepted(actual)
            finally:
                release()
        def notify(actual):
            if result.on_committed is not None:
                result.on_committed(actual)
            if relation is not None:
                relation.remote_video_committed(actual, method)
        return replace(result, rollback=rollback, commit_accepted=commit_accepted,
            on_committed=notify, endpoints=endpoints, answer_description=answer,
            video_format=accepted.answer_video_format,
            video_port=(owner.video.local_port if owner.video is not None
                and accepted.video_format is not None else 0))

    async def incoming(local_ip, previous, candidate, method, *, validate_owner=None):
        if validate_owner is not None:
            validate_owner()
        try:
            return await prepare_update(previous, candidate, method, local_ip=local_ip)
        except (ValueError, StaleMediaConnection):
            _LOGGER.debug("Incoming SIP port media offer refused", exc_info=True)
            if method == "LOCAL_OFFER":
                raise
            return MediaUpdateRefusal.PREPARATION_FAILED

    async def outgoing(previous, candidate, method):
        try:
            return await prepare_update(previous, candidate, method)
        except (ValueError, StaleMediaConnection):
            _LOGGER.debug("Outgoing SIP port media offer refused", exc_info=True)
            if method == "LOCAL_OFFER":
                raise
            return MediaUpdateRefusal.PREPARATION_FAILED

    def info(digit, duration_ms):
        if attachment.current and connection.connected:
            connection.receive_dtmf(side, digit, "sip_info", duration_ms=duration_ms)

    def identity(name, uri):
        try:
            validate()
        except StaleMediaConnection:
            return
        publish_identity(name, uri)

    attachment.signaling = MediaStrategy(prepare=outgoing,
        prepare_incoming=incoming, on_info_dtmf=info, on_identity=identity,
        kind="port_connection")
