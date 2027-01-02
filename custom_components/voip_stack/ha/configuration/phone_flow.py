# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""HA form and account validation for a native phone subentry."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
import voluptuous as vol
from homeassistant.config_entries import ConfigSubentryFlow
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    NumberSelector,
    ObjectSelector,
    SelectSelector,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from .config_validation import entry_route_mappings as _entry_route_mappings
from .account_records import account_identity, linked_contact, route_account_identity, validate_account_person
from .mailbox_config import (
    CONF_VOICEMAIL_TRANSCRIPTION_ENABLED, INITIAL_MAILBOX_MAX_SECONDS, account_mailbox_settings, new_account_mailbox,
)
from .mailbox_form import MAILBOX_FIELDS, add_mailbox_fields, async_apply_mailbox_fields
from .codec_settings import without_codec_preferences
from .managed_phones import CONF_ESPHOME_ENROLLMENTS, EXTRA_LINE, MANAGED_ACCOUNT_ID, bound_handset
from homeassistant.data_entry_flow import Required as visible_required
from ...pbx.plan.feature_address import FeatureCodes
from .config_validation import conflicting_route, mailbox_route_aliases, RouteOccupancy
from .phone_config import (
    CONF_PHONE_AUTO_ANSWER,
    CONF_PHONE_CONFERENCE_GROUP,
    CONF_PHONE_CONFERENCE_RING,
    CONF_PHONE_DND,
    CONF_PHONE_ENABLED,
    CONF_PHONE_ENDPOINT_ID,
    CONF_PHONE_EXTENSION,
    CONF_PHONE_KIND,
    CONF_PHONE_NAME,
    CONF_PHONE_OFFLINE_FORWARD_TARGET,
    CONF_PHONE_OFFLINE_POLICY,
    CONF_PHONE_PASSWORD,
    CONF_PHONE_RING_GROUP,
    CONF_PHONE_QUEUES,
    CONF_PHONE_USERNAME,
    CONF_PHONE_VIDEO_ENABLED,
    CONF_PHONE_POLICY,
    PHONE_SUBENTRY_TYPE,
    persisted_phone_policy,
    draft_phone_subentry,
    phone_endpoint_id,
    phone_subentry_data,
    phone_subentry_storage_data,
    validate_phone_subentry_data,
)
from ...pbx.account.phone_endpoint import EndpointKind, OfflinePolicy
from ...pbx.account.phone_policy import DestinationKind, PhoneDestination
from ...pbx.plan.trunk_policy import EXTERNAL_CALL_ALLOWED_NUMBERS, validate_external_numbers
from ...drivers.sip.sip_registrar import generate_password, normalize_username
from .form_fields import _group_route_values, flatten_form_sections, SectionedSchema


ACCOUNT_FORM_SECTIONS = {
    "routing": {"forward_route", "busy_route", "unavailable_route", "no_answer_route",
                "ringing_timeout", "inherit_ringing_timeout"},
    "membership": {CONF_PHONE_RING_GROUP, CONF_PHONE_QUEUES, CONF_PHONE_CONFERENCE_GROUP,
                   CONF_PHONE_CONFERENCE_RING},
    "identity": {"outbound_caller_id", "outbound_caller_name", "allow_external_calls", EXTERNAL_CALL_ALLOWED_NUMBERS,
                 "external_blocked_route"},
    "settings": {CONF_PHONE_ENABLED, "follow_presence", CONF_PHONE_DND, CONF_PHONE_VIDEO_ENABLED,
                 CONF_PHONE_AUTO_ANSWER, "voicemail_enabled", CONF_VOICEMAIL_TRANSCRIPTION_ENABLED,
                 "voicemail_email_enabled", "voicemail_email_sender"},
    "voicemail_options": MAILBOX_FIELDS,
}


_ACCOUNT_WITH_QUICK_CONTACTS = {**ACCOUNT_FORM_SECTIONS, "quick_contacts": {"quick_order", "quick_reset"}}


def _mailbox_snapshot(data):
    """Treat omitted defaults and the values saved by an untouched form alike."""
    return {"enabled": False, "transcription_enabled": False, "max_seconds": INITIAL_MAILBOX_MAX_SECONDS,
            **data.get("voicemail", {})}


@dataclass(frozen=True, slots=True)
class PendingAccountContact:
    """An in-process request to attach a contact to the phone HA actually creates."""

    name: str
    extension: str
    valid: Callable[[str, str], bool]
    attach: Callable[[str, str], None]
    email: str = ""
    person: str = ""


class PhoneSubentryFlowHandler(ConfigSubentryFlow):
    """Add or reconfigure one logical SIP account."""

    _kind: EndpointKind | None = None
    _reconfigure = False
    _suggested_password = ""
    _submitted: Mapping[str, Any] | None = None
    _conflicting_field = ""
    _conflicting_owner = ""
    _initial_password: str | None = None
    _account_draft = None
    _pending_contact: PendingAccountContact | None = None
    _physical_binding_options = None
    _binding_labels: dict[str, str] | None = None
    _esp_binding_choices: dict[str, tuple[str, str]] | None = None
    _initial_quick = None
    _new_favorites: tuple[str, str, list[str]] | None = None
    _quick_labels = None
    _initial_mailbox = None
    _mail_contact: tuple[str, str] = ("", "")
    _mail_sender: str = ""
    _requested_sender: str = ""
    _mail_senders: tuple[str, ...] = ()
    _mail_description: str = ""

    _initial_desk_bindings = None
    _initial_esp_binding: str | None = None
    _initial_person: str | None = None
    _initial_owner: str = ""
    _new_person: str = ""
    _sharing_note: str = ""
    _person_entries: dict[str, str] | None = None
    _route_numbers: Mapping[str, Any] = {}
    _route_defaults: Mapping[str, str] = {}
    _companion_options = None
    _allow_external_calls: bool | None = None
    _external_call_access_initial: bool | None = None
    _permission_record_id: str | None = None
    _permission_unique_id: str | None = None
    _permission_existing_ids: frozenset[str] | None = None

    @property
    def account_draft(self):
        """Expose the same preallocated record to a containing physical flow."""
        return self._account_draft

    def _current_data(self) -> Mapping[str, Any]:
        if not self._reconfigure:
            data: dict[str, Any] = {"voicemail": new_account_mailbox(self.hass)}
            if draft := self._pending_contact:
                data.update({CONF_PHONE_NAME: draft.name, CONF_PHONE_EXTENSION: draft.extension,
                             CONF_PHONE_USERNAME: draft.extension})
            return data
        from .group_records import project_phone_memberships
        row = self._get_reconfigure_subentry()
        data = phone_subentry_data(row)
        if person := account_identity(self._get_entry(), row):
            data["person"] = person
        else:
            data.pop("person", None)
        return project_phone_memberships(self._get_entry(), phone_endpoint_id(row), data)

    def _validate_person(self, value, *, current=None) -> str:
        person = validate_account_person(self.hass, value, current=current)
        if person and person != current and (expected := (self._person_entries or {}).get(person)):
            actual = er.async_get(self.hass).async_get(person)
            if actual is None or actual.id != expected:
                raise ValueError("invalid_account_person")
        return person

    def _linked_email(self) -> tuple[str, str]:
        if self._pending_contact:
            return "", self._pending_contact.email
        entry = self._get_entry()
        book = getattr(getattr(entry, "runtime_data", None), "contacts", None)
        if self._reconfigure and book is not None and getattr(book, "manual_readable", False):
            contact = book.contact_for_account(entry.entry_id, self._get_reconfigure_subentry().subentry_id)
            if contact:
                return contact.id, contact.email
        return "", ""

    def _delivery_fields(self, fields, voicemail, translated):
        from .smtp_delivery import smtp_recipient, smtp_senders

        def label(key, fallback):
            return translated.get(f"component.voip_stack.selector.phone_route.options.{key}", fallback)

        self._mail_contact = self._linked_email()
        address = self._mail_contact[1]
        saved = voicemail.get("email_recipient", "")
        recipient = smtp_recipient(self.hass, saved) if saved else None
        senders = smtp_senders(self.hass)
        self._mail_senders = tuple(sender["id"] for sender in senders)
        self._mail_sender = recipient["sender_id"] if recipient else ""
        description = [address or label("email_missing", "No contact email")]
        if saved and (not recipient or recipient["email"] != address):
            previous = recipient["email"] if recipient else label("mail_unavailable", "Unavailable")
            description.append(label("mail_current", "Current delivery remains unchanged") + " · " + previous)
        if not senders:
            description.append(label("smtp_missing", "No SMTP sender available"))
        self._mail_description = " · ".join(description)
        fields[vol.Optional("voicemail_email_enabled", default=bool(saved))] = BooleanSelector()
        if len(senders) > 1:
            sender_field = (vol.Optional("voicemail_email_sender", default=self._mail_sender)
                            if self._mail_sender else vol.Optional("voicemail_email_sender"))
            fields[sender_field] = SelectSelector({
                "options": [{"value": sender["id"], "label": sender["name"]} for sender in senders],
                "mode": "dropdown",
            })

    def _delivery_request(self, values, mailbox, errors):
        """Only explicit opt-in or sender changes can target the current contact."""
        enabled = values.get("voicemail_email_enabled")
        if enabled is None:
            return ""
        if not enabled:
            mailbox.pop("email_recipient", None)
            return ""
        sender = values.get("voicemail_email_sender")
        if mailbox.get("email_recipient") and (not sender or sender == self._mail_sender):
            return ""
        if not mailbox.get("enabled"):
            errors["voicemail_email_enabled"] = "phone_mail_requires_voicemail"
        elif not self._mail_contact[1]:
            errors["voicemail_email_enabled"] = "phone_mail_address"
        elif not self._mail_senders:
            errors["voicemail_email_enabled"] = "phone_mail_recipient"
        elif len(self._mail_senders) == 1 and not sender:
            return self._mail_senders[0]
        elif sender not in self._mail_senders:
            errors["voicemail_email_sender"] = "phone_mail_sender"
        else:
            return sender
        return ""

    async def _common_schema(self, errors=None, *, draft=None) -> vol.Schema:
        from .group_records import membership_group_records, resolve_membership_references
        from ...pbx.account.membership import membership_names, normalize_phone_queues

        current = self._current_data() if draft is None else draft
        entry = self._get_entry()
        group_choices = {kind: [{'value': row['name'], 'label': row['name']}
                               for row in membership_group_records(entry, kind).values()] for kind in ('ring', 'queue', 'conference')}
        selected_conferences = resolve_membership_references(entry, "conference_group", current.get(CONF_PHONE_CONFERENCE_GROUP))
        runtime = getattr(entry, 'runtime_data', None)
        policy = persisted_phone_policy(current)

        from homeassistant.helpers.translation import async_get_translations
        from .const import DOMAIN
        from .form_fields import phone_route_label, phone_route_menus, phone_route_selector, phone_route_value
        from .route_choices import ACCOUNT_RULES, route_choices, route_rule

        language = self.context.get("language") or self.hass.config.language
        translated = await async_get_translations(self.hass, language, "selector", [DOMAIN])
        route_labels = {key: translated.get(f"component.{DOMAIN}.selector.phone_route.options.{key}", fallback)
                        for key, fallback in (("none", "No rule"), ("voicemail", "Voicemail"),
                            ("hangup", "End the call"), ("mailbox_for", "Voicemail for {name}"),
                            ("mobile", "Mobile"), ("home", "Home"), ("work", "Work"), ("fax", "Fax"),
                            ("other", "Other"), ("missing_number", "Removed number"))}
        account_ref = self.context.get("subentry_id", "") if self._reconfigure else ""
        from ...pbx.plan.trunk_policy import external_call_denied

        if account_ref:
            contact = linked_contact(entry, entry.subentries.get(account_ref))
            self._initial_owner = contact.id if contact else ""
            others = [entry.subentries[link.subentry_id].title for link in contact.account_links
                      if link.subentry_id != account_ref and link.subentry_id in entry.subentries] if contact else []
            self._sharing_note = (translated.get(f"component.{DOMAIN}.selector.phone_route.options.shared_identity",
                                                "Identity shared with") + " " + ", ".join(others)) if others else ""
        self._initial_person = current.get("person")
        suggested_person = self._initial_person
        if self._pending_contact and not self._reconfigure and draft is None:
            suggested_person = self._pending_contact.person
        # A registry removal can free the same entity ID for a different person.
        if self._person_entries is None:
            self._person_entries = {row.entity_id: row.id for row in er.async_get(self.hass).entities.values()
                                    if row.domain == "person"}
        fields: dict[Any, Any] = {
            vol.Required(
                CONF_PHONE_NAME,
                default=str(current.get(CONF_PHONE_NAME) or ""),
            ): TextSelector(),
            vol.Optional(
                CONF_PHONE_EXTENSION,
                default=str(current.get(CONF_PHONE_EXTENSION) or ""),
            ): TextSelector(),
            vol.Optional("person", description={"suggested_value": suggested_person}
                         if suggested_person else {}): EntitySelector({"domain": "person"}),
            vol.Required(
                CONF_PHONE_ENABLED,
                default=bool(current.get(CONF_PHONE_ENABLED, True)),
            ): BooleanSelector(),
            vol.Optional("follow_presence", default=bool(current.get("follow_presence"))): BooleanSelector(),
            vol.Required(
                CONF_PHONE_DND,
                default=bool(current.get(CONF_PHONE_DND, False)),
            ): BooleanSelector(),
            vol.Optional(
                CONF_PHONE_RING_GROUP,
                default=list(membership_names('ring_group', current.get(CONF_PHONE_RING_GROUP))),
            ): SelectSelector({'options': group_choices['ring'], 'multiple': True, 'mode': 'dropdown'}),
            vol.Optional(CONF_PHONE_QUEUES, default=list(normalize_phone_queues(current.get(CONF_PHONE_QUEUES)))):
                SelectSelector({'options': group_choices['queue'], 'multiple': True, 'mode': 'dropdown'}),
            vol.Optional(
                CONF_PHONE_CONFERENCE_GROUP,
                default=list(membership_names('conference_group', selected_conferences)),
            ): SelectSelector({'options': group_choices['conference'], 'multiple': True, 'mode': 'dropdown'}),
            vol.Required(
                CONF_PHONE_CONFERENCE_RING,
                default=bool(current.get(CONF_PHONE_CONFERENCE_RING, False)),
            ): BooleanSelector(),
            vol.Required(
                CONF_PHONE_VIDEO_ENABLED,
                default=bool(current.get(CONF_PHONE_VIDEO_ENABLED, True)),
            ): BooleanSelector(),
        }
        destinations = route_choices(entry, account_ref, admin=True, contacts=True)
        # An open dialog can submit a number that was deleted after it was shown.
        # Keep it selectable, so the reply is a clear error and never another number.
        shown = {row["id"]: row for row in destinations if row["section"] == "numbers"}
        missing = [{**row, "kind": "missing_number", "detail": ""} for identity, row in self._route_numbers.items()
                   if identity not in shown]
        self._route_numbers = {**self._route_numbers, **shown}
        menus = phone_route_menus([*destinations, *missing], route_labels)
        submitted = self._submitted if self._submitted is not None and draft is None else {}
        own_targets = tuple(str(current.get(key) or "") for key in (CONF_PHONE_ENDPOINT_ID, CONF_PHONE_USERNAME))
        self._route_defaults = {}
        # Only a destination inside the PBX can replace a call that may not leave it.
        hangup = phone_route_value(PhoneDestination(DestinationKind.HANGUP))
        internal = {**menus, "action": [row for row in menus["action"] if row["value"] != hangup],
                    "numbers": [], "phonebook": []}
        route_fields = {}
        for field, slot in ACCOUNT_RULES:
            key = field + "_route"
            rule = route_rule(entry, own_targets, getattr(policy, slot), destinations, viewer=account_ref)
            self._route_defaults[key] = phone_route_value(getattr(policy, slot), own_targets)
            value = submitted.get(key, "").strip() or self._route_defaults[key]
            label = (phone_route_label(rule, route_labels) if rule is not None and value == self._route_defaults[key]
                     else next((option["label"] for options in menus.values() for option in options
                                if option["value"] == value), value))
            route_fields[key] = (vol.Optional(key, default=value),
                                 phone_route_selector(internal if field == "external_blocked" else menus, value, label))
        blocked_field, blocked_selector = route_fields.pop("external_blocked_route")
        fields.update(route_fields.values())
        fields[vol.Optional('inherit_ringing_timeout', default=policy.ringing_timeout is None)] = BooleanSelector()
        fields[visible_required('ringing_timeout',
                default=policy.ringing_timeout if policy.ringing_timeout is not None else entry.data.get('default_ringing_timeout', 0),
                visible={'field': 'inherit_ringing_timeout', 'value': False})] = NumberSelector({
            'min': 0, 'max': 3600, 'step': 0.1, 'unit_of_measurement': 's', 'mode': 'box'})
        fields[vol.Optional(CONF_PHONE_USERNAME, default=str(current.get(CONF_PHONE_USERNAME) or ""))] = TextSelector()
        password_field: vol.Marker
        if self._reconfigure:
            # HA's masked selector shows the suggestion in this admin flow only.
            # The frontend can omit a cleared optional field on submission.
            password_field = vol.Optional(
                CONF_PHONE_PASSWORD, default="",
                description={"suggested_value": self._initial_password} if self._initial_password else {},
            )
        else:
            if not self._suggested_password:
                self._suggested_password = str(current.get(CONF_PHONE_PASSWORD) or generate_password())
            password_field = vol.Required(CONF_PHONE_PASSWORD, default=self._suggested_password)
        fields[password_field] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
        if self._external_call_access_initial is None:
            self._external_call_access_initial = not bool(external_call_denied(
                entry.data, str(current.get(CONF_PHONE_ENDPOINT_ID) or "")))
        permission_default = (self._external_call_access_initial
                              if self._allow_external_calls is None else self._allow_external_calls)
        fields.update({
            vol.Required("allow_external_calls", default=permission_default):
                BooleanSelector(),
            vol.Optional(EXTERNAL_CALL_ALLOWED_NUMBERS, default=list(current.get(EXTERNAL_CALL_ALLOWED_NUMBERS, ()))):
                TextSelector(TextSelectorConfig(multiple=True)),
            blocked_field: blocked_selector,
            vol.Optional("outbound_caller_id", default=policy.outbound_caller_id): TextSelector(),
            vol.Optional("outbound_caller_name", default=policy.outbound_caller_name): TextSelector(),
            vol.Required(CONF_PHONE_AUTO_ANSWER, default=bool(current.get(CONF_PHONE_AUTO_ANSWER, False))): BooleanSelector(),
        })
        from .physical_phone import (
            account_physical_bindings, account_physical_bindings_form_rows,
            account_physical_bindings_selector,
        )
        current_bindings = account_physical_bindings(
            self._get_entry(), str(current.get(CONF_PHONE_ENDPOINT_ID) or ""))
        self._initial_desk_bindings = list(current_bindings)
        options = self._physical_binding_options
        if self._binding_labels is None:
            self._binding_labels = {}
            self._esp_binding_choices = {}
        self._initial_esp_binding = None
        # The nested desk phone wizard uses this schema without the account editor's inventory.
        if options is not None and entry.data.get(CONF_ESPHOME_ENROLLMENTS):
            from .esphome_binding import esp_binding_options

            # Keep the choices shown to this editor separate from later inventory changes.
            current_account = self._get_reconfigure_subentry() if self._reconfigure else None
            coordinator = getattr(runtime, "phone_provisioning", None)
            if coordinator is not None:
                await coordinator.async_read_lines()
            phones = esp_binding_options(self.hass, entry, current_account, translated.get(
                f"component.{DOMAIN}.selector.physical_phone_accounts.options.handset_full",
                "{name}, lines in use: {used} of {total}"))
            options = list(options)
            for device_id, label, selected, owner in phones:
                if self._esp_binding_choices.setdefault(device_id, owner) != owner and not selected:
                    continue
                row = {"phone_id": device_id, "slot": MANAGED_ACCOUNT_ID}
                value = account_physical_bindings_form_rows([row])[0]["binding"]
                options.append({"value": value, "label": f"{label} (ESPHome)"})
                if selected:
                    self._initial_esp_binding = device_id
                    current_bindings.append(row)
        bindings = account_physical_bindings_selector(
            entry, options=options, reserved_labels=self._binding_labels,
            show_transport=bool(self._physical_binding_options) or not options)
        fields[vol.Optional("physical_bindings", default=bindings.display_rows(current_bindings))] = bindings
        provider = getattr(getattr(runtime, "ha_bindings", None), "companion", None)
        self._companion_options = provider.form_devices() if provider is not None else {}
        # An empty list shows the native field description without a dead Add button.
        selected = current.get("companion_receivers", {})
        fields[vol.Optional("companion_receivers", default=[
            device for device, (_, user_id) in self._companion_options.items()
            if selected.get(device) == user_id])] = SelectSelector({
                "options": [{"value": key, "label": name} for key, (name, _) in self._companion_options.items()],
                "multiple": True, "mode": "dropdown" if self._companion_options else "list"})
        voicemail = current.get("voicemail", {})
        self._initial_mailbox = _mailbox_snapshot(current)
        fields[vol.Optional("voicemail_enabled", default=bool(voicemail.get("enabled")))] = BooleanSelector()
        self._delivery_fields(fields, voicemail, translated)
        fields[vol.Optional(CONF_VOICEMAIL_TRANSCRIPTION_ENABLED, default=bool(
            voicemail.get("transcription_enabled")
        ))] = BooleanSelector()
        add_mailbox_fields(fields, voicemail)
        self._favorite_fields(fields, current)
        sections = _ACCOUNT_WITH_QUICK_CONTACTS if self._initial_quick is not None else ACCOUNT_FORM_SECTIONS
        # Redisplay form values, never treat a rejected submission as persisted
        # state for credential, ownership, binding or mailbox revision checks.
        schema = vol.Schema(fields)
        if self._submitted is not None and draft is None:
            # A category field needs its section, so its default already carries the submitted value.
            schema = self.add_suggested_values_to_schema(
                schema, {key: value for key, value in self._submitted.items() if not key.endswith("_route")})
        return SectionedSchema(schema, sections,
            errors=errors, opened=() if self._reconfigure else ("quick_contacts",), error_key="phone_policy_invalid")

    def _favorite_fields(self, fields, current):
        """Offer the account's own list, already filled in while the account is created."""
        self._initial_quick = None
        runtime = getattr(self._get_entry(), "runtime_data", None)
        directory = getattr(runtime, "directory", None)
        if (getattr(getattr(runtime, "contacts", None), "quick", None) is None or directory is None
                or directory.closed or self._reconfigure and not current.get("enabled", True)):
            return
        from .physical_phone import readable_form_choices
        from .quick_contacts import favorites_form

        catalog, view = favorites_form(self.hass, self._get_reconfigure_subentry().subentry_id
                                       if self._reconfigure else "")
        if not catalog and not view["custom"]:
            return
        if self._quick_labels is None:
            self._quick_labels = {}
        # HA truncates the right edge on small screens. Keep the chosen
        # number visible even when two rows belong to the same person.
        options = ({"value": key, "label": " · ".join(filter(None, (item["label"], item["name"])))}
                   for key, item in catalog.items())
        by_label = readable_form_choices(options, self._quick_labels)
        labels = {key: label for label, key in by_label.items()}
        rows = [{"target": labels[r["key"]]} for r in view["items"]]
        self._initial_quick = (view["revision"], rows, by_label)
        fields[vol.Optional("quick_order", default=rows)] = ObjectSelector({
            "multiple": True, "label_field": "target", "translation_key": "quick_contact",
            "read_only": not by_label, "fields": {"target": {"required": True,
                "selector": SelectSelector({"options": list(by_label), "custom_value": True, "mode": "dropdown"})}}
        })
        if view["custom"]:
            fields[vol.Optional("quick_reset", default=False)] = BooleanSelector()

    def _submitted_favorites(self, user_input, errors):
        """Read the edited list. An untouched one saves nothing and keeps following the default."""
        if not self._initial_quick:
            return None
        revision, original, by_label = self._initial_quick
        values = user_input.get("quick_contacts", user_input)
        if values.get("quick_reset"):
            return revision, "reset", []
        rows = values.get("quick_order", original)
        if rows == original:
            return None
        keys = [by_label.get(row["target"]) for row in rows
                if isinstance(row, dict) and isinstance(row.get("target"), str)]
        if len(keys) != len(rows) or not all(isinstance(k, str) for k in keys) or len(set(keys)) != len(keys):
            errors["quick_order"] = errors["quick_contacts"] = "quick_invalid"
            return None
        return revision, "replace", keys

    async def _review_favorites(self):
        """The list changed elsewhere meanwhile. Show it again and keep every other field."""
        for name in ("quick_order", "quick_reset"):
            (self._submitted or {}).pop(name, None)
        errors = {"quick_order": "quick_changed", "quick_contacts": "quick_changed"}
        return self._account_form(step_id="sip_account", data_schema=await self._common_schema(errors), errors=errors)

    def _validate_aliases(
        self,
        *,
        name: str,
        extension: str,
        username: str,
        ring_group: str,
        conference_group: str,
        voicemail: Mapping[str, Any],
    ) -> bool:
        current_id = (
            self._get_reconfigure_subentry().subentry_id
            if self._reconfigure
            else ""
        )
        entry = self._get_entry()
        existing = _entry_route_mappings(entry, entry.data, exclude_subentry_id=current_id)
        conflict = conflicting_route(
            candidate_routes=(extension,) if username else (name, extension),
            candidate_username=username,
            candidate_mailbox_routes=mailbox_route_aliases({
                **self._current_data(), "name": name, "extension": extension, "username": username,
                "voicemail": voicemail,
            }, FeatureCodes.from_data(entry.data)),
            candidate_groups=_group_route_values(
                ring_group,
                conference_group,
            ),
            existing=existing,
        )
        if conflict is None:
            return True
        if conflict in (username, extension):
            occupied = RouteOccupancy(existing)
            self._conflicting_owner = occupied.route_conflict(conflict) or ""
            self._conflicting_field = CONF_PHONE_USERNAME if conflict == username else CONF_PHONE_EXTENSION
        return False

    async def async_normalized_account(self, user_input):
        """Apply private mailbox edits to the same draft used by both account editors."""
        data, errors = self._normalized_common(user_input, kind=EndpointKind.SIP_ACCOUNT)
        if not errors:
            values = flatten_form_sections(user_input, _ACCOUNT_WITH_QUICK_CONTACTS)
            await async_apply_mailbox_fields(self.hass, values, data.get("voicemail", {}), errors)
            if self._reconfigure and (self._account_credentials_changed() or
                    self._initial_mailbox != _mailbox_snapshot(self._current_data())):
                return data, {"base": "account_changed"}
        return data, errors

    def _normalized_common(
        self,
        user_input: Mapping[str, Any],
        *,
        kind: EndpointKind,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        errors: dict[str, str] = {}
        try:
            user_input = flatten_form_sections(user_input, _ACCOUNT_WITH_QUICK_CONTACTS)
        except ValueError as error:
            errors[str(error)] = "phone_policy_invalid"
            user_input = {key: value for key, value in user_input.items() if key not in _ACCOUNT_WITH_QUICK_CONTACTS}
        from ...pbx.account.membership import membership_names, normalize_phone_queues
        from ...pbx.account.phone_policy import PhonePolicy
        from .account_references import canonical_ha_destination
        from .account_references import resolve_public_phone
        current = self._current_data()
        values = {**current, **user_input}
        def group_value(field: str) -> str:
            try:
                return ", ".join(membership_names("ring_group", values.get(field)))
            except ValueError:
                errors[field] = "phone_groups_invalid"
                return ""

        ring_group = group_value(CONF_PHONE_RING_GROUP)
        try:
            queues = list(normalize_phone_queues(values.get(CONF_PHONE_QUEUES)))
        except ValueError:
            errors[CONF_PHONE_QUEUES] = "phone_groups_invalid"
            queues = []
        conference_group = group_value(CONF_PHONE_CONFERENCE_GROUP)
        membership_values = {CONF_PHONE_RING_GROUP: ring_group, CONF_PHONE_QUEUES: queues,
                             CONF_PHONE_CONFERENCE_GROUP: conference_group}
        from .group_records import conference_membership_text, resolve_membership_references
        for field, value in tuple(membership_values.items()):
            try:
                membership_values[field] = resolve_membership_references(self._get_entry(), field, value)
            except ValueError:
                errors[field] = "phone_groups_invalid"
        ring_group = membership_values[CONF_PHONE_RING_GROUP]
        queues = list(membership_values[CONF_PHONE_QUEUES])
        conference_group = conference_membership_text(current.get(CONF_PHONE_CONFERENCE_GROUP, ""),
            membership_names("conference_group", membership_values[CONF_PHONE_CONFERENCE_GROUP]))
        unavailable = persisted_phone_policy(current).unavailable
        previous_offline_target = unavailable.target if unavailable is not None else ""
        offline_target = str(user_input.get(CONF_PHONE_OFFLINE_FORWARD_TARGET, previous_offline_target) or "").strip()
        voicemail = account_mailbox_settings(self.hass, current, user_input, errors)
        if not self._reconfigure and not voicemail.get("enabled"):
            # Declining the new mailbox also declines its suggested greeting.
            voicemail.pop("greeting_text", None)
        self._requested_sender = self._delivery_request(user_input, voicemail, errors)
        name = str(values.get(CONF_PHONE_NAME) or "").strip()
        extension = str(values.get(CONF_PHONE_EXTENSION) or "").strip()
        username = ""
        password = ""
        if kind is EndpointKind.SIP_ACCOUNT:
            username = str(values.get(CONF_PHONE_USERNAME) or "").strip()
            if not username:
                username = extension if self._pending_contact and extension else name
            try:
                username = normalize_username(username)
            except ValueError:
                errors[CONF_PHONE_USERNAME] = "phone_username_invalid"
            password = str(values.get(CONF_PHONE_PASSWORD) or "")
            if not password and self._reconfigure:
                password = str(current.get(CONF_PHONE_PASSWORD) or "")
            if not password:
                errors[CONF_PHONE_PASSWORD] = "phone_password_required"
            elif password != str(current.get(CONF_PHONE_PASSWORD) or "") and (
                    len(password) < 8 or password.casefold() in {username.casefold(), extension.casefold(), name.casefold()}):
                # Saved passwords keep working. Only a new one has to resist guessing.
                errors[CONF_PHONE_PASSWORD] = "phone_password_weak"
        if not name:
            errors[CONF_PHONE_NAME] = "phone_name_required"
        if (
            kind is EndpointKind.SIP_ACCOUNT
            and str(user_input.get(CONF_PHONE_OFFLINE_POLICY))
            == OfflinePolicy.FORWARD.value
            and not offline_target
        ):
            errors[CONF_PHONE_OFFLINE_FORWARD_TARGET] = "phone_forward_target_required"
        self._conflicting_field = self._conflicting_owner = ""
        if not self._validate_aliases(
            name=name,
            extension=extension,
            username=username,
            ring_group=ring_group,
            conference_group=conference_group,
            voicemail=voicemail,
        ):
            errors["base"] = "phone_alias_conflict"
            if self._conflicting_field == CONF_PHONE_USERNAME and not str(values.get(CONF_PHONE_USERNAME) or "").strip():
                self._conflicting_field = CONF_PHONE_EXTENSION if self._pending_contact and extension else CONF_PHONE_NAME
        endpoint_id = str(current.get(CONF_PHONE_ENDPOINT_ID) or "")
        if not self._reconfigure and not errors:
            self._account_draft = draft_phone_subentry(
                {CONF_PHONE_KIND: kind.value, CONF_PHONE_NAME: name, CONF_PHONE_USERNAME: username}, previous=self._account_draft, title=name)
            endpoint_id = phone_endpoint_id(self._account_draft)
        data = {
            **without_codec_preferences(current),
            **({"voicemail": voicemail} if voicemail else {}),
            CONF_PHONE_ENDPOINT_ID: endpoint_id,
            CONF_PHONE_KIND: kind.value,
            CONF_PHONE_NAME: name,
            CONF_PHONE_EXTENSION: extension,
            CONF_PHONE_USERNAME: username,
            'username_source': 'user',
            CONF_PHONE_PASSWORD: password,
            CONF_PHONE_ENABLED: bool(values.get(CONF_PHONE_ENABLED, True)),
            CONF_PHONE_DND: bool(values.get(CONF_PHONE_DND, False)),
            **membership_values,
            CONF_PHONE_CONFERENCE_RING: bool(
                values.get(CONF_PHONE_CONFERENCE_RING, False) and (
                    membership_values[CONF_PHONE_CONFERENCE_GROUP]
                    or (current.get(CONF_PHONE_CONFERENCE_RING) and not membership_names('ring_group', current.get(CONF_PHONE_CONFERENCE_GROUP)))
                )
            ),
            CONF_PHONE_VIDEO_ENABLED: bool(
                values.get(CONF_PHONE_VIDEO_ENABLED, True)
            ),
        }
        if values.get("follow_presence"):
            data["follow_presence"] = True
        else:
            data.pop("follow_presence", None)
        # HA omits an optional entity when its suggested value is cleared.
        # An untouched suggestion must not restore a renamed or removed person.
        if ("person" in user_input or CONF_PHONE_NAME in user_input) and (
                user_input.get("person") != self._initial_person):
            try:
                person = self._validate_person(user_input.get("person"), current=current.get("person"))
            except ValueError:
                errors["person"] = "invalid_account_person"
            else:
                if person:
                    data["person"] = person
                else:
                    data.pop("person", None)
        if "companion_receivers" in user_input and (self._companion_options or user_input["companion_receivers"] != []):
            runtime = getattr(self._get_entry(), "runtime_data", None)
            provider = getattr(getattr(runtime, "ha_bindings", None), "companion", None)
            known = provider.form_devices() if provider is not None else {}
            devices = user_input["companion_receivers"]
            if (not self._companion_options or not isinstance(devices, list)
                    or any(not isinstance(key, str) or key not in known
                           or known[key] != self._companion_options.get(key) for key in devices)):
                errors["companion_receivers"] = "phone_policy_invalid"
            else:
                selected = {key: uid for key, uid in current.get("companion_receivers", {}).items()
                            if key not in self._companion_options}
                selected.update({key: known[key][1] for key in devices})
                if selected:
                    data["companion_receivers"] = selected
                else:
                    data.pop("companion_receivers", None)
        # Reconfiguring a name/account must preserve separately edited policies.
        existing_policy = persisted_phone_policy(current)
        policy_data = dict(current.get(CONF_PHONE_POLICY) or existing_policy.as_data())
        for field in ("outbound_caller_id", "outbound_caller_name"):
            if field in user_input and (user_input[field] or field in policy_data):
                policy_data[field] = user_input[field]
        if kind is EndpointKind.SIP_ACCOUNT:
            if CONF_PHONE_OFFLINE_POLICY in user_input:
                if user_input[CONF_PHONE_OFFLINE_POLICY] == OfflinePolicy.FORWARD.value:
                    policy_data["unavailable"] = {
                        "kind": "contact",
                        "target": offline_target,
                    }
                else:
                    policy_data.pop("unavailable", None)
            runtime = getattr(self._get_entry(), 'runtime_data', None)

            from .form_fields import phone_route_destination, phone_route_value
            from .route_choices import ACCOUNT_RULES
            user_input = dict(user_input)
            saved_policy = existing_policy
            for field, slot in ACCOUNT_RULES:
                key = field + "_route"
                if key not in user_input:
                    continue
                try:
                    value = user_input[key]
                    if not value.strip():
                        errors[key] = "phone_forward_target_required"
                        continue
                    if value == self._route_defaults.get(key):
                        continue
                    if value == phone_route_value(getattr(saved_policy, slot), (endpoint_id, username)):
                        continue
                    selected = phone_route_destination(value, endpoint_id or username)
                except (TypeError, ValueError, AttributeError):
                    errors[key] = "phone_policy_invalid"
                    continue
                user_input[field + "_action"] = ("none" if selected is None else
                    "forward" if selected.kind == "contact" else selected.kind.value)
                user_input[field + "_to"] = selected.target if selected is not None else ""

            def selected_target(value, field):
                selected = canonical_ha_destination(self.hass, str(value or '').strip())
                from homeassistant.exceptions import ServiceValidationError
                try:
                    endpoint = resolve_public_phone(runtime.endpoints, selected, directory=runtime.directory) if runtime is not None and selected else None
                except ServiceValidationError:
                    errors[field] = 'phone_alias_conflict'
                    return ''
                return endpoint.endpoint_id if endpoint is not None else selected

            def destination(field, selected_action):
                if selected_action == 'none':
                    return None
                if selected_action == 'hangup':
                    return {'kind': 'hangup'}
                if selected_action == "mobile":
                    from .linked_numbers import linked_numbers
                    number_id = user_input.get(field + "_to", "")
                    account_ref = self.context.get("subentry_id", "") if self._reconfigure else ""
                    if number_id not in linked_numbers(self._get_entry(), runtime, account_ref):
                        errors[field + "_route"] = "phone_mobile_missing"
                        return None
                    return {"kind": "mobile", "target": number_id}
                selected = selected_target(user_input.get(field + '_to', ''), field + '_to')
                if not selected:
                    errors.setdefault(field + '_to', 'phone_forward_target_required')
                    return None
                if selected_action == 'forward' and selected.casefold() in {username.casefold(), endpoint_id.casefold()}:
                    errors[field + '_to'] = 'phone_forward_loop'
                if selected_action == 'voicemail':
                    from .mailbox_config import mailbox_settings
                    enabled = bool(voicemail.get('enabled')) if selected.casefold() in {username.casefold(), endpoint_id.casefold()} else (
                        bool(mailbox_settings(self.hass, selected).get('enabled')) if runtime is not None else False)
                    if not enabled:
                        errors[field + '_to'] = 'phone_mailbox_required'
                return {'kind': 'voicemail' if selected_action == 'voicemail' else 'contact', 'target': selected}

            for field, slot in ACCOUNT_RULES:
                if field + '_action' in user_input or field + '_to' in user_input:
                    selected = destination(field, user_input.get(
                        field + '_action', 'none' if field == 'no_answer' else 'forward'))
                    if selected is None:
                        policy_data.pop(slot, None)
                    else:
                        policy_data[slot] = selected
            if user_input.get('inherit_ringing_timeout') is True:
                policy_data.pop('ringing_timeout', None)
            elif 'ringing_timeout' in user_input:
                from ...pbx.plan.ringing_policy import validate_ringing_timeout
                try:
                    policy_data['ringing_timeout'] = validate_ringing_timeout(user_input['ringing_timeout'])
                except ValueError:
                    errors['ringing_timeout'] = 'phone_policy_invalid'
            for field, _slot in ACCOUNT_RULES:
                if field + "_route" in user_input and field + "_to" in errors:
                    errors[field + "_route"] = errors.pop(field + "_to")
            try:
                PhonePolicy.from_data(policy_data)
            except (ValueError, TypeError):
                errors['base'] = 'phone_policy_invalid'
            data.pop(CONF_PHONE_OFFLINE_POLICY, None)
            data.pop(CONF_PHONE_OFFLINE_FORWARD_TARGET, None)
        data[CONF_PHONE_AUTO_ANSWER] = bool(values.get(CONF_PHONE_AUTO_ANSWER, False))
        data[CONF_PHONE_POLICY] = policy_data
        data.pop("allow_external_calls", None)
        if self._external_call_access_initial is None:
            from ...pbx.plan.trunk_policy import external_call_denied

            self._external_call_access_initial = not bool(external_call_denied(
                self._get_entry().data, str(current.get(CONF_PHONE_ENDPOINT_ID) or "")))
        if EXTERNAL_CALL_ALLOWED_NUMBERS in user_input:
            try:
                numbers = validate_external_numbers(user_input[EXTERNAL_CALL_ALLOWED_NUMBERS])
            except ValueError:
                errors[EXTERNAL_CALL_ALLOWED_NUMBERS] = "invalid_external_number"
            else:
                if numbers:
                    data[EXTERNAL_CALL_ALLOWED_NUMBERS] = list(numbers)
                else:
                    data.pop(EXTERNAL_CALL_ALLOWED_NUMBERS, None)
        if "allow_external_calls" in user_input:
            allowed = user_input["allow_external_calls"]
            if type(allowed) is not bool:
                errors["allow_external_calls"] = "phone_policy_invalid"
            else:
                self._allow_external_calls = (allowed if allowed != self._external_call_access_initial else None)
        if not self._reconfigure and not errors:
            self._account_draft = draft_phone_subentry(data, previous=self._account_draft, title=name)
        self._new_favorites = self._submitted_favorites(user_input, errors)
        for name, owned in _ACCOUNT_WITH_QUICK_CONTACTS.items():
            specific = next((errors[key] for key in owned if key in errors), None)
            if specific is not None:
                errors.setdefault(name, specific)
        return data, errors

    async def _finish(self, data: dict[str, Any], *, remove_mailbox: bool = False, physical_bindings=None):
        data.pop("allow_external_calls", None)
        from ...pbx.account.membership import GROUP_MEMBERSHIP_VERSION
        from .group_updates import apply_membership_updates

        def apply_memberships(identity):
            if self._get_entry().data.get(GROUP_MEMBERSHIP_VERSION) == 1:
                fields = {field: data[field] for field in ("ring_group", "queues", "conference_group") if field in data}
                if fields:
                    apply_membership_updates(self.hass, self._get_entry(), {identity: fields}, allow_create=False)
                data.pop("ring_group", None)
                data.pop("queues", None)

        from .physical_phone_validation import async_prepare_account_bindings, physical_binding_snapshot
        from .physical_phone import (
            account_physical_bindings, account_physical_bindings_from_form, apply_account_bindings,
            physical_phone_subentries,
        )
        from homeassistant.exceptions import ServiceValidationError
        prepared = ()
        line_snapshot = {}
        selected_esp = self._initial_esp_binding
        row = self._get_reconfigure_subentry() if self._reconfigure else None
        # HA mutates the subentry in place. Snapshot the SIP identity and
        # device assignment before yielding for the catalog or native API.
        prior = dict(row.data) if row is not None else None

        def account_changed():
            return (row is not None and
                    (self._get_entry().subentries.get(row.subentry_id) is not row or row.data != prior))

        if physical_bindings is not None:
            try:
                rows = account_physical_bindings_from_form(physical_bindings)
                devices = [row["phone_id"] for row in rows if row["slot"] == MANAGED_ACCOUNT_ID]
                if len(devices) > 1:
                    raise ValueError("esphome_binding_multiple")
                if devices and devices[0] not in (self._esp_binding_choices or {}):
                    raise ValueError("esphome_binding_invalid")
                selected_esp = devices[0] if devices else None
                if self._reconfigure and selected_esp != self._initial_esp_binding:
                    if self._initial_esp_binding != bound_handset(data):
                        raise ValueError("esphome_binding_invalid")
                    if data[CONF_PHONE_USERNAME] != data[CONF_PHONE_ENDPOINT_ID]:
                        raise ValueError("esphome_binding_rename")
                desk_rows = [row for row in rows if row["slot"] != MANAGED_ACCOUNT_ID]
                # Another editor may have changed the desk phone while this
                # editor was only choosing an ESP. Keep the current lines.
                desks = account_physical_bindings(self._get_entry(), data[CONF_PHONE_ENDPOINT_ID])
                if self._reconfigure and desk_rows == self._initial_desk_bindings:
                    desk_rows = desks
                elif self._reconfigure and desks != self._initial_desk_bindings and desk_rows != desks:
                    raise ValueError("invalid_phone_configuration")
                if desk_rows != desks:
                    line_snapshot = {row.subentry_id: physical_binding_snapshot(row)
                                     for row in physical_phone_subentries(self._get_entry())}
                prepared = await async_prepare_account_bindings(self.hass, self._get_entry(),
                    data[CONF_PHONE_ENDPOINT_ID], desk_rows, account_data=data)
                if desk_rows == desks:
                    prepared = ()
                if selected_esp and selected_esp != self._initial_esp_binding:
                    owner = self._get_entry().runtime_data.phone_provisioning
                    if owner is None:
                        raise ValueError("esphome_binding_invalid")
                    await owner.async_read_lines(selected_esp)
                    if account_changed():
                        return self.async_abort(reason="account_changed")
            except (ValueError, ServiceValidationError) as error:
                return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                    errors={"base": str(error)})
        try:
            validate_phone_subentry_data(self._get_entry(), data)
        except ValueError as error:
            return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                        errors={"base": "phone_forward_loop" if str(error) == 'phone_forward_loop' else "phone_alias_conflict"})
        if self._requested_sender:
            from homeassistant.exceptions import HomeAssistantError
            from .smtp_delivery import async_ensure_recipient

            entry = self._get_entry()
            runtime = entry.runtime_data

            def changed():
                return (getattr(entry, "runtime_data", None) is not runtime or account_changed()
                        or self._linked_email() != self._mail_contact
                        or (self._pending_contact and not self._pending_contact.valid(
                            data[CONF_PHONE_USERNAME], data.get(CONF_PHONE_EXTENSION, ""))))

            async with runtime.contact_mailbox_lock:
                if changed():
                    return self.async_abort(reason="account_changed")
                try:
                    recipient = await async_ensure_recipient(self.hass, entry, self._requested_sender, self._mail_contact[1])
                except (ValueError, HomeAssistantError):
                    errors = {"voicemail_email_enabled": "phone_mail_recipient", "settings": "phone_mail_recipient"}
                    return self._account_form(step_id="sip_account", data_schema=await self._common_schema(errors),
                                              errors=errors)
                if changed():
                    return self.async_abort(reason="account_changed")
                data["voicemail"]["email_recipient"] = recipient
        current = None
        if self._reconfigure:
            if self._account_credentials_changed() or _mailbox_snapshot(row.data) != _mailbox_snapshot(prior):
                return self.async_abort(reason="account_changed")
            if remove_mailbox and self._current_data().get("voicemail", {}).get("enabled"):
                from ..runtime.entry import require_runtime_data

                try:
                    remove = require_runtime_data(self.hass).remove_mailbox
                    if remove is None:
                        raise ServiceValidationError("Mailbox removal is unavailable")
                    await remove(data[CONF_PHONE_ENDPOINT_ID])
                except ServiceValidationError:
                    return self._account_form(
                        step_id="sip_account",
                        data_schema=await self._common_schema(),
                        errors={"base": "mailbox_removal_failed"},
                    )
                data["voicemail"] = {}
                if self._account_credentials_changed() or (
                    selected_esp != self._initial_esp_binding and account_changed()
                ):
                    return self.async_abort(reason="account_changed")
            # Mailbox cleanup may yield. Recheck the current namespace at the
            # final synchronous boundary rather than committing an old draft.
            try:
                validate_phone_subentry_data(self._get_entry(), data)
            except ValueError as error:
                return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                            errors={"base": "phone_forward_loop" if str(error) == 'phone_forward_loop' else "phone_alias_conflict"})
            current = self._get_reconfigure_subentry()
            # An entity rename or another editor may have changed the assignment during I/O.
            owner = linked_contact(self._get_entry(), current)
            if (owner.id if owner else "") != self._initial_owner:
                return self.async_abort(reason="account_changed")
            assigned = account_identity(self._get_entry(), current) or None
            if assigned != self._initial_person and assigned != data.get("person"):
                if data.get("person") != self._initial_person:
                    return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                                errors={"person": "invalid_account_person"})
                if assigned:
                    data["person"] = assigned
                else:
                    data.pop("person", None)
            # A second editor can attach or detach an ESP during catalog or mailbox I/O.
            if (current.data.get("device_id") != data.get("device_id")
                    or current.data.get(EXTRA_LINE) != data.get(EXTRA_LINE)):
                return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                            errors={"base": "esphome_binding_invalid"})
        # A desk proposal contains keys and the other accounts' lines as well.
        if any(self._get_entry().subentries.get(row.subentry_id) is not row
               or physical_binding_snapshot(row) != line_snapshot.get(row.subentry_id) for row, _ in prepared):
            return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                        errors={"base": "invalid_phone_configuration"})
        if (person := data.get("person")) and (current is None or person != account_identity(self._get_entry(), current)):
            try:
                self._validate_person(person)
            except ValueError:
                return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                            errors={"person": "invalid_account_person"})
        quick = self._new_favorites
        if self._reconfigure and quick is not None:
            from .quick_contacts import prepare_quick, save_quick

            try:
                ordered = prepare_quick(self.hass, current.subentry_id, *quick)
            except ValueError:
                return await self._review_favorites()
        if self._reconfigure:
            if data.get(CONF_PHONE_USERNAME) and data[CONF_PHONE_USERNAME] != phone_endpoint_id(current):
                from .sip_account_identity import async_migrate_account_identities

                if quick is not None:
                    quick_version = self._get_entry().runtime_data.contacts.quick.revision(current.subentry_id)
                new_person = data.get("person", "")
                owner_person = self._get_entry().runtime_data.contacts.person_for(owner.id) if owner else ""
                if owner and (not current.data.get("person") or new_person != assigned):
                    data.pop("person", None)

                def check_identity():
                    entry = self._get_entry()
                    if (linked_contact(entry, current) is not owner or
                            account_identity(entry, current) != (assigned or "") or
                            (owner and entry.runtime_data.contacts.person_for(owner.id) != owner_person)):
                        raise ValueError("account_changed")

                try:
                    await async_migrate_account_identities(self.hass, self._get_entry(),
                        account_updates={current.subentry_id: data}, physical_bindings=prepared, check_identity=check_identity)
                except ValueError as err:
                    if str(err) == "account_changed":
                        return self.async_abort(reason="account_changed")
                    return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                                errors={"base": "phone_alias_conflict"})
                if owner and new_person != (assigned or ""):
                    store = self._get_entry().runtime_data.contacts
                    if linked_contact(self._get_entry(), current) is not owner or store.person_for(owner.id) != owner_person:
                        return self.async_abort(reason="account_changed")
                    store.upsert_manual([owner], person=new_person, resolve_assignments=True)
                if quick is not None:
                    if self._get_entry().runtime_data.contacts.quick.revision(current.subentry_id) != quick_version:
                        return self.async_abort(reason="account_changed")
                    save_quick(self.hass, current.subentry_id, ordered)
                self._permission_record_id = current.subentry_id
                self.hass.config_entries.async_schedule_reload(self._get_entry().entry_id)
                return self.async_abort(reason="reconfigure_successful")
        esp_change = None
        if selected_esp != self._initial_esp_binding:
            from .esphome_binding import prepare_esp_binding

            try:
                esp_change = prepare_esp_binding(self.hass, self._get_entry(), current, selected_esp, data,
                    hardware_identity=self._esp_binding_choices[selected_esp] if selected_esp else None)
            except ValueError as error:
                reason = "esphome_binding_full" if str(error) == "esphome_binding_full" else "esphome_binding_invalid"
                return self._account_form(step_id="sip_account", data_schema=await self._common_schema(),
                                            errors={"base": reason})
        elif current is not None and current.data.get("managed_esphome") and current.data.get("username_source"):
            # An unrelated edit must not pin a login that follows the ESPHome name.
            data["username_source"] = current.data["username_source"]
        if self._pending_contact and not self._pending_contact.valid(
            data[CONF_PHONE_USERNAME], data.get(CONF_PHONE_EXTENSION, ""),
        ):
            return self.async_abort(reason="account_changed")
        apply_memberships(data[CONF_PHONE_ENDPOINT_ID])
        if self._reconfigure:
            route_account_identity(self._get_entry(), current, data)
            result = self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                data=phone_subentry_storage_data(self._get_reconfigure_subentry(), data),
                title=str(data[CONF_PHONE_NAME]),
                reason="reconfigure_successful",
            )
            if esp_change is not None:
                esp_change.apply()
            apply_account_bindings(self.hass, self._get_entry(), prepared)
            if quick is not None:
                save_quick(self.hass, current.subentry_id, ordered)
            self._permission_record_id = self._get_reconfigure_subentry().subentry_id
            return result
        apply_account_bindings(self.hass, self._get_entry(), prepared)
        # The provisioner sees a new ESP binding only once HA admits the subentry.
        # Physical bindings refer to the canonical username, never a draft ID.
        if self._pending_contact:
            self._new_person = data.pop("person", "")
        draft = draft_phone_subentry(data, previous=self._account_draft, title=str(data[CONF_PHONE_NAME]))
        if data.get(CONF_PHONE_ENABLED, True):
            from .registration_policy import async_enable_registrar_for_new_account
            async_enable_registrar_for_new_account(self.hass, self._get_entry())
        self._permission_existing_ids = frozenset(self._get_entry().subentries)
        self._permission_unique_id = draft.unique_id
        return self.async_create_entry(title=draft.title, data=draft.data, unique_id=draft.unique_id)

    @callback
    def async_remove(self) -> None:
        """Apply permission and favorites only after HA has admitted the native account record."""
        allowed, self._allow_external_calls = self._allow_external_calls, None
        try:
            if allowed is None and self._pending_contact is None and self._new_favorites is None:
                return
            entry = self.hass.config_entries.async_get_entry(self.handler[0])
            if entry is None:
                return
            if self._permission_record_id is not None:
                row = entry.subentries.get(self._permission_record_id)
            elif self._permission_unique_id is not None:
                row = next((value for value in entry.subentries.values()
                            if value.unique_id == self._permission_unique_id
                            and value.subentry_id not in (self._permission_existing_ids or ())), None)
            else:
                return
            if row is not None and row.subentry_type == "phone":
                if self._pending_contact:
                    self._pending_contact.attach(row.subentry_id, self._new_person)
                    self._pending_contact = None
                self.save_new_favorites(row)
                if allowed is None:
                    return
                from .account_policy import async_update_external_call_access

                async_update_external_call_access(self.hass, entry, phone_endpoint_id(row), allowed)
        finally:
            super().async_remove()

    @callback
    def save_new_favorites(self, account) -> None:
        """Give a new account the list chosen in its form."""
        selected, self._new_favorites = self._new_favorites, None
        if self._reconfigure or selected is None:
            return
        from .quick_contacts import arranged, favorites_form, save_quick

        # A destination created while the form was open is listed like any other new one.
        catalog, _ = favorites_form(self.hass, "")
        offered = set(self._initial_quick[2].values())
        save_quick(self.hass, account.subentry_id, arranged(
            [key for key in selected[2] if key in catalog], {key: row for key, row in catalog.items() if key in offered}))

    def _account_credentials_changed(self) -> bool:
        """Check the selected account again after catalog or device operations."""
        if not self._reconfigure or not (subentry_id := self.context.get("subentry_id")):
            return False
        row = self._get_entry().subentries.get(subentry_id)
        if (row is None or row.subentry_type != PHONE_SUBENTRY_TYPE
                or row.data.get(CONF_PHONE_KIND) != EndpointKind.SIP_ACCOUNT.value):
            return True
        password = str(row.data.get(CONF_PHONE_PASSWORD) or "")
        if self._initial_password is None:
            self._initial_password = password
        return password != self._initial_password

    def _account_form(self, **kwargs):
        from urllib.parse import urlencode

        if self._account_credentials_changed():
            return self.async_abort(reason="account_changed")
        query = {"entry_id": self._get_entry().entry_id}
        if self._reconfigure and self.context.get("subentry_id"):
            query.update(account=self.context["subentry_id"], mobile="1")
        errors = kwargs.get("errors", {})
        placeholders = {}
        if errors.get("base") == "phone_alias_conflict" and self._conflicting_owner:
            errors.setdefault(self._conflicting_field, f"phone_{self._conflicting_field}_taken")
            placeholders["phone"] = self._conflicting_owner
        return self.async_show_form(**kwargs, description_placeholders={
            **placeholders,
            "contacts_url": "/voip-stack-contacts?" + urlencode(query),
            "voicemail_contacts_url": "/voip-stack-contacts?" + urlencode(
                {key: value for key, value in query.items() if key != "mobile"}),
            "voicemail_delivery": self._mail_description,
            "shared_identity": self._sharing_note,
        })

    async def async_step_user(self, user_input=None):
        """Every managed phone is one ordinary SIP account."""
        self._kind = EndpointKind.SIP_ACCOUNT
        if user_input and isinstance(user_input.get("contact_draft"), PendingAccountContact):
            self._pending_contact = user_input["contact_draft"]
            user_input = None
        return await self.async_step_sip_account(user_input)

    async def async_step_sip_account(self, user_input=None):
        """Configure one standard SIP registrar account."""
        from .physical_phone import async_account_physical_binding_options
        if self._account_credentials_changed():
            return self.async_abort(reason="account_changed")
        self._physical_binding_options = await async_account_physical_binding_options(
            self.hass, self._get_entry(), str(self._current_data().get(CONF_PHONE_ENDPOINT_ID) or ""))
        if self._account_credentials_changed():
            return self.async_abort(reason="account_changed")
        self._submitted = None
        if user_input is not None:
            if (self._reconfigure and self._initial_mailbox is not None
                    and self._initial_mailbox != _mailbox_snapshot(self._current_data())):
                return self.async_abort(reason="account_changed")
            try:
                submitted = flatten_form_sections(user_input, _ACCOUNT_WITH_QUICK_CONTACTS)
                submitted.pop("voicemail_pin", None)
                self._submitted = submitted
            except ValueError:
                # The normalizer reports malformed sections below.
                pass
            data, errors = await self.async_normalized_account(user_input)
            if errors.get("base") == "account_changed":
                return self.async_abort(reason="account_changed")
            if not errors:
                return await self._finish(data, remove_mailbox=data.get("voicemail", {}).get("enabled") is False,
                    physical_bindings=user_input.get("physical_bindings"))
            return self._account_form(
                step_id="sip_account",
                data_schema=await self._common_schema(errors),
                errors=errors,
            )
        return self._account_form(
            step_id="sip_account",
            data_schema=await self._common_schema(),
        )

    async def async_step_reconfigure(self, user_input=None):
        """Keep endpoint identity and kind stable while editing settings."""
        self._reconfigure = True
        self._kind = EndpointKind.SIP_ACCOUNT
        return await self.async_step_sip_account(user_input)
