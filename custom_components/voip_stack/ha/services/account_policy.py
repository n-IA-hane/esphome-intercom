# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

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
        from ..presentation.browser_phone_runtime import _publish_account_state
        _publish_account_state(hass, endpoint_id=endpoint_id)


async def async_set_account_settings(
    hass: HomeAssistant,
    *,
    endpoint_id: str,
    extension: object = None,
    person: object = None,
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
    """Persist account settings and apply camera only to its admitted document."""
    from ..configuration.phone_config import (
        CONF_PHONE_AUTO_ANSWER, CONF_PHONE_CONFERENCE_GROUP, CONF_PHONE_CONFERENCE_RING,
        CONF_PHONE_EXTENSION, CONF_PHONE_QUEUES, CONF_PHONE_RING_GROUP,
    )
    from ..presentation.browser_phone_data import _clean_endpoint_field, _endpoint_store_id
    from ..presentation.browser_phone_projection import _account_state
    from ..presentation.browser_phone_runtime import _async_save_browser_phone_store, _publish_account_state
    from ...pbx.account.membership import normalize_phone_queues

    endpoint_id = _endpoint_store_id(endpoint_id)
    updates = {}
    if extension is not None:
        updates[CONF_PHONE_EXTENSION] = _clean_endpoint_field(extension)
    if person is not None:
        updates["person"] = person
    if queues is not None:
        updates[CONF_PHONE_QUEUES] = list(normalize_phone_queues(queues))
    if ring_group is not None:
        updates[CONF_PHONE_RING_GROUP] = ring_group
    if conference_group is not None:
        updates[CONF_PHONE_CONFERENCE_GROUP] = conference_group
    if any(field in updates for field in (CONF_PHONE_RING_GROUP, CONF_PHONE_QUEUES, CONF_PHONE_CONFERENCE_GROUP)):
        from ..configuration.entry import config_entry
        from ..configuration.group_records import conference_membership_text, resolve_membership_references

        entry = config_entry(hass)
        if entry is not None:
            for field in (CONF_PHONE_RING_GROUP, CONF_PHONE_QUEUES, CONF_PHONE_CONFERENCE_GROUP):
                if field in updates:
                    updates[field] = resolve_membership_references(entry, field, updates[field])
            if CONF_PHONE_CONFERENCE_GROUP in updates:
                from ..configuration.phone_config import phone_subentry_by_endpoint_id
                from ...pbx.account.membership import membership_names

                row = phone_subentry_by_endpoint_id(entry, endpoint_id)
                if row is not None:
                    updates[CONF_PHONE_CONFERENCE_GROUP] = conference_membership_text(row.data.get(CONF_PHONE_CONFERENCE_GROUP, ""),
                        membership_names(CONF_PHONE_CONFERENCE_GROUP, updates[CONF_PHONE_CONFERENCE_GROUP]))
    if conference_ring is not None:
        updates[CONF_PHONE_CONFERENCE_RING] = bool(conference_ring)
    if auto_answer is not None:
        updates[CONF_PHONE_AUTO_ANSWER] = bool(auto_answer)
    target = None
    if send_video is not None:
        from .browser_video_intent import select_camera_intent_target
        target = select_camera_intent_target(hass, endpoint_id, call_id=call_id,
            expected_generation=expected_generation, media_client_id=media_client_id, context=context)
        if target is None:
            from homeassistant.exceptions import ServiceValidationError
            raise ServiceValidationError("Choose an active browser client to change its camera")
    if updates:
        await _async_save_browser_phone_store(hass, endpoint_id, updates)
    if target is not None:
        from .browser_video_intent import async_apply_send_video_intent
        await async_apply_send_video_intent(hass, endpoint_id, bool(send_video), target=target)
    state = _account_state(hass, endpoint_id)
    _publish_account_state(hass, state, endpoint_id=endpoint_id)
    if target is not None and target.current():
        from ...drivers.ws.frame_ports import document_video_port
        port = document_video_port(target.participant)
        state["send_video"] = bool(port is not None and port.document_can_send)
    return state
