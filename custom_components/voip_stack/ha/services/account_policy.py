"""Apply phone account settings from native entities and Home Assistant actions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from ..runtime.entry import endpoint_directory

if TYPE_CHECKING:
    from homeassistant.core import Context


async def async_set_endpoint_dnd(
    hass: HomeAssistant,
    endpoint_id: str,
    enabled: bool,
) -> None:
    """Persist DND through the canonical phone configuration."""
    registry = endpoint_directory(hass)
    endpoint = registry.get(endpoint_id)
    if endpoint is None:
        raise ValueError(f"Unknown phone endpoint: {endpoint_id}")

    from ..configuration.phone_config import CONF_PHONE_DND, update_phone_subentry
    from ..configuration.store import config_entry

    entry = config_entry(hass)
    if entry is not None:
        update_phone_subentry(
            hass,
            entry,
            endpoint_id,
            {CONF_PHONE_DND: bool(enabled)},
        )

    current = registry.get(endpoint_id)
    if current is not None and bool(current.dnd) != bool(enabled):
        registry.update(endpoint_id, dnd=bool(enabled))
    if endpoint.supports_ha_client:
        from ..presentation.browser_phone_runtime import _publish_ha_softphone_state
        _publish_ha_softphone_state(hass, endpoint_id=endpoint_id)


async def async_set_account_settings(
    hass: HomeAssistant,
    *,
    endpoint_id: str,
    extension: object = None,
    ring_group: object = None,
    queues: object = None,
    conference_group: object = None,
    conference_ring: object = None,
    auto_answer: object = None,
    send_video: object = None,
    context: Context | None = None,
    call_id: str = "",
    expected_generation: int | None = None,
    media_client_id: str = "",
) -> dict[str, Any]:
    """Persist the specified fields and apply camera intent to its admitted browser."""
    from ..configuration.phone_config import (
        CONF_PHONE_AUTO_ANSWER, CONF_PHONE_CONFERENCE_GROUP, CONF_PHONE_CONFERENCE_RING,
        CONF_PHONE_EXTENSION, CONF_PHONE_QUEUES, CONF_PHONE_RING_GROUP, CONF_PHONE_SEND_VIDEO,
    )
    from ..presentation.browser_phone_data import _clean_endpoint_field, _clean_group_name, _endpoint_store_id
    from ..presentation.browser_phone_projection import _ha_softphone_state
    from ..presentation.browser_phone_runtime import _async_save_ha_softphone_store, _publish_ha_softphone_state
    from ...pbx.account.membership import normalize_phone_queues

    endpoint_id = _endpoint_store_id(endpoint_id)
    updates = {}
    if extension is not None:
        updates[CONF_PHONE_EXTENSION] = _clean_endpoint_field(extension)
    if queues is not None:
        updates[CONF_PHONE_QUEUES] = list(normalize_phone_queues(queues))
    if ring_group is not None:
        updates[CONF_PHONE_RING_GROUP] = _clean_group_name(ring_group)
    if conference_group is not None:
        updates[CONF_PHONE_CONFERENCE_GROUP] = _clean_group_name(conference_group)
    if conference_ring is not None:
        updates[CONF_PHONE_CONFERENCE_RING] = bool(conference_ring)
    if auto_answer is not None:
        updates[CONF_PHONE_AUTO_ANSWER] = bool(auto_answer)
    target = None
    if send_video is not None:
        from .softphone_video_intent import select_camera_intent_target
        target = select_camera_intent_target(hass, endpoint_id, call_id=call_id,
            expected_generation=expected_generation, media_client_id=media_client_id, context=context)
        updates[CONF_PHONE_SEND_VIDEO] = bool(send_video)
    await _async_save_ha_softphone_store(hass, endpoint_id, updates)
    state = _ha_softphone_state(hass, endpoint_id)
    _publish_ha_softphone_state(hass, state, endpoint_id=endpoint_id)
    if target is not None:
        from .softphone_video_intent import async_apply_send_video_intent
        await async_apply_send_video_intent(hass, endpoint_id, bool(send_video), target=target)
        return _ha_softphone_state(hass, endpoint_id)
    return state
