# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Configuration normalization for VoIP Stack."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_ASSIST_ADVANCED_CALL_CONTEXT,
    CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES,
    DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES,
    CONF_ASSIST_ENDPOINT_ENABLED,
    CONF_ASSIST_EXTENSION,
    CONF_ASSIST_PIPELINE,
    CONF_AUTOMATION_ROUTING_ENABLED,
    CONF_SIP_VIDEO,
    CONF_VIDEO_CAMERA_SEND,
    CONF_VIDEO_TRANSCODING,
    CONF_REGISTRAR_ENABLED,
    CONF_TRUNK_REGISTER,
    CONF_TRUNK_ALLOWED_IPS,
    CONF_TRUNK_AUTH_USERNAME,
    CONF_TRUNK_DOMAIN,
    CONF_TRUNK_ENABLED,
    CONF_TRUNK_EXPIRES,
    CONF_TRUNK_INBOUND_DEFAULT_TARGET,
    CONF_TRUNK_LOCAL_PORT,
    CONF_TRUNK_OUTBOUND_PROXY,
    CONF_TRUNK_PASSWORD,
    CONF_TRUNK_PORT,
    CONF_TRUNK_SERVER,
    CONF_TRUNK_TRANSPORT,
    CONF_TRUNK_USERNAME,
    VOIP_STACK_RTP_PORT,
    VOIP_STACK_SIP_PORT,
)
from ..runtime.entry import runtime_data
from .remote_phones import remote_phone_config
from ...pbx.plan.trunk_policy import EXTERNAL_CALL_ALLOWED_NUMBERS, EXTERNAL_CALL_BLOCKED_ENDPOINTS, inbound_trunk_destination


def entry_assist_config(entry: ConfigEntry | None = None) -> dict:
    """Return the optional local Assist pipeline endpoint configuration."""
    data = entry.data if entry is not None else {}
    return {
        CONF_ASSIST_ADVANCED_CALL_CONTEXT: bool(
            data.get(CONF_ASSIST_ADVANCED_CALL_CONTEXT, False)
        ),
        CONF_ASSIST_ENDPOINT_ENABLED: bool(
            data.get(CONF_ASSIST_ENDPOINT_ENABLED, False)
        ),
        CONF_ASSIST_EXTENSION: str(data.get(CONF_ASSIST_EXTENSION) or "").strip(),
        CONF_ASSIST_PIPELINE: str(data.get(CONF_ASSIST_PIPELINE) or "").strip(),
    }


def entry_transport_config(entry: ConfigEntry | None = None) -> dict:
    data = entry.data if entry is not None else {}
    from ...drivers.sip.sip_registration_policy import (validate_registrar_policy, AUDIO_RTCP_MIN_INTERVAL, AUDIO_RTCP_INTERVAL_FIELD,
        LOCAL_REDIRECT_MAX_HOPS, LOCAL_REDIRECT_HOPS_FIELD, SIP_INVITE_TIMEOUT, SIP_INVITE_TIMEOUT_FIELD)
    policy = validate_registrar_policy(data) if entry is not None else {}
    if entry is not None:
        policy[AUDIO_RTCP_MIN_INTERVAL] = AUDIO_RTCP_INTERVAL_FIELD.validate(data[AUDIO_RTCP_MIN_INTERVAL])
        policy[LOCAL_REDIRECT_MAX_HOPS] = LOCAL_REDIRECT_HOPS_FIELD.validate(data[LOCAL_REDIRECT_MAX_HOPS])
    from .account_records import account_number_exceptions

    return {
        **policy,
        **remote_phone_config(data),
        EXTERNAL_CALL_ALLOWED_NUMBERS: account_number_exceptions(entry),
        SIP_INVITE_TIMEOUT: SIP_INVITE_TIMEOUT_FIELD.validate(
            data.get(SIP_INVITE_TIMEOUT, SIP_INVITE_TIMEOUT_FIELD.default)),
        EXTERNAL_CALL_BLOCKED_ENDPOINTS: tuple(data.get(EXTERNAL_CALL_BLOCKED_ENDPOINTS, ())),
        CONF_REGISTRAR_ENABLED: bool(data.get(CONF_REGISTRAR_ENABLED, False)),
        "default_ringing_timeout": data.get("default_ringing_timeout"),
        CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES: data.get(CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES),
        "sip_port": int(data.get("sip_port", VOIP_STACK_SIP_PORT)),
        "rtp_port": int(data.get("rtp_port", VOIP_STACK_RTP_PORT)),
        "advertise_host": (data.get("advertise_host") or "").strip(),
        CONF_SIP_VIDEO: bool(data.get(CONF_SIP_VIDEO, False)),
        CONF_VIDEO_TRANSCODING: bool(data.get(CONF_VIDEO_TRANSCODING, False)),
        CONF_VIDEO_CAMERA_SEND: bool(data.get(CONF_VIDEO_CAMERA_SEND, False)),
    }


def entry_trunk_config(entry: ConfigEntry | None = None) -> dict:
    data = entry.data if entry is not None else {}
    return normalized_trunk_config(data)


def normalized_trunk_config(data) -> dict:
    """Normalize one persisted trunk independently of its HA storage record."""
    from ...core.codec_policy import AUDIO_CODECS, VIDEO_CODECS, normalize_codecs
    from ...drivers.sip.inbound_identity import normalized_did_config
    from ...pbx.plan.inbound_numbers import number_plan
    from ...pbx.account.identity import identity_text
    from ...drivers.sip.outbound_identity import normalized_outbound_identity_config
    codecs = {key: list(normalize_codecs(data[key], supported, allow_empty=key == "trunk_video_codecs"))
              for key, supported in (("trunk_audio_codecs", AUDIO_CODECS), ("trunk_video_codecs", VIDEO_CODECS))
              if data.get(key) is not None}
    from ...drivers.sip.sip_registration_policy import TRUNK_OPTIONS_INTERVAL, TRUNK_OPTIONS_FIELD
    from ...drivers.sip.trunk_identity import normalized_trunk_local_port
    from ...core.sip_invite_size import normalized_invite_size_config
    options = ({TRUNK_OPTIONS_INTERVAL: TRUNK_OPTIONS_FIELD.validate(data[TRUNK_OPTIONS_INTERVAL])}
               if TRUNK_OPTIONS_INTERVAL in data else {})
    register = bool(data.get(CONF_TRUNK_REGISTER, True))
    transport = str(data.get(CONF_TRUNK_TRANSPORT) or "udp").strip().lower()
    inbound_account = identity_text(data.get("trunk_inbound_account", ""), "inbound account")
    return {
        **options,
        **normalized_invite_size_config(data),
        **normalized_did_config(data),
        **number_plan(data),
        **normalized_outbound_identity_config(data),
        **({"ringtone_id": str(data["ringtone_id"])} if data.get("ringtone_id") else {}),
        "trunk_inbound_account": inbound_account,
        CONF_TRUNK_ENABLED: bool(data.get(CONF_TRUNK_ENABLED, False)),
        **codecs,
        "trunk_registration_id": int(data.get("trunk_registration_id") or 1),
        "trunk_outbound_media_address": str(data.get("trunk_outbound_media_address") or "").strip(),
        "trunk_media_nat": str(data.get("trunk_media_nat") or (
            "manual" if data.get("trunk_outbound_media_address") else "auto"
        )),
        CONF_TRUNK_REGISTER: register,
        CONF_TRUNK_ALLOWED_IPS: data.get(CONF_TRUNK_ALLOWED_IPS, []),
        CONF_TRUNK_TRANSPORT: transport,
        CONF_TRUNK_LOCAL_PORT: normalized_trunk_local_port(
            data.get(CONF_TRUNK_LOCAL_PORT), register=register,
            transport=transport, inbound_account=inbound_account),
        CONF_TRUNK_SERVER: str(data.get(CONF_TRUNK_SERVER) or "").strip(),
        CONF_TRUNK_PORT: int(
            VOIP_STACK_SIP_PORT if data.get(CONF_TRUNK_PORT) in (None, "") else data[CONF_TRUNK_PORT]
        ),
        CONF_TRUNK_DOMAIN: str(data.get(CONF_TRUNK_DOMAIN) or "").strip(),
        CONF_TRUNK_USERNAME: str(data.get(CONF_TRUNK_USERNAME) or "").strip(),
        CONF_TRUNK_AUTH_USERNAME: str(data.get(CONF_TRUNK_AUTH_USERNAME) or "").strip(),
        CONF_TRUNK_PASSWORD: str(data.get(CONF_TRUNK_PASSWORD) or ""),
        CONF_TRUNK_EXPIRES: int(data.get(CONF_TRUNK_EXPIRES) or 300),
        CONF_TRUNK_OUTBOUND_PROXY: str(
            data.get(CONF_TRUNK_OUTBOUND_PROXY) or ""
        ).strip(),
        CONF_TRUNK_INBOUND_DEFAULT_TARGET: inbound_trunk_destination(data),
        CONF_AUTOMATION_ROUTING_ENABLED: bool(
            data.get(CONF_AUTOMATION_ROUTING_ENABLED, False)
        ),
    }


def transport_config(hass: HomeAssistant) -> dict:
    runtime = runtime_data(hass)
    if runtime is not None:
        return runtime.transport_config
    return {
        "sip_port": VOIP_STACK_SIP_PORT,
        "rtp_port": VOIP_STACK_RTP_PORT,
        "advertise_host": "",
        **remote_phone_config({}),
    }


def assist_config(hass: HomeAssistant) -> dict:
    runtime = runtime_data(hass)
    return runtime.assist_config if runtime is not None else entry_assist_config(None)


def trunk_config(hass: HomeAssistant, trunk_id: str | None = None) -> dict:
    runtime = runtime_data(hass)
    if runtime is not None and runtime.trunk_configs:
        identity = runtime.default_trunk_id if trunk_id is None else trunk_id
        if identity in runtime.trunk_configs:
            return runtime.trunk_configs[identity]
        if trunk_id:
            raise ValueError("The selected trunk no longer exists")
        return normalized_trunk_config({})
    if trunk_id:
        raise ValueError("The selected trunk no longer exists")
    return runtime.trunk_config if runtime is not None else entry_trunk_config(None)


def configured_number_route(hass: HomeAssistant, target: str, entries, *, source_endpoint_id="", incoming_trunk=False):
    """Resolve local features and inbound numbers identically for preview and dialing."""
    from ...pbx.plan.roster import find_entry
    from .parking_config import resolve_parking_route

    parking = resolve_parking_route(hass, target)
    if parking is not None and find_entry(entries, target, literal_only=True) is None:
        return parking

    if str(target or "").strip().casefold().startswith(("voicemail.", "voicemail+", "mailbox", "*")):
        from .mailbox_config import resolve_mailbox_route

        mailbox = resolve_mailbox_route(hass, target, entries, source_endpoint_id=source_endpoint_id)
        if mailbox is not None:
            return mailbox
    if incoming_trunk:
        from ...pbx.plan.routing import CallContext
        from ...pbx.plan.router import route_inbound_trunk

        return route_inbound_trunk(
            CallContext(call_id="", direction="inbound", origin="trunk", route_hint=target), entries,
        )
    return None


def debug_mode(hass: HomeAssistant) -> bool:
    runtime = runtime_data(hass)
    return bool(runtime.debug_mode) if runtime is not None else False


def media_capture_enabled(hass: HomeAssistant) -> bool:
    """Return whether the user explicitly enabled private media captures."""

    runtime = runtime_data(hass)
    return bool(runtime.media_capture) if runtime is not None else False


def trunk_enabled(cfg: dict) -> bool:
    return bool(
        cfg.get(CONF_TRUNK_ENABLED)
        and cfg.get(CONF_TRUNK_SERVER)
        and (
            (cfg.get(CONF_TRUNK_USERNAME) and cfg.get(CONF_TRUNK_PASSWORD))
            if cfg.get(CONF_TRUNK_REGISTER, True)
            else cfg.get("trunk_inbound_account") or cfg.get(CONF_TRUNK_ALLOWED_IPS)
        )
    )


async def async_advertise_host(hass: HomeAssistant) -> str:
    """Return the IP/host Home Assistant should publish to SIP peers."""
    from homeassistant.components import network

    cfg = transport_config(hass)
    configured = (cfg.get("advertise_host") or "").strip()
    if configured:
        return configured
    addresses = await network.async_get_announce_addresses(hass)
    return next((str(host) for host in addresses if ":" not in str(host)), cfg.get("sip_ipv6_address", ""))
