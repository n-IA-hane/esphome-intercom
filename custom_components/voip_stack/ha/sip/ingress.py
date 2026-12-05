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
        if admitted.received_via_trunk:
            from ..configuration.config import trunk_config

            identity = admitted.trunk_id
            selected = sip_trunks(self.hass).get(identity) if identity else None
            cfg = configs.get(identity) if identity else None
            if cfg is None:
                cfg = trunk_config(self.hass, trunk_id=identity or None)
            mode = cfg.get("trunk_media_security", "rtp")
            # Only the TLS listener borrowed from this very line can carry its
            # SDES keys. The Via value is not proof of an encrypted transport.
            verified = bool(
                identity and identity in configs and selected is not None
                and invite.received_via_trunk and invite.trunk_id == identity
                and admitted.signaling_transport == transport == "TLS"
                and getattr(selected, "verified_signaling_tls", False)
            )
            if mode != "rtp":
                from ...drivers.sip.sip_listener_request import SipRequestResult
                from ...drivers.sip.srtp_sdp import SdesError
                from ...drivers.sip.trunk_srtp import admit_trunk_srtp

                try:
                    owner = admit_trunk_srtp(
                        mode, signaling_transport=admitted.signaling_transport,
                        tls_verified=verified,
                    )
                except SdesError:
                    return SipRequestResult(488, "Not Acceptable Here")
                admitted = replace(admitted, srtp_owner=owner)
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
        from ..runtime.entry import runtime_data

        try:
            classified = self.classify(initial)
        except ValueError:
            return initial

        def display_name(endpoint_id: str, user: str) -> str:
            runtime = runtime_data(self.hass)
            if runtime is None:
                return ""
            source = runtime.endpoints.get(endpoint_id)
            if source is not None and source.name:
                return source.name
            if runtime.directory is not None and not runtime.directory.closed:
                return runtime.directory.caller_display_name(user)
            return ""

        return ingress.apply_caller_identity(request, classified, display_name=display_name,
            trunk_config=lambda identity: trunk_config(self.hass, trunk_id=identity) if identity else trunk_config(self.hass))

    def codec_policy_for_invite(self, initial: SipInitialInvite) -> CodecPolicy:
        from ..configuration.codec_settings import effective_codec_policy
        from ...core.codec_policy import CodecPolicy
        try:
            classified = self.classify(initial)
        except ValueError:
            return CodecPolicy()  # The routing boundary rejects ambiguous sources.
        if classified.received_via_trunk:
            return effective_codec_policy(self.hass, trunk_id=classified.trunk_id or "")
        endpoint_id = classified.identified_source_endpoint_id
        if not endpoint_id and classified.authenticated_username:
            from ..runtime.entry import endpoint_directory

            endpoint = endpoint_directory(self.hass).by_username(classified.authenticated_username)
            endpoint_id = endpoint.endpoint_id if endpoint is not None else ""
        return effective_codec_policy(self.hass, endpoint_id=endpoint_id)
