# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant services for finite announcements and explicit stop."""

from __future__ import annotations

from homeassistant.exceptions import ServiceValidationError

from ..web.authorization import async_require_service_admin
from ..configuration.duration_policy import resolve_service_timeout
from ...pbx.plan.durations import validate_duration
from ...pbx.plan.ringing_policy import validate_ringing_timeout
from ..configuration.paging_config import MAX_PAGING_TARGETS
from ..runtime.entry import require_runtime_data
from ..runtime.ports import PagingCommands


def validate_announcement(data):
    """Keep the same validation for services and internal paging callers."""
    values = dict(data)
    targets = values.get("targets")
    if isinstance(targets, str) or not isinstance(targets, (list, tuple)) or not targets:
        raise ServiceValidationError("Select one or more paging targets")
    values["targets"] = tuple(dict.fromkeys(str(target).strip() for target in targets if str(target).strip()))
    if not values["targets"] or len(values["targets"]) > MAX_PAGING_TARGETS:
        raise ServiceValidationError("Paging accepts at most sixteen targets")
    has_speech = bool(values.get("message")) and bool(values.get("tts_entity_id"))
    has_media = bool(values.get("media"))
    if has_speech == has_media or (bool(values.get("message")) != bool(values.get("tts_entity_id"))):
        raise ServiceValidationError("Supply message and TTS provider, or one media file")
    try:
        values["answer_timeout"] = validate_ringing_timeout(values.get("answer_timeout"), inherit=True)
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error
    try:
        values["timeout"] = validate_duration(values.get("timeout"), "announcement_timeout")
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error
    if values.get("busy_policy", "skip") != "skip":
        raise ServiceValidationError("Paging busy_policy must be skip")
    return values


def _paging_commands(hass) -> PagingCommands:
    manager = require_runtime_data(hass).paging
    if manager is None:
        raise ServiceValidationError("Paging is not available")
    return manager


async def async_announce(call):
    await async_require_service_admin(call.hass, call)
    data = {**call.data, "timeout": resolve_service_timeout(call.hass, "announcement_timeout", call.data.get("timeout"))}
    return await _paging_commands(call.hass).announce(validate_announcement(data))


async def async_stop_announcement(call):
    await async_require_service_admin(call.hass, call)
    identity = str(call.data.get("announcement_id") or "").strip()
    if not identity:
        raise ServiceValidationError("Select an announcement")
    return await _paging_commands(call.hass).stop_announcement(identity)
