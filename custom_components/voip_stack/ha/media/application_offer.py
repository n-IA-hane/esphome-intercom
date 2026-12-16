# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare the SIP answer for a retained application and its permanent audio."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult
from ...core.sdp import build_answer_directional
from ...core.task_cleanup import run_cleanup
from ...drivers.sip.bridge_contract import remote_offer_sdp
from ...drivers.sip.hold import SipMediaContract
from ...drivers.sip.media_leg_updates import prepare_application_leg_update
from ...drivers.sip.sip_client_types import SipDialog
from ...drivers.sip.sip_server_state import SipInvite
from .sip_offer import SipMediaOffer


async def prepare_application_offer[Contract: (SipInvite, SipDialog)](
    offer: SipMediaOffer[Contract], audio_port: int, validate: Callable[[], None], *,
    apply_source: Callable[[SipMediaContract], None] | None = None,
) -> MediaUpdateResult[Contract]:
    """Stage an application offer and publish its accepted inactive video and duplex audio."""
    prepared = None
    try:
        prepared = await prepare_application_leg_update(
            offer.registry, offer.session.call_id, offer.previous, offer.updated,
            local_offer=offer.method == "LOCAL_OFFER", validate_owner=validate,
        )
        accepted = prepared.contract
        answer = build_answer_directional(
            offer.local_ip, offer.local_ip, audio_port, accepted.send_format, accepted.recv_format,
            recv_formats=accepted.recv_formats, send_formats=accepted.send_formats,
            audio_rtcp=accepted.audio_rtcp_min_interval > 0, remote_sdp=remote_offer_sdp(accepted),
            dtmf_direction=accepted.dtmf_direction, audio_direction=accepted.local_audio_direction,
            video_port=prepared.video_port or 0,
            video_format=accepted.answer_video_format or offer.updated.answer_video_format, video_direction="inactive",
        )
    except BaseException as error:
        if prepared is not None:
            await run_cleanup(prepared.rollback, name="voip-application-offer-discard")
        if isinstance(error, (RuntimeError, TypeError, ValueError)):
            return MediaUpdateRefusal.PREPARATION_FAILED
        raise

    async def commit():
        await prepared.commit()
        if apply_source is not None:
            validate()
            apply_source(accepted)

    return replace(prepared, answer_description=answer, commit=commit)
