# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Low-level access to the existing entry-owned browser phone presentation data."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from ..runtime.entry import endpoint_directory as _endpoint_registry
from ..runtime.entry import (
    endpoint_directory,
    require_runtime_data,
)


_MEDIA_COUNTER_KEYS = (
    "rtp_tx_packets",
    "rtp_rx_packets",
    "rtp_tx_bytes",
    "rtp_rx_bytes",
    "video_rtp_tx_packets",
    "video_rtp_rx_packets",
    "video_rtp_tx_bytes",
    "video_rtp_rx_bytes",
    "video_rtp_tx_payload_bytes",
    "video_rtp_dropped_packets",
    "video_access_units_tx",
    "video_access_units_rx",
    "video_drop_addr",
    "video_drop_payload_type",
    "video_drop_error",
    "video_drop_direction",
    "video_drop_connection_hold",
    "video_reordered_packets",
    "video_lost_packets",
    "video_duplicate_packets",
    "video_keyframe_requests",
    "video_symmetric_rtp_keepalives",
    "video_symmetric_rtp_keepalive_payload_type",
    "video_access_unit_queue_max",
    "video_access_unit_queue_drops",
    "video_browser_keyframe_requests",
    "video_rtcp_rx_packets",
    "video_rtcp_rx_bytes",
    "video_rtcp_tx_packets",
    "video_rtcp_tx_bytes",
    "video_rtcp_drop_addr",
    "video_rtcp_drop_error",
    "video_rtcp_drop_queue",
    "video_rtcp_task_errors",
    "video_keepalive_task_errors",
    "video_rtcp_pli_rx",
    "video_rtcp_fir_rx",
    "video_rtcp_keyframe_requests_to_browser",
    "video_jpeg_normalized",
    "video_jpeg_normalizer_errors",
)

_CALL_SCOPED_SOFTPHONE_FIELDS = (
    "session_device_id",
    "caller",
    "callee",
    "local_name",
    "peer_name",
    "dialed_target",
    "connected_party",
    "connected_uri",
    "connected_display_name",
    "caller_name",
    "answered_by",
    "direction",
    "role",
    "call_id",
    "target_device_id",
    "selected_tx_format",
    "selected_rx_format",
    "selected_tx_rtp_format",
    "selected_rx_rtp_format",
    "audio_mode",
    "audio_direction",
    "audio_connection_held",
    "video_active",
    "video_offered",
    "video_requested",
    "video_negotiated",
    "video_status",
    "video_failure_reason",
    "video_format",
    "video_send_format",
    "video_receive_format",
    "video_direction",
    "connected_at",
    "route_kind",
    "sip_uri",
    "media_debug",
)


def _clean_group_token(value: object) -> str:
    return (
        str(value or "")
        .replace("|", " ")
        .replace(";", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()[:32]
    )


def _clean_group_name(value: object) -> str:
    groups: list[str] = []
    for raw in str(value or "").split(","):
        group = _clean_group_token(raw)
        if group and group not in groups:
            groups.append(group)
    return ", ".join(groups)


def _clean_endpoint_field(value: object, *, max_len: int = 32) -> str:
    return (
        str(value or "")
        .replace("|", " ")
        .replace(",", " ")
        .replace(";", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )[:max_len]


def _endpoint_store_id(value: object) -> str:
    """Require the real browser endpoint that owns one state store."""

    endpoint_id = str(value or "").strip()
    if not endpoint_id:
        raise ValueError("a Home Assistant phone endpoint is required")
    return endpoint_id


def _browser_phone_store(hass: HomeAssistant, endpoint_id: str) -> dict[str, Any]:
    """Return one endpoint-scoped Browser phone runtime store.

    Runtime state has one authoritative endpoint-keyed mapping.
    """
    stores = require_runtime_data(hass).browser_phone_states
    key = _endpoint_store_id(endpoint_id)
    store = stores.setdefault(key, {"dnd": False})
    store.setdefault("endpoint_id", key)
    endpoint = endpoint_directory(hass).get(key)
    if endpoint is not None and endpoint.supports_ha_client:
        store.setdefault("device_id", endpoint.ha_device_id)
        store.setdefault("local_name", endpoint.name)
    return store


def _browser_phone_stores(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Return every logical browser softphone store."""
    return require_runtime_data(hass).browser_phone_states


def _account_groups(hass: HomeAssistant, endpoint_id: str) -> dict[str, Any]:
    store = _browser_phone_store(hass, endpoint_id)
    groups = store.setdefault("groups", {})
    endpoint = endpoint_directory(hass).get(endpoint_id)
    return {
        "ring_group": endpoint.ring_group if endpoint is not None else _clean_group_name(groups.get("ring_group")),
        "conference_group": endpoint.conference_group if endpoint is not None else _clean_group_name(groups.get("conference_group")),
        "conference_ring": bool(groups.get("conference_ring", False)),
    }


def _account_extension(hass: HomeAssistant, endpoint_id: str) -> str:
    return _clean_endpoint_field(
        _browser_phone_store(hass, endpoint_id).get("extension")
    )


def _account_auto_answer(hass: HomeAssistant, endpoint_id: str) -> bool:
    return bool(_browser_phone_store(hass, endpoint_id).get("auto_answer", False))


def _account_dnd(hass: HomeAssistant, endpoint_id: str) -> bool:
    endpoint = _endpoint_registry(hass).get(endpoint_id)
    return bool(endpoint is not None and endpoint.dnd)
