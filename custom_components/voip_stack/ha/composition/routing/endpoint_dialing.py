# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Endpoint member resolution and outbound SIP leg construction."""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.core import HomeAssistant

from ...configuration.codec_settings import trunk_codec_policy
from ....core.codec_policy import CodecPolicy
from ...configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_TRANSCODING
from ...runtime.tasks import create_runtime_task
from ....drivers.sip.inbound_identity import inbound_from_uri
from ...sip.caller_identity import outbound_identity
from .endpoint_routing import EndpointRouteResolver, is_ha_target, logical_endpoint_for_member
from ....pbx.plan.peer_media_profile import peer_video_codec
from ....drivers.sip.peer_capabilities import bridge_audio_profile, sip_target_rtp_audio_profile
from ....drivers.sip.contact_targets import explicit_udp_address_book_route
from ....core.media.ports import RtpPortReservation
from ...media.media_ports import reserve_rtp_ports
from ....drivers.ws.dial import BrowserLeg
from ....drivers.sip.outbound_attempts import OutboundLeg
from ....pbx.plan.pbx_routing import roster_entry_for_target
from ....pbx.call.causes import TerminalReason
from ....pbx.plan.errors import PlanAdmissionError
from ....pbx.plan.directory_aliases import peer_for_target
from ....pbx.plan.peer import sip_uri_for_peer
from ...runtime.entry import preferred_browser_phone, sip_trunk
from ....drivers.sip.trunk_signaling import reuse_registered_trunk_flow
from ...sip.trunk_selection import trunk_destination_uri
from ....pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS
from ...sip.trunk_access import call_external_call_denied, is_any_trunk_uri
from ....core.sip import make_call_id, parse_sip_uri, sip_endpoints_equal, sip_uri_targets_listener
from ...media.sip_bridge import prepare_pending_video_connection
from ....core.media.bridge_video import video_bridge_offer_formats
from ....pbx.account.phone_endpoint import EndpointKind
from ....drivers.sip.sip_client import SipCallClient

if TYPE_CHECKING:
    from ....pbx.call.leg_driver import LegDriver
    from ....pbx.dial.offers import IncomingPresentation
    from ....pbx.plan.peer import Peer
    from ....pbx.plan.roster import RosterEntry
    from ....drivers.sip.sip_listener import SipInvite

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True, kw_only=True)
class OutboundLegPolicy:
    """Policy differences applied by the common outbound-leg builder."""

    local_uri_user: str = ""
    call_id: str = ""
    local_identity_uri: str = ""
    auth_username: str = ""
    username: str = ""
    password: str = ""
    outbound_proxy: str = ""
    reuse_registered_flow: bool = True
    use_trunk_flow: bool = False
    allow_video: bool = True
    trunk_id: str = ""


def _incoming_icon(hass, member_entry, uri, invite, source_call_id, source_driver, offer):
    """Choose one picture for the selected registration and the admitted caller."""
    from ...runtime.entry import runtime_data

    if member_entry is None or not member_entry.sip_contacts.registered:
        return "", False
    contact = next((row for row in member_entry.sip_contacts.contacts()
                    if row.uri == uri and row.lease is not None), None)
    runtime = runtime_data(hass)
    if contact is None or runtime is None or runtime.sip is None:
        return "", False
    # Standard SIP clients (including softphones) can ignore an optional
    # Call-Info icon. Only a verified vendor profile selects Caller-Image.
    ua = contact.media.user_agent
    if ua.startswith("ESPHome-VoIP-Stack") and "Call-Info-Icon/1" not in ua.split():
        return "", False
    png = bool(runtime.physical_phones and "caller_image_png_96" in runtime.physical_phones.contact_presentation(contact.lease))
    call_id = source_call_id or (source_driver.session.call_id if source_driver is not None
                                 else getattr(invite, "call_id", ""))
    session = runtime.sip.get_session(call_id) if call_id else None
    if session is None or not session.live:
        return "", False
    if source_driver is not None and (source_driver.session is not session or not source_driver.current()):
        return "", False

    from ...contacts.call_photo import call_photo_id, caller_photo_visible
    from ...contacts.photo_http import offered_photo, person_photo_url, phone_photo_url

    trunk = (session.routing_origin.inbound_trunk_id or session.routing_origin.ingress == "trunk"
             or getattr(invite, "received_via_trunk", False))
    url = ""
    receiver = runtime.endpoints.by_username(contact.lease.account_username)
    source = source_driver.endpoint_id if source_driver else session.participants.source_endpoint_id
    if not receiver or not caller_photo_visible(hass, runtime, session, receiver.endpoint_id, "" if trunk else source):
        return "", False

    if trunk or source == session.participants.source_endpoint_id:
        pid = offered_photo(hass, receiver.endpoint_id, offer.caller_photo_ref) if offer and offer.caller_photo_ref else ""
        pid = call_photo_id(hass, runtime, session, "recipient", receiver.endpoint_id, offer, pid)
        if pid:
            url = phone_photo_url(hass, runtime, pid, png=png)
    if not url and not trunk:
        # The retained participant owns the next offer during a transfer.
        url = person_photo_url(hass, source, png=True) if png else person_photo_url(hass, source)
    if png and len(url) > 127:
        return "", False
    return url, png


@dataclass(slots=True)
class EndpointDialer:
    """Resolve phonebook members and construct unstarted outbound legs."""

    hass: HomeAssistant
    local_ip: str
    config: dict[str, Any]
    route_resolver: EndpointRouteResolver
    sip_uri_transport: Callable[..., str]
    enable_reused_tcp_connection: Callable[..., bool]
    advertised_ip: Callable[[str, str], str] | None = None

    def _advertised_ip(self, entry, uri) -> str | None:
        """Choose the public address from the selected registration, never its advertised Contact."""
        if self.advertised_ip is None or entry is None or not entry.sip_contacts.registered:
            return None
        from ...runtime.entry import sip_registrar

        registrar = sip_registrar(self.hass)
        if registrar is None:
            return None
        contact = next((row for row in entry.sip_contacts.contacts() if str(row.uri) == str(uri)), None)
        if contact is None or contact.transport not in {"udp", "tcp"}:
            return None
        binding = next((row for row in registrar.registered_contacts(entry.sip_contacts.account_username)
                        if row.contact_uri == str(uri) and row.transport.lower() == contact.transport
                        and (contact.lease is None or row.capability_generation == contact.lease.generation)), None)
        if binding is None:
            return None
        address = self.advertised_ip(self.local_ip, binding.source_host)
        if not address:
            raise PlanAdmissionError(TerminalReason.UNAVAILABLE, "Public SIP address unavailable")
        return address

    def sip_uri_for_member(
        self,
        member: str,
        peers: list[Peer],
        entries: list[RosterEntry],
    ):
        """Resolve one member to a remote SIP URI and its source record."""

        peer = peer_for_target(member, peers)
        entry = roster_entry_for_target(member, entries)
        if peer is not None and peer.host and (entry is None or entry.sip_contacts.declared is None):
            return (
                sip_uri_for_peer(peer, default_port=int(self.config["sip_port"]), fallback_user=member),
                peer,
                entry,
            )
        if entry is None:
            from ....pbx.plan.routing import RouteAction

            decision = self.route_resolver.route(member, entries)
            if decision.action in {RouteAction.DIRECT, RouteAction.BRIDGE, RouteAction.FORWARD} and decision.sip_uri:
                return parse_sip_uri(decision.sip_uri), None, None
            return None, None, None
        uri = entry.sip_address.member_uri(
            entry.id, default_port=int(self.config["sip_port"]), local_delivery=entry.addressing.local_delivery,
        )
        return uri, peer, entry

    def browser_legs_for_member(self, member, peers, entries) -> tuple[BrowserLeg, ...]:
        """Expand an account into its currently connected document offers."""

        endpoint = logical_endpoint_for_member(self.route_resolver.hass, member, peers, entries)
        if endpoint is None and is_ha_target(self.route_resolver.hass, member):
            endpoint = preferred_browser_phone(self.hass)
        return self.browser_legs_for_endpoint(endpoint, member)

    def browser_legs_for_endpoint(self, endpoint, member: str, *, include_popup_wakeup=True) -> tuple[BrowserLeg, ...]:
        """Offer live documents, the configured popup and any opted-in native receivers."""
        from ...runtime.entry import require_runtime_data

        if endpoint is None or not (endpoint.kind.is_legacy_browser or endpoint.supports_ha_client):
            return ()
        runtime = require_runtime_data(self.hass)
        documents = runtime.browser_documents
        legs = tuple(BrowserLeg(member, endpoint.endpoint_id, endpoint.name, endpoint.device_id,
            media_client_id=document.document_id, presence_token=document.token,
            presence_record=document)
            for document in documents.documents_for(endpoint.endpoint_id)) if documents is not None else ()
        if (include_popup_wakeup and runtime.ha_bindings is not None
                and runtime.ha_bindings.has_popup_binding(endpoint.endpoint_id)):
            # Keep the offer while the app starts, including if its old page
            # disconnects during ringing. No document, media or grant is invented.
            legs += (BrowserLeg(member, endpoint.endpoint_id, endpoint.name, endpoint.device_id,
                                popup_pending=True),)
        companion = getattr(runtime.ha_bindings, "companion", None)
        if include_popup_wakeup and companion is not None:
            legs += tuple(companion.offers(endpoint, member))
        return legs

    def prepare_outbound_leg(
        self,
        *,
        member: str,
        peers: list[Peer],
        roster_entries: list[RosterEntry],
        local_name: str,
        local_rtp_port_index: int | None = None,
        uri_override: str = "",
        endpoint_id_override: str = "",
        peer_user_agent_override: str = "",
        candidate_id: str = "",
        tier: int = 0,
        order: int = 0,
        invite: SipInvite | None = None,
        source_call_id: str = "",
        source_driver: LegDriver | None = None,
        incoming_presentation: IncomingPresentation | None = None,
        source_capabilities=None,
        port_reservation: RtpPortReservation | None = None,
        roster_entry_override: RosterEntry | None = None,
        policy: OutboundLegPolicy | None = None,
    ) -> OutboundLeg | None:
        """Build one outbound SIP leg without starting its transaction."""

        policy = policy or OutboundLegPolicy()
        resolved_uri, peer_target, member_entry = self.sip_uri_for_member(
            member,
            peers,
            roster_entries,
        )
        member_entry = roster_entry_override or member_entry
        uri = parse_sip_uri(uri_override) if uri_override else resolved_uri
        # Admission can suspend while an already pending OPTIONS completes.
        # Keep the selected route and Contact lease; refresh only its cold media.
        if (roster_entry_override is not None and uri is not None and not policy.use_trunk_flow
                and roster_entry_override.sip_contacts.registered):
            selected = next((contact for contact in roster_entry_override.sip_contacts.contacts()
                if str(contact.uri) == str(uri) and contact.lease is not None and not contact.media.known), None)
            if selected is not None and selected.lease is not None:
                from ...runtime.entry import sip_registrar

                registrar = sip_registrar(self.hass)
                lease = selected.lease
                binding = next((binding for binding in registrar.registered_contacts(lease.account_username)
                    if binding.contact_uri == lease.uri and binding.capability_generation == lease.generation
                    and binding.user_agent == selected.media.user_agent
                    and binding.transport.lower() == selected.transport
                    and binding.capabilities_fresh), None) if registrar is not None else None
                if binding is not None:
                    fields = binding.capability_fields()
                    metadata = {**roster_entry_override.metadata, **fields}
                    if roster_entry_override.sip_contacts.declared is not None:
                        metadata["sip_contacts"] = [
                            {**contact.roster_fields(), **fields} if contact.lease == lease
                            and str(contact.uri) == str(uri) else contact.roster_fields()
                            for contact in roster_entry_override.sip_contacts.declared]
                    member_entry = replace(roster_entry_override, metadata=metadata)
        if uri is None:
            from ....pbx.plan.routing import RouteAction
            from ...sip.trunk_selection import select_call_trunk

            dial_target = str(getattr(member_entry, "number", "") or member)
            decision = self.route_resolver.route(dial_target, roster_entries)
            if decision.action is RouteAction.TRUNK:
                inherited = policy.trunk_id or (invite.outbound_trunk_id if invite is not None else "") or decision.trunk_id
                selected = select_call_trunk(self.hass, inherited=inherited)
                if selected.available:
                    cfg = selected.config
                    uri = trunk_destination_uri(cfg, decision.target)
                    policy = replace(policy, use_trunk_flow=True, trunk_id=selected.identity,
                        username=str(cfg.get("trunk_username") or ""),
                        auth_username=str(cfg.get("trunk_auth_username") or ""),
                        password=str(cfg.get("trunk_password") or ""),
                        outbound_proxy=str(cfg.get("trunk_outbound_proxy") or ""))
        local_ipv6 = self.config.get("sip_ipv6_address") or ""
        if uri is None or sip_uri_targets_listener(uri,
                listener_hosts=(self.route_resolver.local_ip, local_ipv6),
                listener_port=self.route_resolver.sip_port, default_port=self.route_resolver.sip_port):
            return None
        if (invite is not None and peer_target is not None and sip_endpoints_equal(
                uri.host, uri.port, invite.source_host, invite.source_port,
                default_port=int(self.config["sip_port"]))):
            raise PlanAdmissionError(TerminalReason.BUSY,
                "A discovered peer cannot be called back on its incoming signaling socket")
        target_endpoint = logical_endpoint_for_member(self.route_resolver.hass, member, peers, roster_entries)
        codec_policy = (trunk_codec_policy(self.hass, trunk_id=policy.trunk_id or "")
                        if policy.use_trunk_flow else CodecPolicy())
        registration_only = (getattr(invite, "authenticated_username", "")
                             and not getattr(invite, "received_via_trunk", False)
                             and not getattr(invite, "identified_source_endpoint_id", ""))
        local_offer = incoming_presentation if target_endpoint is not None else None
        if self.config.get(EXTERNAL_CALL_BLOCKED_ENDPOINTS) or registration_only or source_call_id or local_offer:
            from ...runtime.entry import require_runtime_data

            access_runtime = require_runtime_data(self.hass)
            external = policy.use_trunk_flow or is_any_trunk_uri(access_runtime, str(uri))
            if external:
                local_offer = None
            if external and (registration_only or call_external_call_denied(
                access_runtime, invite.call_id if invite is not None else source_call_id, number=uri.user
            )):
                _LOGGER.info("External call denied for group or forward member=%s", member)
                return None
        owns_ports = port_reservation is None
        ports = port_reservation or reserve_rtp_ports(
            self.hass, count=1 if source_capabilities is not None else 2
        )
        video_relay = None
        native_video_stream = None
        try:
            local_audio_port = ports.ports[
                (1 if invite is not None and source_capabilities is None else 0)
                if local_rtp_port_index is None else local_rtp_port_index]
            ports.bind_audio_sockets(ports=(local_audio_port,))
            from ....core.media.offers import AudioOfferRefusal

            try:
                rtp_audio_profile = sip_target_rtp_audio_profile(
                    member_entry,
                    codec_policy=codec_policy,
                    peer_user_agent=peer_user_agent_override or None,
                    trunk=policy.use_trunk_flow,
                )
            except AudioOfferRefusal as error:
                raise PlanAdmissionError(TerminalReason.MEDIA_INCOMPATIBLE, str(error)) from error
            bridge_to_softphone = bool(
                member_entry is not None
                and member_entry.sip_uri
                and member_entry.sip_contacts.registered
            )
            if invite is not None and source_capabilities is None:
                rtp_audio_profile = bridge_audio_profile(invite, rtp_audio_profile)
            sip_send_formats = list(rtp_audio_profile.send_formats)
            sip_recv_formats = list(rtp_audio_profile.recv_formats)
            target_video_codec = peer_video_codec(peer_target, member_entry)
            target_kind = (
                getattr(target_endpoint, "kind", None)
                or getattr(peer_target, "endpoint_kind", None)
                or getattr(getattr(member_entry, "reference", None), "endpoint_kind", None)
            )
            prefer_constrained_baseline = None
            if not policy.use_trunk_flow and target_kind == EndpointKind.SIP_ACCOUNT:
                profiles = member_entry.sip_contacts.media.h264_receive_profiles if member_entry else ()
                prefer_constrained_baseline = "baseline" not in profiles
            video_failure_reason = ""
            trunk = (
                sip_trunk(self.hass, policy.trunk_id) if policy.trunk_id else sip_trunk(self.hass)
            ) if policy.use_trunk_flow else None
            trunk_allows_video = codec_policy.video != () and (trunk is None or trunk.config.video_codecs != ())
            outgoing_call_id = policy.call_id or make_call_id("ha")
            video_offer_direction = "inactive"
            video_offer_formats = ()
            admitted_video_formats = ()
            if (policy.allow_video and trunk_allows_video
                    and bool(self.config.get(CONF_SIP_VIDEO, False)) and target_video_codec != ""):
                from ....core.sdp import video_offer_formats_for_target_codec
                admitted_video_formats = codec_policy.video_formats(
                    video_offer_formats_for_target_codec(target_video_codec))
            if (source_capabilities is not None and policy.allow_video
                    and source_capabilities.video_direction != "inactive"
                    and trunk_allows_video and bool(self.config.get(CONF_SIP_VIDEO, False))
                    and target_video_codec != ""):
                from ...media.sip_bridge import acquire_leg_video

                video_offer_direction = source_capabilities.video_direction
                if source_capabilities.video_offer is not None:
                    video_offer_formats = codec_policy.video_formats(
                        source_capabilities.video_offer.formats(
                            target_codec=target_video_codec,
                            prefer_constrained_baseline=prefer_constrained_baseline,
                            enable_transcoding=bool(
                                self.config.get(CONF_VIDEO_TRANSCODING, False)
                            ),
                        )
                    )
                else:
                    from ....core.sdp import plan_browser_video_offer
                    from ....pbx.plan.peer_media_profile import resolve_peer_media_profile

                    send = {fmt.encoding for fmt in source_capabilities.video_send}
                    receive = {fmt.encoding for fmt in source_capabilities.video_receive}
                    available = send & receive if send and receive else send or receive
                    profile = resolve_peer_media_profile(
                        member_entry.sip_contacts.media if member_entry is not None else None,
                        user_agent_override=peer_user_agent_override or None,
                    )
                    video_offer_formats = tuple(
                        replace(fmt, direction=video_offer_direction)
                        for fmt in plan_browser_video_offer(
                            target_video_codec,
                            camera_send=bool(send),
                            receive=bool(receive),
                            peer_profile=profile,
                            trunk=policy.use_trunk_flow,
                            codec_policy=codec_policy,
                        )
                        if fmt.encoding in available
                    )
                if video_offer_formats:
                    try:
                        # This candidate owns only its destination allocation;
                        # the retained source's permanent ports stay untouched.
                        native_video_stream = acquire_leg_video(self.hass,
                            source_call_id or invite.call_id, outgoing_call_id)
                    except (OSError, RuntimeError) as err:
                        video_offer_formats = ()
                        video_failure_reason = "local_video_resources_unavailable"
                        _LOGGER.warning("Native-to-SIP video allocation unavailable member=%s: %s", member, err)
            elif (
                invite is not None
                and invite.video_format is not None
                and policy.allow_video
                and trunk_allows_video
                and bool(self.config.get(CONF_SIP_VIDEO, False))
                and target_video_codec != ""
            ):
                from ...media.connection_negotiation import source_video_offer_direction

                video_offer_direction = source_video_offer_direction(
                    self.hass, invite, call_id=source_call_id or invite.call_id)
                try:
                    video_relay = prepare_pending_video_connection(
                        self.hass,
                        invite,
                        remote_host=str(uri.host),
                        destination_leg_id=outgoing_call_id,
                        call_id=source_call_id or invite.call_id,
                    )
                except (OSError, RuntimeError) as err:
                    video_relay = None
                    video_failure_reason = "local_video_resources_unavailable"
                    _LOGGER.warning(
                        "SIP fork video reservation unavailable member=%s; "
                        "continuing audio-only: %s",
                        member,
                        err,
                    )
                if video_relay is not None:
                    video_offer_formats = video_bridge_offer_formats(
                        replace(invite.send_video_format, direction=video_offer_direction),
                        source_receive=replace(invite.recv_video_format, direction=video_offer_direction),
                        alternatives=getattr(invite, "video_offer_alternatives", ()),
                        enable_transcoding=bool(self.config.get(CONF_VIDEO_TRANSCODING, False)),
                        target_codec=target_video_codec,
                        prefer_constrained_baseline=prefer_constrained_baseline,
                    )
            # These RTP rows are the complete engine plan; the SIP writer
            # numbers them without expanding a second capability catalog.
            caller_user = policy.local_uri_user or (invite.routing_caller if invite is not None else local_name)
            identity = None
            identity_config = {}
            if policy.use_trunk_flow:
                from ...configuration.config import trunk_config

                identity_config = trunk_config(self.hass, policy.trunk_id or None)
                identity = outbound_identity(
                    self.hass, identity_config, invite=invite, caller_user=caller_user,
                    caller_name=local_name, source_call_id=source_call_id,
                )
            icon, image_header = ("", False) if policy.use_trunk_flow else _incoming_icon(
                self.hass, member_entry, uri, invite, source_call_id, source_driver, local_offer)
            advertised = None if policy.use_trunk_flow else self._advertised_ip(member_entry, uri)
            client = SipCallClient(
                incoming_display_name=local_offer.display_name if local_offer else "",
                alert_info=local_offer.alert_info if local_offer else "",
                caller_icon=icon, caller_image_header=image_header,
                audio_profile=rtp_audio_profile,
                compact_direct_udp_invite=explicit_udp_address_book_route(member_entry, uri, trunk=policy.use_trunk_flow),
                audio_rtcp_min_interval=float(self.config["audio_rtcp_min_interval"]),
                max_forwards=max(0, invite.max_forwards - 1) if invite is not None and invite.max_forwards is not None else 70,
                call_id=outgoing_call_id,
                codec_policy=codec_policy,
                local_ip=self.local_ip,
                advertised_ip=advertised,
                local_ipv6=local_ipv6 if advertised is None else None,
                local_name=identity.name if identity is not None else local_name,
                local_uri_user=str(identity_config.get("trunk_username") or caller_user),
                local_identity_uri=(identity.uri if identity is not None
                                    else policy.local_identity_uri or inbound_from_uri(invite)),
                fixed_local_identity=identity.fixed if identity is not None else False,
                local_sip_port=int(self.config["sip_port"]),
                local_rtp_port=local_audio_port,
                media_reservation=ports,
                supported_send_formats=sip_send_formats,
                supported_recv_formats=sip_recv_formats,
                supported_send_rtp_formats=rtp_audio_profile.send_rtp_formats,
                supported_recv_rtp_formats=rtp_audio_profile.recv_rtp_formats,
                signaling_transport=self.sip_uri_transport(uri),
                auth_username=policy.auth_username,
                username=policy.username,
                password=policy.password,
                outbound_proxy=policy.outbound_proxy,
                include_common_codecs=False,
                peer_user_agent=(
                    str(peer_user_agent_override or "").strip()
                    or str(
                        (
                            member_entry.sip_contacts.media.user_agent
                            if member_entry is not None
                            else ""
                        )
                        or ""
                    ).strip()
                ),
                include_dahua_pcm=rtp_audio_profile.include_dahua_pcm,
                match_received_codec=rtp_audio_profile.match_received_codec,
                local_video_rtp_port=(
                    native_video_stream.local_port if native_video_stream is not None
                    else video_relay.right_port if video_relay is not None else 0
                ),
                video_formats=video_offer_formats,
                admitted_video_formats=tuple(dict.fromkeys(
                    (*admitted_video_formats, *video_offer_formats))),
                video_direction=video_offer_direction if video_offer_formats else "inactive",
                generic_video_relay=bool(video_relay is not None or native_video_stream is not None),
                allow_video_transcoding=bool(
                    self.config.get(CONF_VIDEO_TRANSCODING, False)
                ),
            )
            from ...sip.signaling import configure_local_contact
            configure_local_contact(self.hass, client)
            if native_video_stream is not None:
                client.video_stream = native_video_stream
            if rtp_audio_profile.options is not None:
                from ...runtime.entry import sip_registrar

                registrar = sip_registrar(self.hass)
                proof = rtp_audio_profile.options
                if registrar is not None:
                    client.options_source_current = lambda: (
                        sip_registrar(self.hass) is registrar and registrar.options_source_current(proof))
                    client.options_binding_current = lambda: (
                        sip_registrar(self.hass) is registrar and registrar.options_binding_current(proof))

                    def invalidate_options():
                        from ...sip.capabilities import schedule_capability_probe

                        if sip_registrar(self.hass) is registrar and registrar.discard_options(proof):
                            schedule_capability_probe(self.hass, proof.username, generation=proof.generation)

                    client.invalidate_contact_options = invalidate_options
            if policy.use_trunk_flow:
                from ....drivers.sip.trunk_media import borrow_pending_media
                borrow_pending_media(client, ports, video_relay, video_stream=native_video_stream)
                reuse_registered_trunk_flow(sip_trunk(self.hass, policy.trunk_id) if policy.trunk_id else sip_trunk(self.hass), client)
            elif policy.reuse_registered_flow:
                from ...sip.signaling import select_registered_outbound_flow
                self.enable_reused_tcp_connection(
                    self.hass,
                    client,
                    uri,
                    target=member,
                    default_sip_port=int(self.config["sip_port"]),
                    selected_flow=select_registered_outbound_flow(self.hass, uri,
                        entry=member_entry, peer=peer_target),
                )
            return OutboundLeg(
                member=member,
                uri=uri,
                client=client,
                ports=ports,
                bridge_to_softphone=bridge_to_softphone,
                endpoint_id=str(
                    endpoint_id_override
                    or getattr(target_endpoint, "endpoint_id", "")
                    or ""
                ),
                candidate_id=candidate_id,
                tier=int(tier),
                order=int(order),
                video_relay=video_relay,
                video_failure_reason=video_failure_reason,
                trunk_id=policy.trunk_id if policy.use_trunk_flow else "",
            )
        except Exception:  # noqa: BLE001
            if video_relay is not None:
                create_runtime_task(self.hass, video_relay.stop())
            if native_video_stream is not None:
                create_runtime_task(self.hass, native_video_stream.close())
            if owns_ports:
                ports.release()
            raise
