# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Route a SIP offer to the exact admitted media attachment."""

from __future__ import annotations

from dataclasses import replace
import logging

from homeassistant.core import HomeAssistant

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult
from ...core.sip_dialog import AcceptedMediaSuperseded
from ...core.sdp import build_answer_directional
from ...core.task_cleanup import run_cleanup
from ...drivers.sip.bridge_contract import remote_offer_sdp
from ...drivers.sip.media_update import incoming_media_result
from .application_offer import prepare_application_offer
from .bridge_offer import prepare_bridge_offer
from .document_offer import prepare_document_offer
from .preanswered_offer import prepare_preanswered_offer
from .sip_offer import SipMediaOffer
from .local_call_media import LocalCallMedia
from ...pbx.bridge.media_leg import StaleMediaConnection
from ...pbx.call.session import SessionHandoff
from ..runtime.entry import call_runtime_artifacts as _call_registry
from ...drivers.sip.sip_client_types import SipDialog
from ...drivers.sip.sip_listener import SipInvite, SipInviteResult


_LOGGER = logging.getLogger(__name__)


async def async_prepare_media_update(
    hass: HomeAssistant,
    local_ip: str,
    previous: SipInvite,
    updated: SipInvite,
    method: str,
) -> SipInviteResult:
    result = await prepare_incoming_media_update(hass, local_ip, previous, updated, method)
    return await incoming_media_result(result)


async def prepare_incoming_media_update(
    hass: HomeAssistant, local_ip: str, previous: SipInvite, candidate: SipInvite, method: str,
) -> MediaUpdateResult[SipInvite]:
    """Dispatch a UAS offer through the exact current consumer token."""
    registry = _call_registry(hass)
    session = registry.get_session(registry.resolve_session_id(candidate.call_id))
    owner = registry.get_leg_media(session.call_id, candidate.call_id) if session is not None else None
    attachment = owner.audio.attachment if owner is not None and owner.audio is not None else None
    if attachment is None:
        # A preanswered leg has no consumer yet. Its own core boundary validates
        # the pending source descriptor and disallows an intervening route.
        return await _prepare_route_media_update(hass, local_ip, previous, candidate, method)
    strategy = attachment.signaling
    if strategy is None or not attachment.current:
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    token, control = session.token, session.control

    def validate():
        if session.control is not control:
            raise StaleMediaConnection("The incoming SIP media owner changed during preparation")
        if (registry.get_session(token.call_id, generation=token.generation) is not session
                or not session.live or not session.owns(token)
                or registry.get_leg_media(session.call_id, candidate.call_id) is not owner
                or not attachment.current or attachment.signaling is not strategy):
            raise StaleMediaConnection("The incoming SIP media strategy changed during preparation")

    if method == "LOCAL_OFFER":
        from ...drivers.sip.media_leg_updates import prepare_accepted_leg_update
        result = await prepare_accepted_leg_update(registry, session.call_id, previous, candidate,
            validate_owner=validate)
    elif strategy.prepare_incoming is not None:
        result = await strategy.prepare_incoming(local_ip, previous, candidate, method,
            validate_owner=validate)
    else:
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    if isinstance(result, MediaUpdateRefusal):
        return result
    old_validate = result.validate
    required_commit = result.commit_accepted

    def preflight():
        validate()
        if old_validate is not None:
            old_validate()

    def commit_accepted(actual):
        if (not session.owns(token) or session.control is not control
                or not attachment.current or attachment.signaling is not strategy):
            raise AcceptedMediaSuperseded("The accepted incoming media owner changed")
        with SessionHandoff(registry, session):
            required_commit(actual)
            if method == "LOCAL_OFFER" and strategy.on_accepted is not None:
                strategy.on_accepted(actual)

    original_commit = result.commit

    async def commit():
        preflight()
        await original_commit()

    return replace(result, commit=commit, validate=preflight,
        commit_accepted=commit_accepted)


async def _prepare_route_media_update[Contract: (SipInvite, SipDialog)](
    hass: HomeAssistant,
    local_ip: str,
    previous: Contract,
    updated: Contract,
    method: str,
    *, validate_owner=None, opposite_video_send_format=None, opposite_video_receive_format=None,
) -> MediaUpdateResult[Contract]:
    """Validate and stage one in-dialog offer without mutating live media."""

    registry = _call_registry(hass)
    # An answer to our own offer is already authoritative. Apply that leg
    # directly; connected-offer policy must not send another peer offer.
    from ...drivers.sip.sip_rtp_bridge import SipRtpRelay
    if method == "LOCAL_OFFER" and isinstance(registry.resource_for(updated.call_id, "relay"), SipRtpRelay):
        from ...drivers.sip.media_leg_updates import prepare_accepted_leg_update
        return await prepare_accepted_leg_update(registry, updated.call_id, previous, updated,
            validate_owner=validate_owner)
    result = await _async_prepare_media_update(hass, local_ip, previous, updated, method,
        validate_owner=validate_owner, opposite_video_send_format=opposite_video_send_format,
        opposite_video_receive_format=opposite_video_receive_format)
    relay = registry.resource_for(registry.resolve_session_id(updated.call_id), "relay")
    if (isinstance(result, MediaUpdateRefusal)
            and result not in {MediaUpdateRefusal.UNKNOWN_PARTICIPATION, MediaUpdateRefusal.NEGOTIATION_PENDING,
                MediaUpdateRefusal.STALE_ATTACHMENT}
            and method != "LOCAL_OFFER" and isinstance(relay, SipRtpRelay)
            and (previous.video_format is not None or updated.video_format is not None)):
        from ...drivers.sip.media_leg_updates import prepare_connected_audio_only_offer
        try:
            prepared = await prepare_connected_audio_only_offer(registry, updated.call_id,
                relay, previous, updated, validate_owner=validate_owner)
        except StaleMediaConnection:
            return MediaUpdateRefusal.STALE_ATTACHMENT
        accepted = prepared.contract
        owner = registry.get_leg_media(registry.resolve_session_id(updated.call_id), updated.call_id)
        try:
            answer = build_answer_directional(local_ip, local_ip, owner.audio.local_port,
                accepted.send_format, accepted.recv_format,
                recv_formats=accepted.recv_formats, send_formats=accepted.send_formats,
                audio_rtcp=accepted.audio_rtcp_min_interval > 0,
                remote_sdp=remote_offer_sdp(accepted), dtmf_direction=accepted.dtmf_direction,
                audio_direction=accepted.local_audio_direction, video_port=0,
                video_format=updated.answer_video_format, video_direction="inactive")
        except BaseException:
            await run_cleanup(prepared.rollback, name="voip-declined-video-answer-discard")
            raise
        return replace(prepared, answer_description=answer)
    return result


async def _async_prepare_media_update[Contract: (SipInvite, SipDialog)](
    hass: HomeAssistant,
    local_ip: str,
    previous: Contract,
    updated: Contract,
    method: str,
    *, validate_owner=None, opposite_video_send_format=None, opposite_video_receive_format=None,
) -> MediaUpdateResult[Contract]:
    """Validate and stage one in-dialog offer without mutating live media."""

    registry = _call_registry(hass)
    wire_call_id = updated.call_id
    if wire_call_id != previous.call_id:
        return MediaUpdateRefusal.UNKNOWN_PARTICIPATION
    call_id = registry.resolve_session_id(wire_call_id)
    session = registry.get_session(call_id)
    participants = ([leg for leg in session.legs.values()
        if (leg.sip_call_id or leg.leg_id) == wire_call_id] if session is not None else [])
    if len(participants) != 1 or participants[0].driver is None:
        return MediaUpdateRefusal.UNKNOWN_PARTICIPATION
    participant = participants[0]
    offer = SipMediaOffer(hass, registry, session, participant, local_ip, previous, updated, method)
    preanswered = registry.resource_for(call_id, "preanswered")
    current_media = registry.resource_for(call_id, "relay")
    descriptor = registry.resource_for(call_id, "softphone_media")
    if isinstance(preanswered, dict) and current_media is None and descriptor is None:
        if isinstance(updated, SipInvite):
            return await prepare_preanswered_offer(offer, preanswered)
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    owner = registry.get_leg_media(call_id, wire_call_id)
    application = session.control.application
    if (application is not None and owner is not None and owner.audio is not None
            and application.media is owner.audio):
        receipt = application.commit_receipt
        if receipt is None:
            return MediaUpdateRefusal.MISSING_ATTACHMENT

        def validate():
            receipt.require_current()
            if (registry.get_leg_media(call_id, wire_call_id) is not owner
                    or owner.audio is not receipt.media):
                raise RuntimeError("The application signaling leg ended during offer preparation")

        return await prepare_application_offer(offer, owner.audio.local_port, validate)

    if isinstance(updated, SipInvite) and isinstance(descriptor, dict) and descriptor.get("invite") is not None:
        return await prepare_document_offer(offer, descriptor)

    relay = current_media
    if relay is None:
        _LOGGER.warning(
            "SIP media update rejected without media owner call_id=%s "
            "softphone=%s relay=%s",
            call_id,
            registry.resource_for(call_id, "softphone_media") is not None,
            relay is not None,
        )
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    if isinstance(relay, LocalCallMedia):
        from ...drivers.sip.video_media_leg import VideoHoldConnection
        source_revision = relay.source_revision
        application = registry.resource_for(call_id, "parking")
        control = session.control

        def validate():
            if (not session.live or session.control is not control
                    or registry.get_session(call_id, generation=session.generation) is not session
                    or registry.resource_for(call_id, "relay") is not relay
                    or relay.source_revision != source_revision
                    or application is not None and registry.resource_for(call_id, "parking") is not application):
                raise RuntimeError("The local application media owner changed")

        def apply_source(accepted):
            relay.update_source(accepted)
            owner = registry.get_leg_media(call_id, previous.call_id)
            stream = owner.video if owner is not None else None
            consumer = stream.attachment.owner if stream is not None and stream.attachment is not None else None
            relay.video_hold = consumer if isinstance(consumer, VideoHoldConnection) else None
            if application is not None:
                application.invite = accepted
            if registry.artifact_for(call_id, "pending_invite") is not None:
                registry.set_pending_invite(call_id, accepted)
        return await prepare_application_offer(offer, relay.local_rtp_port, validate, apply_source=apply_source)

    return await prepare_bridge_offer(
        offer, relay, validate_owner=validate_owner,
        opposite_video_send_format=opposite_video_send_format,
        opposite_video_receive_format=opposite_video_receive_format,
    )
