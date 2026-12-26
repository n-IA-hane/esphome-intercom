# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Construct the SIP client from the same HA settings for validation and startup."""

from homeassistant.core import HomeAssistant

from .config import transport_config
from .const import (
    CONF_TRUNK_REGISTER,
    CONF_TRUNK_ALLOWED_IPS,
    CONF_TRUNK_AUTH_USERNAME,
    CONF_TRUNK_DOMAIN,
    CONF_TRUNK_EXPIRES,
    CONF_TRUNK_LOCAL_PORT,
    CONF_TRUNK_OUTBOUND_PROXY,
    CONF_TRUNK_PASSWORD,
    CONF_TRUNK_PORT,
    CONF_TRUNK_SERVER,
    CONF_TRUNK_TRANSPORT,
    CONF_TRUNK_USERNAME,
)


def trunk_client_config(cfg: dict):
    """Normalize the signaling settings which require a new client."""
    from ...drivers.sip.sip_trunk import SipTrunkConfig
    from ...core.codec_policy import CodecPolicy

    codecs = CodecPolicy.from_config(cfg)

    return SipTrunkConfig(
        enabled=True,
        register=bool(cfg[CONF_TRUNK_REGISTER]),
        allowed_ips=tuple(cfg[CONF_TRUNK_ALLOWED_IPS]),
        inbound_account=str(cfg.get("trunk_inbound_account") or "").strip(),
        transport=str(cfg[CONF_TRUNK_TRANSPORT]),
        server=str(cfg[CONF_TRUNK_SERVER]),
        port=int(cfg[CONF_TRUNK_PORT]),
        fixed_sip_port=cfg.get(CONF_TRUNK_LOCAL_PORT, 0),
        domain=str(cfg[CONF_TRUNK_DOMAIN]),
        username=str(cfg[CONF_TRUNK_USERNAME]),
        auth_username=str(cfg[CONF_TRUNK_AUTH_USERNAME]),
        password=str(cfg[CONF_TRUNK_PASSWORD]),
        expires=int(cfg[CONF_TRUNK_EXPIRES]),
        options_interval=int(cfg["trunk_options_interval"]),
        outbound_proxy=str(cfg[CONF_TRUNK_OUTBOUND_PROXY]),
        registration_id=int(cfg.get("trunk_registration_id", 1)),
        outbound_media_address=str(cfg.get("trunk_outbound_media_address") or ""),
        media_nat_mode=str(cfg.get("trunk_media_nat") or ""),
        audio_codecs=codecs.audio,
        video_codecs=codecs.video,
        allow_large_invite_tcp=cfg.get("trunk_allow_large_invite_tcp", False),
        path_mtu=cfg.get("trunk_path_mtu", 0),
    )


def create_trunk_client(hass: HomeAssistant, cfg: dict, *, local_ip: str, trunk_id: str = ""):
    """Construct one client for startup or validation; the caller owns adoption."""
    from ...drivers.sip.sip_trunk import SipTrunkClient

    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from ..runtime.entry import sip_trunk
    from .trunk_config import TRUNK_UPDATE_SIGNAL
    from .trunk_names import trunk_display_name

    transport = transport_config(hass)
    client = SipTrunkClient(
        config=trunk_client_config(cfg), local_ip=local_ip,
        local_sip_port=int(transport["sip_port"]), trunk_id=trunk_id,
        local_ipv6=transport.get("sip_ipv6_address") or "",
    )
    if client.config.fixed_sip_port and trunk_id:
        current = sip_trunk(hass, trunk_id)
        if isinstance(current, SipTrunkClient):
            client.stage_registration_socket(current)

    registered = False

    def changed():
        nonlocal registered
        if sip_trunk(hass, trunk_id or None) is client:
            if client.config.register and client.registered != registered:
                import logging
                from ...core.trace import call_progress

                registered = client.registered
                call_progress(logging.getLogger(__name__), 0, 'Trunk %s: "%s"',
                              "registered" if registered else "disconnected",
                              trunk_display_name(hass, trunk_id) or cfg.get("name") or "Default")
            async_dispatcher_send(hass, TRUNK_UPDATE_SIGNAL, trunk_id)

    client.on_state_change = changed
    def media_stun_urls():
        from homeassistant.components.web_rtc import async_get_ice_servers
        urls = []
        for server in async_get_ice_servers(hass):
            values = server.urls
            urls.extend([values] if isinstance(values, str) else values)
        return tuple(url for url in urls if url.startswith("stun:"))

    client.media_stun_urls = media_stun_urls
    return client
