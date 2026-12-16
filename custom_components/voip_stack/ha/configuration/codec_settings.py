# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Trunk codec allowlists and removal of unpublished account preferences."""

from collections.abc import Mapping
from typing import Any

from ...core.codec_policy import AUDIO_CODECS, VIDEO_CODECS, CodecPolicy, normalize_codecs


RETIRED_CODEC_PREFERENCE_KEYS = frozenset({
    "audio_codecs", "video_codecs", "audio_codecs_inherit", "video_codecs_inherit",
})
RETIRED_TRUNK_CODEC_INHERIT_KEYS = frozenset({
    "trunk_audio_codecs_inherit", "trunk_video_codecs_inherit",
})


def without_codec_preferences(data: Mapping[str, Any]) -> dict[str, Any]:
    """Keep every setting except the four unpublished preference fields."""
    return {key: value for key, value in data.items() if key not in RETIRED_CODEC_PREFERENCE_KEYS}


def _clean_trunk_codec_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in data.items()
              if key not in RETIRED_TRUNK_CODEC_INHERIT_KEYS}
    for key, supported in (("trunk_audio_codecs", AUDIO_CODECS), ("trunk_video_codecs", VIDEO_CODECS)):
        value = result.get(key)
        # Stable string allowlists keep their stored values. Only the dev row
        # representation needs conversion; disabled rows cannot grant a codec.
        if isinstance(value, (list, tuple)) and any(isinstance(row, dict) for row in value):
            result[key] = list(normalize_codecs(value, supported, allow_empty=key == "trunk_video_codecs"))
    return result


def async_remove_retired_codec_preferences(hass, entry) -> bool:
    """Persist the bounded cleanup without changing identities or trunk filters."""
    data = _clean_trunk_codec_fields(without_codec_preferences(entry.data))
    options = without_codec_preferences(entry.options)
    updates = []
    for row in entry.subentries.values():
        if row.subentry_type not in {"phone", "trunk"}:
            continue
        cleaned = without_codec_preferences(row.data)
        if row.subentry_type == "trunk":
            cleaned = _clean_trunk_codec_fields(cleaned)
        if cleaned != row.data:
            updates.append((row, cleaned))
    # Validate all row conversions before the first native storage mutation.
    for row, cleaned in updates:
        hass.config_entries.async_update_subentry(entry, row, data=cleaned)
    parent_changed = data != entry.data or options != entry.options
    if parent_changed:
        hass.config_entries.async_update_entry(entry, data=data, options=options)
    return parent_changed or bool(updates)


def trunk_codec_policy(hass, *, trunk_id: str) -> CodecPolicy:
    """Read only the selected trunk's explicit codec allowlists."""
    from .config import trunk_config

    return CodecPolicy.from_config(trunk_config(hass, trunk_id=trunk_id or None))
