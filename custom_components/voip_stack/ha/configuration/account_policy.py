# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Persist the central external-call permission for native phone accounts."""

from homeassistant.exceptions import ServiceValidationError

from .account_records import account_number_exceptions, phone_subentry_by_endpoint_id
from ..runtime.entry import runtime_data
from ...pbx.plan.trunk_policy import EXTERNAL_CALL_ALLOWED_NUMBERS, EXTERNAL_CALL_BLOCKED_ENDPOINTS


def apply_external_call_policy(runtime, entry) -> None:
    """Replace the two projections together without interrupting active calls."""
    config = runtime.transport_config
    blocked = tuple(entry.data.get(EXTERNAL_CALL_BLOCKED_ENDPOINTS, ()))
    numbers = account_number_exceptions(entry)
    if blocked == config.get(EXTERNAL_CALL_BLOCKED_ENDPOINTS) and numbers == config.get(EXTERNAL_CALL_ALLOWED_NUMBERS):
        return
    config[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = blocked
    config[EXTERNAL_CALL_ALLOWED_NUMBERS] = numbers
    if observer := runtime.services.get("phone_state"):
        observer.refresh(dialogs=observer.dialogs)


def async_update_external_call_access(hass, entry, endpoint_id: str, allowed: bool) -> None:
    """Update the existing central permission after a caller admits its account."""
    if hass.config_entries.async_get_entry(entry.entry_id) is not entry:
        raise ServiceValidationError("VoIP Stack configuration changed during the permission update")
    if not isinstance(endpoint_id, str) or not endpoint_id.strip() or type(allowed) is not bool:
        raise ValueError("Select one account and a boolean external-call permission")
    runtime = runtime_data(hass)
    endpoint = runtime.endpoints.get(endpoint_id) if runtime is not None else None
    if endpoint is None and phone_subentry_by_endpoint_id(entry, endpoint_id) is None:
        raise ServiceValidationError("The selected VoIP account no longer exists")
    data = dict(entry.data)
    blocked = set(data.get(EXTERNAL_CALL_BLOCKED_ENDPOINTS, ()))
    previous = endpoint_id not in blocked
    if previous != allowed:
        if allowed:
            blocked.discard(endpoint_id)
        else:
            blocked.add(endpoint_id)
        if blocked:
            data[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = sorted(blocked)
        else:
            data.pop(EXTERNAL_CALL_BLOCKED_ENDPOINTS, None)
        hass.config_entries.async_update_entry(entry, data=data)
    # Permission changes affect new legs without replacing an active transport.
    if runtime is not None:
        apply_external_call_policy(runtime, entry)
