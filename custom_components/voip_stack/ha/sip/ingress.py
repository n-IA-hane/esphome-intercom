# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Correlate an internal SIP leg with the call and account that own it."""

from __future__ import annotations

from ...drivers.ws.participants import find_document_participant


from ...drivers.sip import sip_ingress as ingress


from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from ...core.codec_policy import CodecPolicy
    from ...core.sip import SipMessage
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from ...drivers.sip.sip_listener import SipInitialInvite, SipInvite, SipRequestResult
    from ...drivers.sip.sip_registrar import SipRegistrar


@dataclass(frozen=True, slots=True)
class SipIngressPolicy:
    """Use the existing registrar and trunk catalog for listener admission and media policy."""

    hass: HomeAssistant
    config: dict[str, Any]
    local_ip: str
    registrar: SipRegistrar

    def classify(self, invite):
        if "audio_rtcp_min_interval" in self.config:
            invite = replace(invite, audio_rtcp_min_interval=float(self.config["audio_rtcp_min_interval"]))
        from ..configuration.config import trunk_config, trunk_enabled
        from ..runtime.entry import runtime_data, sip_trunk, sip_trunks

        if invite.identified_source_endpoint_id or invite.authenticated_username:
            return invite
        runtime = runtime_data(self.hass)
        if runtime is not None and runtime.trunk_configs:
            return ingress.classify_trunk_invite(invite, enabled=True, trunk=None, trunks=sip_trunks(self.hass))
        trunk_cfg = trunk_config(self.hass)
        trunk = sip_trunk(self.hass)
        return ingress.classify_trunk_invite(
            invite,
            enabled=trunk_enabled(trunk_cfg),
            trunk=trunk,
        )

    def is_trunk(self, invite: SipInvite) -> bool:
        return self.classify(invite).received_via_trunk

    def authorize_initial_invite(
        self, request: SipMessage, invite: SipInitialInvite, addr: tuple[str, int], transport: str,
    ) -> SipInitialInvite | SipRequestResult:
        """Bind admission to a configured trunk, owned local call or Digest account."""
        from ..runtime.entry import call_runtime_artifacts, endpoint_directory, runtime_data, sip_trunks
        from ...core.sip import SipError, name_addr_uri
        from ...drivers.sip.peer_capabilities import contact_audio_facts
        from ...drivers.sip.sip_listener import SipInitialInvite

        if "audio_rtcp_min_interval" in self.config:
            invite = replace(invite, audio_rtcp_min_interval=float(self.config["audio_rtcp_min_interval"]))
        runtime = runtime_data(self.hass)
        configs = runtime.trunk_configs if runtime is not None else {}

        def owned_source(initial: SipInitialInvite) -> PhoneEndpoint | None:
            return ingress.owned_local_call_source(initial, call_runtime_artifacts(self.hass), endpoint_directory(self.hass),
                document_for=find_document_participant, listener_hosts={self.local_ip, "127.0.0.1", "::1"},
                listener_port=int(self.config["sip_port"]))

        admitted = ingress.authorize_initial_invite(request, invite, addr, transport,
            registrar=self.registrar, configs=configs, trunks=sip_trunks(self.hass),
            classify=self.classify, owned_source=owned_source,
            account_endpoint=lambda username: endpoint_directory(self.hass).by_username(username))
        if not isinstance(admitted, SipInitialInvite):
            return admitted
        contact = None
        if admitted.authenticated_username and not admitted.received_via_trunk:
            offered_contact = request.header("Contact")
            try:
                uri = name_addr_uri(offered_contact) if offered_contact else ""
            except SipError:
                uri = None
            if uri is not None:
                contact = self.registrar.incoming_contact(
                    admitted.authenticated_username, addr[0], addr[1], transport, contact_uri=uri
                )
        compatibility, evidence = contact_audio_facts(contact, peer_user_agent=request.header("User-Agent") or None)
        return replace(admitted, offer_contact=contact, audio_compatibility=compatibility, audio_evidence=evidence)

    def identity_for_invite(self, request: SipMessage, initial: SipInitialInvite) -> SipInitialInvite:
        from ..configuration.config import trunk_config
        from ..directory.call_photo import icon_url_allowed
        from ..runtime.entry import runtime_data

        try:
            classified = self.classify(initial)
        except ValueError:
            return initial

        contact = None

        def display_name(endpoint_id: str, user: str) -> str:
            nonlocal contact
            runtime = runtime_data(self.hass)
            if runtime is None:
                return ""
            source = runtime.endpoints.get(endpoint_id)
            if source is not None and source.name:
                return source.name
            if runtime.directory is not None and not runtime.directory.closed:
                name, contact = runtime.directory.identify_caller(user)
                return name
            return ""

        result = ingress.apply_caller_identity(request, classified, display_name=display_name,
            icon_allowed=lambda uri: icon_url_allowed(self.hass, uri),
            trunk_config=lambda identity: trunk_config(self.hass, trunk_id=identity) if identity else trunk_config(self.hass))

        if result.received_via_trunk:
            from ...drivers.sip.trunk_media import InboundTrunkMedia
            from ..runtime.entry import sip_trunk
            result = replace(result, caller_contact=contact)
            trunk = sip_trunk(self.hass, result.trunk_id or None)
            if trunk is not None:
                result = replace(result, inbound_media=InboundTrunkMedia.for_peer(trunk, result.source_host))

        if (result.icon_updates and not result.icon_updates.withheld
                and not result.received_via_trunk and result.offer_contact
                and len(result.offer_contact.contact_leases) == 1):
            from functools import lru_cache, partial
            from ...core.sip import parse_sip_uri
            from ...drivers.sip.caller_icons import icon_identity, picture_header
            from ...drivers.sip.sip_server_state import CalledDisplay
            from ...pbx.plan.router import looks_public_number
            from ..directory.call_photo import connected_phone_name, connected_phone_photo
            lease = result.offer_contact.contact_leases[0]
            runtime = runtime_data(self.hass)
            phones = runtime.physical_phones if runtime else None
            presentation = phones.contact_presentation(lease) if phones else ()
            result.icon_updates.picture_header = picture_header(presentation)
            result.icon_updates.connected = partial(connected_phone_photo, self.hass, lease,
                result.call_id, result.identified_source_endpoint_id, handset=bool(result.icon_updates.picture_header))
            number = result.request_uri.user
            public_number = looks_public_number(number)
            asserted = "connected_pai" in presentation
            if (not result.replaces and (public_number or asserted)
                    and (uri := icon_identity(request, "To")) and parse_sip_uri(uri).user == number):
                args = (result.call_id, result.identified_source_endpoint_id, number)
                if public_number:
                    # The responses and UPDATE share one contact. A new book or
                    # viewer must re-evaluate visibility before showing it again.
                    @lru_cache(maxsize=1)
                    def lookup(book, viewer):
                        return book.listed_number(number, viewer)

                    resolve = partial(self._called_party, *args, lookup)
                else:
                    resolve = partial(connected_phone_name, self.hass, lease, *args)
                result = replace(result, called_display=CalledDisplay(resolve, asserted=asserted))
        return result

    def _called_party(self, call_id: str, endpoint_id: str, number: str, lookup) -> tuple[str, str]:
        """Resolve the visible name and photo together on the original direct trunk route."""
        from ..configuration.destination_visibility import viewer_id
        from ..configuration.entry import config_entry
        from ..runtime.entry import runtime_data

        runtime = runtime_data(self.hass)
        if not runtime or not runtime.sip or not runtime.directory or runtime.directory.closed:
            return "", ""
        session = runtime.sip.get_session(call_id)
        if (not session or not session.live or session.participants.source_endpoint_id != endpoint_id
                or session.routing_origin.ingress != "extension" or not session.outbound_line):
            return "", ""
        dial = session.artifacts.dial_attempt
        plan = dial.routing_request if dial else None
        if not plan or not plan.initial_selection or plan.decision.target != number:
            return "", ""
        viewer = viewer_id(config_entry(self.hass), endpoint_id)
        if not viewer:
            return "", ""
        row = plan.decision.entry
        if row and not row.metadata.get("contact_source"):
            if (not row.enabled or row.number != number or not runtime.directory.listing_current(row)
                    or not (viewer in row.visible_to or not row.visible_to and row.metadata.get("directory_shared", True))):
                return "", ""
            return row.name, ""
        book = runtime.directory.contact_book
        if book and (match := lookup(book, viewer)):
            contact, _ = match
            return contact.display_name(), contact.photo
        return "", ""

    def codec_policy_for_invite(self, initial: SipInitialInvite) -> CodecPolicy:
        from ..configuration.codec_settings import trunk_codec_policy
        from ...core.codec_policy import CodecPolicy
        try:
            classified = self.classify(initial)
        except ValueError:
            return CodecPolicy()  # The routing boundary rejects ambiguous sources.
        if classified.received_via_trunk:
            return trunk_codec_policy(self.hass, trunk_id=classified.trunk_id or "")
        return CodecPolicy()
