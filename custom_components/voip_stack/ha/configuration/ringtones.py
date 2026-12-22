"""Local ringtone profiles owned by the integration, independent of call routing."""
from __future__ import annotations

from ...core.sip_alert import alert_key

PROFILE = "ringtone"


def clean_profile(values):
    name = str(values.get("name") or "").strip()
    if not name or len(name) > 64 or not name.isprintable():
        raise ValueError("invalid_ringtone_name")
    key = alert_key(values.get("alert_info"))
    media = values.get("media") or ""
    if isinstance(media, dict):
        media = media.get("media_content_id") or ""
    if media and (not isinstance(media, str) or not media.startswith("media-source://media_source/")
                  or len(media) > 2048 or not media.isprintable()):
        raise ValueError("invalid_ringtone_media")
    if not key and not media:
        raise ValueError("empty_ringtone")
    return {"name": name, "alert_info": key, "media": media}


def ringtone_profile(entry, ringtone_id):
    if not ringtone_id:
        return None
    row = getattr(entry, "subentries", {}).get(ringtone_id)
    if row is not None and row.subentry_type == PROFILE:
        try:
            return clean_profile(row.data)
        except (ValueError, TypeError):
            return None
    return None


def ringtone_options(entry):
    return [{"value": identity, "label": profile["name"]}
            for identity, row in getattr(entry, "subentries", {}).items()
            if row.subentry_type == PROFILE and (profile := ringtone_profile(entry, identity))]


async def ringtone_fields(hass, entry, selected="", language=None):
    """Resolve labels live. Deleting a profile never selects another by name."""
    import voluptuous as vol
    from homeassistant.helpers.selector import SelectSelector
    from homeassistant.helpers.translation import async_get_translations
    from .const import DOMAIN

    options = ringtone_options(entry)
    if not options and not selected:
        return {}
    labels = await async_get_translations(hass, language or hass.config.language, "selector", [DOMAIN])
    label = labels.get(f"component.{DOMAIN}.selector.ringtone_profile.options.default", "Default")
    default = selected if any(o["value"] == selected for o in options) else ""
    return {vol.Optional("ringtone_id", default=default): SelectSelector({
        "options": [{"value": "", "label": label}, *options], "mode": "dropdown"})}
