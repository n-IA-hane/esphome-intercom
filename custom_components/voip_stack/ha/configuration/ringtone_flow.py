"""Configure one reusable sound for browser and SIP phones."""

import voluptuous as vol
from homeassistant.config_entries import ConfigSubentryFlow
from homeassistant.helpers.selector import BooleanSelector, MediaSelector, TextSelector

from .ringtones import PROFILE, clean_profile


class RingtoneFlow(ConfigSubentryFlow):
    async def async_step_user(self, user_input=None):
        return self._form(user_input)

    async def async_step_reconfigure(self, user_input=None):
        return self._form(user_input, self._get_reconfigure_subentry())

    def _form(self, user_input, current=None):
        entry = self._get_entry()
        values = {**(current.data if current else {}), **(user_input or {})}
        errors = {}
        if user_input is not None:
            try:
                if user_input.get("clear_media"):
                    values["media"] = ""
                profile = clean_profile(values)
                if any(row.subentry_type == PROFILE and row is not current and
                       row.title.casefold() == profile["name"].casefold()
                       for row in entry.subentries.values()):
                    raise ValueError("duplicate_ringtone")
            except ValueError as err:
                errors["base"] = str(err)
            else:
                if current is not None:
                    return self.async_update_and_abort(entry, current, data=profile, title=profile["name"],
                        reason="reconfigure_successful")
                return self.async_create_entry(title=profile["name"], data=profile)
        media = values.get("media")
        if media and isinstance(media, str):
            media = {"media_content_id": media, "media_content_type": "music"}
        fields = {
            vol.Required("name", default=values.get("name", "")): TextSelector(),
            vol.Optional("media", default=media or vol.UNDEFINED): MediaSelector({"accept": ["audio/*"]}),
            vol.Optional("alert_info", default=values.get("alert_info", "")): TextSelector(),
        }
        if current and current.data.get("media"):
            fields[vol.Optional("clear_media", default=False)] = BooleanSelector()
        return self.async_show_form(step_id="user", data_schema=vol.Schema(fields), errors=errors)
