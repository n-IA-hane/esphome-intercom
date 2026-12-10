"""Phonebook contacts configured without creating phone devices or entities."""

import voluptuous as vol

from homeassistant.config_entries import ConfigSubentryFlow
from homeassistant.helpers.selector import SelectSelector, TextSelector, NumberSelector

from .config_validation import entry_route_mappings
from .contact_rules import ContactProfileError, contact_from_data, validate_contact_namespace
from .form_fields import SectionedSchema, flatten_form_sections
from ...pbx.plan.durations import configured_service_timeout

CONTACT_FORM_SECTIONS = {"compatibility": {"sip_profile", "dahua_audio"}}


class ContactSubentryFlowHandler(ConfigSubentryFlow):
    def __init__(self):
        self._kind = "contact"
        self._current = None

    async def async_step_user(self, user_input=None):
        if user_input is not None:
            self._kind = user_input["type"]
            return await self.async_step_contact()
        return self.async_show_form(
            step_id="user",
            last_step=False,
            data_schema=vol.Schema(
                {
                    vol.Required("type", default="contact"): SelectSelector(
                        {
                            "options": ["contact", "automation"],
                            "mode": "dropdown",
                            "translation_key": "contact_type",
                        }
                    ),
                }
            ),
        )

    async def async_step_reconfigure(self, user_input=None):
        self._current = self._get_reconfigure_subentry()
        self._kind = (
            "automation"
            if self._current.data.get("metadata", {}).get("virtual_endpoint")
            == "automation"
            else "contact"
        )
        return await self.async_step_contact(user_input)

    def _save_to_address_book(self, contact, data) -> bool:
        """File a plain address-book contact in the contact store, not a subentry.

        Returns False, so the caller creates a subentry, for a device or
        Automation contact, or when the store is not available yet.
        """
        from ...pbx.contacts.legacy import contact_from_roster_record, is_address_book_record
        from ...pbx.contacts.model import MANUAL_SOURCE

        runtime = getattr(self._get_entry(), "runtime_data", None)
        store = getattr(runtime, "contacts", None)
        if store is None or not is_address_book_record(data):
            return False
        previous = {item.id: item for item in store.contacts(MANUAL_SOURCE)}.get(data["id"])
        store.upsert_manual([
            contact_from_roster_record(data, region=store.settings().home_region, previous=previous)
        ])
        phonebook = getattr(runtime, "phonebook", None)
        if phonebook is not None:
            phonebook.request_refresh()
        return True

    async def async_step_contact(self, user_input=None):
        from .group_flow import destination_options
        previous = dict(self._current.data) if self._current is not None else {}
        values = {**previous, **previous.get("metadata", {})}
        if self._kind == "automation":
            values["timeout"] = (
                values["automation_timeout"] if "automation_timeout" in values
                else configured_service_timeout(self._get_entry().data, "automation_timeout")
            )
        errors = {}
        if user_input is not None:
            user_input = flatten_form_sections(user_input, CONTACT_FORM_SECTIONS)
            values.update(user_input)
            values["type"] = self._kind
            try:
                contact = contact_from_data(values)
                entry = self._get_entry()
                validate_contact_namespace([contact], existing=entry_route_mappings(
                    entry, entry.data, exclude_contact_id=previous.get("id"),
                ))
                if self._kind == "contact" and not (
                    contact.number or contact.sip_uri or contact.address
                ):
                    raise ValueError("A contact requires a number or SIP address")
            except ContactProfileError:
                errors["base"] = "invalid_sip_profile"
                errors["compatibility"] = "invalid_sip_profile"
            except ValueError:
                errors["base"] = "invalid_contact"
            else:
                data = {**previous, **vars_from_contact(contact)}
                if self._current is None and self._save_to_address_book(contact, data):
                    return self.async_abort(reason="contact_saved_to_phonebook")
                if self._current is not None:
                    return self.async_update_and_abort(
                        self._get_entry(),
                        self._current,
                        data=data,
                        title=contact.display_name,
                    )
                return self.async_create_entry(
                    title=contact.display_name,
                    data=data,
                    unique_id=f"contact:{contact.id}",
                )
        schema = {
            vol.Required("name", default=values.get("name", "")): TextSelector(),
            vol.Optional(
                "extension", default=values.get("extension", "")
            ): TextSelector(),
        }
        if self._kind == "automation":
            schema.update(
                {
                    vol.Optional(
                        "fallback_destination",
                        default=values.get("fallback_destination", ""),
                    ): SelectSelector({"options": destination_options(self.hass, self._get_entry()),
                                       "custom_value": True, "mode": "dropdown"}),
                    vol.Required(
                        "timeout", default=values["timeout"]
                    ): NumberSelector(
                        {
                            "min": 1,
                            "max": 300,
                            "unit_of_measurement": "s",
                            "mode": "box",
                        }
                    ),
                }
            )
        else:
            schema.update(
                {
                    vol.Optional(
                        "number", default=values.get("number", "")
                    ): TextSelector(),
                    vol.Optional(
                        "sip_uri", default=values.get("sip_uri", "")
                    ): TextSelector(),
                    vol.Optional("sip_profile", default=values.get("sip_profile", "auto")): SelectSelector(
                        {"options": ["auto", "dahua"], "mode": "dropdown", "translation_key": "sip_profile"}
                    ),
                    vol.Optional("dahua_audio", default=values.get("dahua_audio", "auto")): SelectSelector(
                        {"options": ["auto", "standard", "pcm", "symmetric"], "mode": "dropdown", "translation_key": "dahua_audio"}
                    ),
                }
            )
        return self.async_show_form(
            step_id="contact", data_schema=SectionedSchema(vol.Schema(schema), CONTACT_FORM_SECTIONS,
                errors=errors, error_key="invalid_sip_profile"), errors=errors
        )


def vars_from_contact(contact):
    return {
        key: getattr(contact, key)
        for key in (
            "id",
            "name",
            "extension",
            "address",
            "sip_uri",
            "number",
            "port",
            "enabled",
            "ha_bridge",
            "metadata",
        )
    }
