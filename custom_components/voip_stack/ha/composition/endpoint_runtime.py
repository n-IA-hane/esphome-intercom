# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Construct, bind and publish the Home Assistant SIP endpoint."""

from __future__ import annotations

import logging
import time
import uuid

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from ..runtime.phonebook import async_refresh_directory as _refresh_directory
from ...core.codec_policy import CodecPolicy
from ..configuration.const import CONF_REGISTRAR_ENABLED, CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, CONF_VIDEO_TRANSCODING
from ...core.audio_format import HA_SIP_PCM_FORMATS, HA_SIP_PCM_RX_FORMATS, HA_SIP_PCM_TX_FORMATS
from ..sip.in_dialog import call_digits
from .routing.endpoint_dialing import EndpointDialer
from .endpoint_lifecycle import async_stop_sip_endpoint
from ..runtime.tasks import create_runtime_task
from .runtime_composition import compose_call_runtime
from .routing.endpoint_routing import EndpointRouteResolver
from ..sip.endpoint_termination import EndpointTerminationHandler
from ..runtime.entry import require_runtime_data, runtime_data, sip_endpoint_manager
from ..sip.ingress import SipIngressPolicy
from ..configuration.store import sip_accounts as _sip_accounts

_LOGGER = logging.getLogger(__name__)


class _RegistrarExpiryScheduler:
    """Own the single timer for the nearest SIP Contact expiry."""

    def __init__(self, hass: HomeAssistant, registrar) -> None:
        self._hass = hass
        self._registrar = registrar
        self._cancel = None

    def reschedule(self) -> None:
        self.close()
        expires_at = self._registrar.next_expiration_at()
        if expires_at is None:
            return
        self._cancel = async_call_later(
            self._hass,
            max(0.0, expires_at - time.time()),
            self._expire,
        )

    @callback
    def _expire(self, _now) -> None:
        self._cancel = None
        self._registrar.expire()
        from ..sip.capabilities import schedule_capability_probe

        for username in {binding.username for binding in self._registrar.registrations.values()
                         if binding.capability_probe_due}:
            schedule_capability_probe(self._hass, username)
        self.reschedule()

    def close(self) -> None:
        cancel = self._cancel
        self._cancel = None
        if cancel is not None:
            cancel()


async def async_start_sip_endpoint(hass: HomeAssistant) -> bool:
    """Bind the enabled SIP signaling listeners for Browser phone and bridge calls."""
    from ..configuration.config import transport_config
    from ...core.sip import parse_sip_uri
    from .endpoint_call_routing import compose_call_routing
    from ..configuration.config import async_advertise_host
    from .sip_events import compose_sip_application
    from ...drivers.sip.sip_endpoint import SipEndpointManager
    from ...drivers.sip.sip_registrar import SipRegistrar, SipRegisterResult
    from ..sip.signaling import enable_reused_tcp_connection, uri_transport
    from ..configuration.entry import config_entry

    runtime = require_runtime_data(hass)

    def require_current():
        if runtime_data(hass) is not runtime:
            raise RuntimeError("The endpoint startup owner was replaced")

    if sip_endpoint_manager(hass) is not None:
        _LOGGER.debug("Stopping existing SIP endpoint before rebinding listeners")
        await async_stop_sip_endpoint(hass)
        require_current()

    cfg = transport_config(hass)
    local_ip = await async_advertise_host(hass)
    require_current()
    if not local_ip:
        _LOGGER.error("Cannot start SIP endpoint: HA announce IP is unknown")
        return False

    def _on_registration_change(username: str, registered: bool) -> None:
        from ..directory.account_runtime import recompute_account_availability

        if runtime_data(hass) is not runtime:
            return
        endpoint_registry = runtime.endpoints
        endpoint = endpoint_registry.by_username(username)
        from ...core.trace import call_progress
        call_progress(_LOGGER, 0, "%s: %s", "Registered" if registered else "Unregistered",
                      endpoint.name if endpoint is not None else username)
        if endpoint is not None:
            recompute_account_availability(hass, endpoint.endpoint_id)
        create_runtime_task(hass, _refresh_directory(hass))

    from ...drivers.sip.sip_registration_policy import RegistrarPolicy
    from homeassistant.components import persistent_notification

    def _on_source_block(address: str, duration: int) -> None:
        # Only a new block produces an alert. Restoring its deadline is silent.
        if runtime_data(hass) is not runtime:
            return
        persistent_notification.async_create(hass,
            f"SIP authentication from {address} is temporarily blocked for {duration} seconds "
            "after repeated incorrect credentials. Check the device credentials and source address.",
            title="VoIP Stack: SIP authentication source blocked",
            notification_id="voip_stack_sip_authentication_block")

    def _on_media_rejected(source: str, reason: str) -> None:
        """Keep a single repair for the most recent rejected phone or trunk."""
        from homeassistant.helpers import issue_registry as ir
        from ..configuration.const import DOMAIN

        if runtime_data(hass) is not runtime:
            return
        issue_id = "sip_media_rejected"
        key = f"sip_{reason}"
        values = {"source": source}
        issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        if issue and issue.translation_key == key and issue.translation_placeholders == values:
            return
        ir.async_create_issue(hass, DOMAIN, issue_id, is_fixable=False, is_persistent=False,
            severity=ir.IssueSeverity.WARNING, translation_key=key, translation_placeholders=values)

    accounts = _sip_accounts(hass)
    entry = config_entry(hass)
    remote_address = None
    registrar = SipRegistrar(
        enabled=bool(cfg.get(CONF_REGISTRAR_ENABLED, False)),
        accounts=accounts,
        local_ip=local_ip,
        local_sip_port=int(cfg["sip_port"]),
        on_registration_change=_on_registration_change,
        policy=RegistrarPolicy.from_mapping(cfg),
        on_source_block=_on_source_block,
        is_remote=lambda host: (bool(cfg.get("sip_remote_phones")) and remote_address is not None
                                and remote_address.is_remote(host)),
    )
    # Call control and its HA projection share one runtime owner.  It remains
    # dark until every listener component has transferred into it.
    pbx_runtime = compose_call_runtime(hass, runtime)
    services = runtime.services
    try:
        services.attach("registrar", registrar)
        if entry is not None:
            from ..sip.registrar_storage import RegistrarLeaseStore

            leases = RegistrarLeaseStore(hass, registrar, entry.entry_id)
            services.attach("registrar_leases", leases, closer=leases.async_close)
            await leases.async_restore()
            require_current()
        registrar_expiry = _RegistrarExpiryScheduler(hass, registrar)
        registrar_expiry.reschedule()
        services.attach(
            "registrar_expiry",
            registrar_expiry,
            closer=registrar_expiry.close,
        )
        route_resolver = EndpointRouteResolver(
            hass=hass,
            local_ip=local_ip,
            sip_port=int(cfg["sip_port"]),
        )

        async def _on_register(request, addr, transport):
            if application_methods.stopping:
                return SipRegisterResult(503, "Service Unavailable")
            result = await registrar.handle_register(request, addr, transport, remote=registrar.is_remote(addr[0]),
                connected=transport == "TCP" and endpoint.owns_tcp_flow(addr))
            if runtime_data(hass) is not runtime or runtime.sip is not pbx_runtime:
                return result
            if 200 <= int(result.status) < 300:
                registrar_expiry.reschedule()
                # Admit the SIP transaction independently of directory and device I/O.
                coordinator = runtime.phonebook
                if coordinator is not None and result.directory_changed:
                    coordinator.request_refresh()
                from ..sip.capabilities import schedule_capability_probe

                try:
                    username = parse_sip_uri(request.header("To")).user
                except ValueError:
                    username = ""
                if username:
                    schedule_capability_probe(hass, username)
                    if result.directory_changed:
                        application_methods.registration_changed(username)
            return result

        def _on_flow_closed(host: str, port: int, transport: str) -> None:
            if runtime_data(hass) is not runtime:
                return
            if not registrar.remove_flow(host, port, transport):
                return
            registrar_expiry.reschedule()
            create_runtime_task(hass, _refresh_directory(hass))

        _on_info = call_digits(hass).handle_sip_info

        application_methods = compose_sip_application(hass, registrar)
        if entry is not None:
            application_methods.gruu_id = uuid.uuid5(uuid.NAMESPACE_URL, f"voip-stack:{entry.entry_id}").hex
        services.attach(
            "sip_application",
            application_methods,
            closer=application_methods.stop,
        )

        if cfg.get("sip_remote_phones") or cfg.get("sip_ipv6_address"):
            from ..sip.remote_address import RemoteAddress

            remote_address = RemoteAddress(hass, cfg)
            services.attach("sip_remote_address", remote_address, closer=remote_address.async_close)
            if cfg.get("sip_remote_phones"):
                remote_address.start()

        endpoint_dialer = EndpointDialer(
            advertised_ip=remote_address,
            hass=hass,
            local_ip=local_ip,
            config=cfg,
            route_resolver=route_resolver,
            sip_uri_transport=uri_transport,
            enable_reused_tcp_connection=enable_reused_tcp_connection,
        )
        services.adopt("endpoint_dialer", endpoint_dialer)

        ingress = SipIngressPolicy(hass, cfg, local_ip, registrar)
        routing = compose_call_routing(
            dialer=endpoint_dialer, ingress=ingress, calls=pbx_runtime, integration=runtime,
        )

        endpoint_termination = EndpointTerminationHandler(hass)
        supported_formats = list(HA_SIP_PCM_FORMATS)
        endpoint = SipEndpointManager(
            ipv6_host=cfg.get("sip_ipv6_address", ""),
            advertised_ip=remote_address,
            host="0.0.0.0",
            port=int(cfg["sip_port"]),
            local_ip=local_ip,
            local_rtp_port=int(cfg["rtp_port"]),
            supported_formats=supported_formats,
            supported_send_formats=list(HA_SIP_PCM_TX_FORMATS),
            supported_recv_formats=list(HA_SIP_PCM_RX_FORMATS),
            on_invite=routing.on_invite,
            on_offerless_invite=routing.on_offerless_invite,
            on_media_rejected=_on_media_rejected,
            codec_policy_resolver=ingress.codec_policy_for_invite,
            codec_policy=CodecPolicy(),
            invite_identity_resolver=ingress.identity_for_invite,
            invite_authorizer=ingress.authorize_initial_invite,
            on_terminated=endpoint_termination.handle,
            on_register=_on_register,
            on_info=_on_info,
            on_media_update=routing.on_media_update,
            on_refer=routing.on_refer,
            on_request=application_methods.handle,
            request_router=application_methods,
            on_flow_closed=_on_flow_closed,
            udp_enabled=True,
            tcp_enabled=True,
            enable_video=bool(cfg.get(CONF_SIP_VIDEO, False)),
            enable_video_transcoding=bool(cfg.get(CONF_VIDEO_TRANSCODING, False)),
            prefer_browser_video_send=bool(cfg.get(CONF_VIDEO_CAMERA_SEND, False)),
        )
        # Atomic ownership cutover: the runtime and registry are authoritative
        # before either listener can dispatch its first INVITE.  The two component
        # names expose both transports while only one closer stops their shared
        # SipEndpointManager instance.
        services.attach("tcp_listener", endpoint)
        services.attach("udp_listener", endpoint, closer=endpoint.stop)
        pbx_runtime.refer_call = routing.on_refer
        pbx_runtime.activate()
        services.activate()
        runtime.sip = pbx_runtime
        started = await endpoint.start()
        require_current()
        if not started:
            await services.shutdown(pbx_runtime)
            if runtime.sip is pbx_runtime:
                runtime.sip = None
            return False
        if entry is not None and (saved := leases.take_dialogs()):
            await endpoint.restore_dialogs(saved)
            require_current()
        runtime.forwarding = routing.forwarding
        # Restored UDP contacts can be dialled before the next REGISTER.
        # Probe only after both the listener and registrar have live owners.
        if registrar.registrations:
            from ..sip.capabilities import schedule_capability_probe
            for username in {binding.username for binding in registrar.registrations.values()
                             if binding.capability_probe_due}:
                schedule_capability_probe(hass, username)
        _LOGGER.info(
            "SIP endpoint enabled on UDP+TCP/%s (RTP base %s)",
            cfg["sip_port"],
            cfg["rtp_port"],
        )
        return True
    except BaseException:
        await services.shutdown(pbx_runtime)
        if runtime.sip is pbx_runtime:
            runtime.sip = None
        raise
