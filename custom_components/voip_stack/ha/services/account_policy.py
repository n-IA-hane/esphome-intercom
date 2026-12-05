"""Apply and publish one account DND setting for SIP, entity and service callers."""

from homeassistant.core import HomeAssistant
from ..runtime.entry import endpoint_directory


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
