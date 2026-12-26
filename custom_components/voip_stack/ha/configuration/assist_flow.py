# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Add a callable pipeline with its own call controls and destination policy."""
from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigSubentryFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import AssistPipelineSelector, BooleanSelector, NumberSelector, SelectSelector, TextSelector

from .assist_profiles import AssistProfile, CALL_TOOLS, MAX_ASSIST_LIMIT
from .config_validation import entry_route_mappings, route_namespace_conflicts


class AssistPhoneFlow(ConfigSubentryFlow):
    """Keep the original single Assist configuration in its existing editor."""

    async def async_step_user(self, user_input=None):
        return self._form(user_input)

    async def async_step_reconfigure(self, user_input=None):
        self._current = self._get_reconfigure_subentry()
        return self._form(user_input)

    def _form(self, user_input):
        entry = self._get_entry()
        current = getattr(self, "_current", None)
        identity = current.subentry_id if current else ""
        previous = dict(current.data) if current else {}
        values = {**previous, **(user_input or {})}
        runtime = getattr(entry, "runtime_data", None)
        editor = getattr(runtime, "assist_editor", None)
        destinations = editor.destinations() if editor else {}
        errors = {}
        if user_input is not None:
            try:
                profile = AssistProfile.from_data(identity, user_input)
                existing = entry_route_mappings(entry, entry.data, exclude_subentry_id=identity)
                if runtime is not None and runtime.assist_config.get("name"):
                    existing.append({"name": runtime.assist_config["name"]})
                if route_namespace_conflicts(candidate_routes=(profile.name, profile.extension), existing=existing):
                    raise ValueError("assist_phone_conflict")
                if profile.destinations - destinations.keys():
                    raise ValueError("assist_transfer_targets")
                if editor is None:
                    raise ValueError("invalid_assist_phone")
                editor.validate_pipeline(profile.pipeline, profile.receptionist)
            except ValueError as error:
                reason = str(error)
                errors["base"] = reason if reason in {
                    "assist_external_requires_receptionist", "assist_receptionist_pipeline", "invalid_assist_limit",
                    "assist_phone_conflict", "assist_transfer_targets", "assist_role_tools", "assist_greeting_invalid"} else "invalid_assist_phone"
            except (KeyError, HomeAssistantError, TypeError):
                errors["base"] = "invalid_assist_phone"
            else:
                if current is not None:
                    return self.async_update_and_abort(entry, current, data=profile.as_data(), title=profile.name)
                return self.async_create_entry(title=profile.name, data=profile.as_data())
        pipeline = values.get("pipeline")
        pipeline_field = (vol.Optional("pipeline", description={"suggested_value": pipeline})
                          if pipeline and pipeline != "preferred" else vol.Optional("pipeline"))
        choices = [{"value": key, "label": name if name == dial else f"{name} ({dial})"}
                   for key, (name, dial) in sorted(destinations.items(), key=lambda item: item[1][0].casefold())]
        return self.async_show_form(step_id="user", errors=errors, data_schema=vol.Schema({
            vol.Required("name", default=values.get("name", "")): TextSelector(),
            vol.Required("extension", default=values.get("extension", "")): TextSelector(),
            pipeline_field: AssistPipelineSelector(),
            vol.Required("mode", default=values.get("mode", "internal")): SelectSelector({
                "options": ["internal", "receptionist"], "translation_key": "assist_phone_mode", "mode": "dropdown"}),
            vol.Required("allow_external", default=values.get("allow_external", False)): BooleanSelector(),
            vol.Required("advanced_call_context", default=values.get("advanced_call_context", False)): BooleanSelector(),
            vol.Optional("greeting", default=previous.get("greeting", ""),
                         description={"suggested_value": values.get("greeting", "")}): TextSelector({"multiline": True}),
            vol.Optional("waiting_tone", default=previous.get("waiting_tone", False),
                         description={"suggested_value": values.get("waiting_tone", False)}): BooleanSelector(),
            vol.Required("tools", default=list(values.get("tools", ("status", "hangup")))): SelectSelector({
                "options": list(CALL_TOOLS), "translation_key": "assist_phone_tools", "multiple": True}),
            vol.Optional("destinations", default=[d for d in values.get("destinations", ()) if d in destinations]):
                SelectSelector({"options": choices, "multiple": True, "mode": "dropdown"}),
            vol.Required("max_calls", default=values.get("max_calls", 1)): NumberSelector(
                {"min": 1, "max": MAX_ASSIST_LIMIT, "step": 1, "mode": "box"}),
        }))
