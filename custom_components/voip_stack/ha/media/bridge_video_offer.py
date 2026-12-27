# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Capture the entry's SIP dialog, permanent streams and codec service for a bridge re-INVITE."""

from __future__ import annotations

from functools import partial
import logging

from homeassistant.core import HomeAssistant

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult
from ...core.trace import call_progress
from ...drivers.sip import calls as sip_calls
from ...drivers.sip.bridge_video_binding import VideoBridgeBinding
from ...drivers.sip.bridge_video_update import BridgeVideoUpdate
from ...drivers.sip.sip_client import SipDialog
from ...drivers.sip.sip_listener import SipInvite
from ...drivers.sip.sip_rtp_bridge import SipRtpRelay
from ..runtime.entry import call_runtime_artifacts as _call_registry


_LOGGER = logging.getLogger(__name__)


def relay_side(registry, call_id, wire_id, relay):
    """Resolve orientation from permanent ownership after any reparenting."""
    owner = registry.get_leg_media(call_id, wire_id)
    if owner is None or owner.audio is None:
        return None
    if owner.audio is getattr(relay, "left_media", None):
        return "left"
    if owner.audio is getattr(relay, "right_media", None):
        return "right"
    return None


async def prepare_bridge_video_change[Contract: (SipInvite, SipDialog)](
    hass: HomeAssistant,
    local_ip: str,
    previous: Contract,
    updated: Contract,
    relay: SipRtpRelay,
    *, validate_owner=None, opposite_video_send_format=None, opposite_video_receive_format=None,
) -> MediaUpdateResult[Contract]:
    """Stage one video add, remove or direction change on both dialogs."""

    from ..configuration.config import transport_config
    from ..configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_TRANSCODING
    from .sip_bridge import prepare_pending_video_connection
    from .relay_codecs import RelayCodecs
    from .source_offer import prepare_source_video_update
    from ...drivers.sip.sip_participation_driver import SipLegDriver
    from ..runtime.entry import sip_endpoint_manager

    registry = _call_registry(hass)
    source_call_id = registry.resolve_session_id(updated.call_id)
    session = registry.get_session(source_call_id)
    source_side = relay_side(registry, source_call_id, updated.call_id, relay)
    if session is None or source_side is None:
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    destination_side = "right" if source_side == "left" else "left"
    source_audio = getattr(relay, f"{source_side}_media")
    destination_audio = getattr(relay, f"{destination_side}_media")
    source_legs = [leg for leg in session.legs.values()
        if leg.media is not None and leg.media.audio is source_audio]
    destination_legs = [leg for leg in session.legs.values()
        if (owner := registry.get_leg_media(source_call_id, leg.leg_id)) is not None
        and owner.audio is destination_audio]
    if len(source_legs) != 1 or len(destination_legs) != 1:
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    source_leg = source_legs[0]
    destination_leg = destination_legs[0]
    source_driver = source_leg.driver
    if not isinstance(source_driver, SipLegDriver) or destination_leg.driver is None:
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    dest_call_id = destination_leg.leg_id
    client = sip_calls.sip_client_for(registry, dest_call_id)
    manager = sip_endpoint_manager(hass) if client is None else None
    def destination_current() -> SipDialog | SipInvite | None:
        if client is not None:
            return client.dialog
        return manager.invite_for_call(dest_call_id) if manager is not None else None

    destination_dialog = destination_current()
    if destination_dialog is None or registry.resource_for(source_call_id, "relay") is not relay:
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    call_generation = session.generation
    control = session.control
    destination_driver = destination_leg.driver

    def owns_connection():
        return (
            session.live
            and registry.get_session(source_call_id, generation=call_generation) is session
            and session.control is control
            and registry.resource_for(source_call_id, "relay") is relay
            and source_driver.session is session and source_driver.current()
            and destination_driver.session is session and destination_driver.current()
        )
    cfg = transport_config(hass)
    transcoding = bool(cfg.get(CONF_VIDEO_TRANSCODING, False))

    def reserve(host: str):
        return prepare_pending_video_connection(hass, updated, remote_host=host,
            destination_leg_id=dest_call_id, source_leg_id=updated.call_id,
            call_id=source_call_id, source_side=source_side)

    binding = VideoBridgeBinding(registry=registry, session=session, relay=relay, generation=call_generation,
        source_driver=source_driver, destination_driver=destination_driver,
        destination_leg=destination_leg, source_side=source_side,
        destination_side=destination_side, source_audio=source_audio, destination_audio=destination_audio,
        destination_client=client, current_dialog=destination_current, owns=owns_connection,
        validate_source=validate_owner, reserve_video=reserve, previous_dialog=destination_dialog,
        codecs=RelayCodecs(hass) if transcoding else None,
        offer_peer=partial(prepare_source_video_update, hass, dest_call_id, source_client=client),
        video_enabled=bool(cfg.get(CONF_SIP_VIDEO, False)), transcoding_enabled=transcoding)
    result = await BridgeVideoUpdate(binding, previous, updated).prepare(local_ip,
        opposite_send=opposite_video_send_format, opposite_receive=opposite_video_receive_format)
    if (result is MediaUpdateRefusal.PEER_REFUSED or result is MediaUpdateRefusal.UNSUPPORTED_FORMAT) and owns_connection():
        video = updated.video_format
        if result is MediaUpdateRefusal.PEER_REFUSED:
            status = (client.last_sip_status_code if client is not None
                      else manager.video_reinvite_result(dest_call_id)[0] if manager is not None else 0)
            reason = f"Peer refused re-INVITE (SIP {status})" if status and status >= 300 else "Peer update unavailable"
        else:
            reason = "Incompatible video format" if binding.video_enabled else "Video disabled"
        call_progress(_LOGGER, call_generation, "Video relay update failed | %s | Requested %s %s",
                      reason, video.encoding if video else "video off", video.direction if video else "inactive")
    return result
