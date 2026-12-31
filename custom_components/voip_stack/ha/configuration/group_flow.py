# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native group editors use one ordered list of canonical destinations."""

import voluptuous as vol
from homeassistant.config_entries import ConfigSubentryFlow
from homeassistant.data_entry_flow import Required as visible_required
from homeassistant.helpers.selector import (
    BooleanSelector, EntitySelector, MediaSelector, NumberSelector, ObjectSelector, SelectSelector, TextSelector,
)

from .group_records import InvalidGroupExtension
from .device_selection import selection_device_picker, selection_device_refs
from .group_config import (
    INITIAL_RING_STEP_TIMEOUT, group_members, normalize_group_data, validate_group_namespace,
)
from .group_memberships import iter_phone_memberships
from .form_fields import SectionedSchema, flatten_form_sections
from .queue_config import prompt_rows, stored_prompts
from ...apps.queue.policy import QUEUE_CRITERIA, QUEUE_DURATION_LIMITS, QUEUE_EXCLUSIONS, QUEUE_PROMPTS

GROUP_FORM_SECTIONS = {
    "presentation": {"caller_label", "caller_label_position", "ringtone_id"},
    "settings": {"extension", "keep_empty"},
    "ringing": {"strategy", "inherit_ringing_timeout", "overall_timeout", "ring_timeout", "step_timeout",
                "retry_delay", "no_agent_wait", "wrap_up", "auto_pause_after", "escalate_after", "skip_empty_levels"},
    "capacity": {"max_waiting", "max_wait", "join_when", "stay_when", "join_wait", "join_exclude", "stay_exclude"},
    "fallbacks": {"fallback", "fallback_full", "fallback_timeout", "fallback_no_agents",
                  "fallback_disabled", "fallback_removed", "fallback_join_empty", "exit_key", "fallback_key"},
    "hold_audio": {"hold_media", "clear_hold_media", "waiting_tone", "announcement_tts", "announcement_language",
                   "announcements", "announcement_interval"},
}


FALLBACK_FIELDS = GROUP_FORM_SECTIONS["fallbacks"] - {"exit_key"}


class MemberInputError(ValueError):
    """Report one invalid row without exposing an internal destination ID."""

    def __init__(self, key, row, first=None):
        super().__init__(key)
        self.key = key
        self.placeholders = {"row": str(row)}
        if first is not None:
            self.placeholders["first"] = str(first)


def fallback_choices(options, values):
    """Custom-value selectors show literal values. Map their labels for this form only."""
    reserved = {values.get(key) for key in FALLBACK_FIELDS} | {item["value"] for item in options}
    choices = {}
    for item in options:
        value, name = item["value"], item["label"]
        display = name if name == value or value.startswith("voicemail.") else f"{name} ({value})"
        label, suffix = display, 2
        while label in choices or (label in reserved and label != value):
            label = f"{display} ({suffix})"
            suffix += 1
        choices[label] = value
    return choices


def destination_options(hass, entry):
    """Take one public directory snapshot for readable destination selectors."""
    from ..contacts.projection import quick_destination, starred_file_numbers
    from .quick_contacts import list_filter
    runtime = getattr(entry, "runtime_data", None)
    directory = getattr(runtime, "directory", None)
    options = {}
    for endpoint in getattr(getattr(runtime, "endpoints", None), "endpoints", ()):
        if endpoint.username:
            options.setdefault(endpoint.username, endpoint.name)
    if directory is None:
        return [{"value": value, "label": label} for value, label in options.items()]
    offered = list_filter(runtime)
    for row in directory.snapshot():
        if not row.enabled or not offered(row.id, row.metadata) or not row.metadata.get("directory_shared", True):
            continue
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        if endpoint is not None:
            value = endpoint.username
        else:
            value = quick_destination(row)
        if value:
            options.setdefault(value, row.display_name)
    for value, label in starred_file_numbers(directory, offered):
        options.setdefault(value, label)
    return [{"value": value, "label": label} for value, label in options.items()]


def member_rows(members, device_refs, agent_levels=()):
    devices = {identity: device for device, identity in device_refs.items()}
    levels = {item["phone"]: item["level"] for item in agent_levels}
    return [{**({"device": devices[identity]} if identity in devices else {"destination": identity}),
             **({"level": levels[identity]} if identity in levels else {})} for identity in members]


def ordered_members_selector(hass, device_refs, options, *, allow_destinations, previous=(), levels=False):
    """Keep removed members editable while offering native account devices."""
    fields = {}
    if device_refs:
        fields["device"] = {"selector": selection_device_picker(hass, device_refs)}
    missing = [value for value in previous if value not in set(device_refs.values())]
    choices = list(options) if allow_destinations else []
    present = {row["value"] for row in choices}
    from homeassistant.helpers import device_registry as dr
    devices = dr.async_get(hass)
    for value in missing:
        if value in present:
            continue
        device = devices.async_get(value.removeprefix('esphome:')) if value.startswith('esphome:') else None
        choices.append({'value': value, 'label': (device.name_by_user or device.name or value) if device is not None else value})
    if allow_destinations or choices:
        fields["destination"] = {"selector": SelectSelector({"options": choices, "custom_value": allow_destinations,
                                                              "mode": "dropdown"})}
    if levels and fields:
        fields["level"] = {"selector": NumberSelector({"min": 1, "max": 16, "step": 1, "mode": "box"})}
    return ObjectSelector({"multiple": True, "read_only": not fields,
                           "translation_key": "group_members", "fields": fields})


def selected_members(hass, entry, rows, device_refs, *, allow_destinations, previous=()):
    """Resolve selected HA devices once and retain literal public dial strings."""
    from .account_references import resolve_public_phone
    from homeassistant.exceptions import ServiceValidationError
    runtime = getattr(entry, "runtime_data", None)
    selected = []
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ValueError("Select a device or destination in each member row")
        values = [key for key in ("device", "destination") if row.get(key)]
        if len(values) != 1:
            raise MemberInputError("choose_member", index)
        if values[0] == "device":
            identity = device_refs[row["device"]]
        else:
            identity = str(row["destination"]).strip()
            if not allow_destinations and identity not in previous:
                raise ValueError("Select an existing account device")
            if allow_destinations and runtime is not None:
                try:
                    endpoint = resolve_public_phone(runtime.endpoints, identity, directory=runtime.directory)
                except ServiceValidationError as error:
                    raise ValueError("Select an unambiguous public destination") from error
                if endpoint is not None:
                    identity = endpoint.endpoint_id
        if not identity:
            raise MemberInputError("choose_member", index)
        if identity in selected:
            raise MemberInputError("duplicate_member", index, selected.index(identity) + 1)
        selected.append(identity)
    return selected


class GroupSubentryFlowHandler(ConfigSubentryFlow):
    def __init__(self):
        self._current = None
        self._kind = "ring"
        self._fallback_choices = {}

    async def async_step_reconfigure(self, user_input=None):
        self._current = self._get_reconfigure_subentry()
        self._kind = self._current.data["kind"]
        return await self.async_step_group(user_input)

    async def async_step_user(self, user_input=None):
        if user_input is not None:
            self._kind = user_input["kind"]
            return await self.async_step_group()
        return self.async_show_form(step_id="user", data_schema=vol.Schema({
            vol.Required("kind", default="ring"): SelectSelector({"options": ["ring", "queue", "conference"], "translation_key": "group_kind"})}))

    async def async_step_group(self, user_input=None):
        entry = self._get_entry()
        previous = dict(self._current.data) if self._current is not None else {}
        members = list(group_members(self.hass, entry, previous)) if previous else []
        eligible = dict(iter_phone_memberships(self.hass, entry, self._kind))
        if self._kind == "queue":
            from .account_records import phone_subentries, phone_endpoint_id
            known = {phone_endpoint_id(phone) for phone in phone_subentries(entry)} | set(members)
            eligible = {identity: names for identity, names in eligible.items() if identity in known}
        device_refs = selection_device_refs(self.hass, entry, eligible)
        options = destination_options(self.hass, entry)
        values = {**previous.get("policy", {}), **previous}
        if self._kind == "queue" and self._current is None:
            from .queue_config import new_queue_defaults
            values.update(new_queue_defaults())
        errors = {}
        placeholders = {}
        if user_input is not None:
            try:
                # The native flow may submit the sections intact. Resolve them
                # before merging saved defaults, including repeatable prompts.
                user_input = flatten_form_sections(user_input, GROUP_FORM_SECTIONS)
                for key in FALLBACK_FIELDS.intersection(user_input):
                    user_input[key] = self._fallback_choices.get(user_input[key], user_input[key])
                values.update(user_input)
                rows = user_input.get("members", member_rows(members, device_refs, values.get("agent_levels", ())))
                selected = selected_members(self.hass, entry, rows,
                    device_refs, allow_destinations=self._kind != "queue", previous=members)
                policy_fields = (("max_waiting", "max_wait", "ring_timeout", "no_agent_wait", "retry_delay", "wrap_up",
                    "fallback", "strategy", "auto_pause_after", "fallback_full", "fallback_timeout", "fallback_no_agents",
                    "fallback_disabled", "fallback_removed", "join_when", "stay_when", "join_wait", "join_exclude",
                    "stay_exclude", "fallback_join_empty", "fallback_key", "exit_key", "escalate_after", "skip_empty_levels",
                    "waiting_tone", "announcement_tts", "announcement_language", "announcement_interval") if self._kind == "queue" else
                    ("strategy", "overall_timeout", "step_timeout") if self._kind == "ring" else ())
                policy = {**previous.get("policy", {}), **{key: values[key] for key in policy_fields if key in values}}
                timeout_key = "ring_timeout" if self._kind == "queue" else "overall_timeout"
                if self._kind != "conference" and user_input.get("inherit_ringing_timeout") is True:
                    policy[timeout_key] = None
                if self._kind == "queue":
                    previous_levels = {row["phone"]: row["level"] for row in policy.get("agent_levels", ())}
                    policy["agent_levels"] = [
                        {"phone": member, "level": row.get("level", previous_levels.get(member, 1))}
                        for member, row in zip(selected, rows, strict=True)
                        if row.get("level", previous_levels.get(member, 1)) != 1
                    ]
                    if "announcements" in user_input:
                        policy["announcements"] = stored_prompts(user_input["announcements"])
                    for integer in ("max_waiting", "auto_pause_after"):
                        if integer in policy:
                            if float(policy[integer]) != int(policy[integer]):
                                raise ValueError("Queue capacity and pause threshold must be integers")
                            policy[integer] = int(policy[integer])
                    media = user_input.get("hold_media")
                    if media is not None:
                        if not isinstance(media, dict):
                            raise ValueError("Select hold audio from Media")
                        policy["hold_media"] = str(media.get("media_content_id") or "")
                    if user_input.get("clear_hold_media"):
                        policy["hold_media"] = ""
                if (self._kind == "ring" and policy.get("strategy", "parallel") == "parallel"
                        and not policy.get("member_tiers") and not policy.get("tier_strategies")
                        and policy.get("overall_timeout") and "step_timeout" in policy):
                    # HA submits the step even when everyone rings together.
                    policy["step_timeout"] = min(policy["step_timeout"], policy["overall_timeout"])
                data = normalize_group_data({**previous, **user_input, "kind": self._kind, "members": selected,
                    "origin": "manual" if user_input.get("keep_empty", previous.get("origin") != "auto") else "auto",
                    "policy": policy}, identity=previous.get("group_id", ""))
                validate_group_namespace(self.hass, entry, data, exclude=previous.get("group_id", ""))
            except InvalidGroupExtension:
                errors["extension"] = "invalid_extension"
            except MemberInputError as error:
                errors["members"] = error.key
                placeholders = error.placeholders
            except (ValueError, TypeError, KeyError):
                errors["base"] = "invalid_group"
            else:
                if self._current is not None:
                    return self.async_update_and_abort(entry, self._current, data=data, title=data["name"],
                        reason="reconfigure_successful")
                return self.async_create_entry(title=data["name"], data=data, unique_id=f"group:{data['group_id']}")
        fields = {
            vol.Required("name", default=values.get("name", "")): TextSelector(),
            vol.Optional("extension", default=values.get("extension", "")): TextSelector(),
            vol.Required("members", default=values.get("members") if user_input is not None and "members" in user_input
                         else member_rows(members, device_refs, values.get("agent_levels", ()))): ordered_members_selector(self.hass, device_refs, options,
                             allow_destinations=self._kind != "queue", previous=members, levels=self._kind == "queue"),
            vol.Required("keep_empty", default=values.get("origin") != "auto"): BooleanSelector(),
        }
        timeout_key = "ring_timeout" if self._kind == "queue" else "overall_timeout"
        if self._kind != "conference":
            from .ringtones import ringtone_fields
            fields.update(await ringtone_fields(self.hass, entry, values.get("ringtone_id", ""), self.context.get("language")))
            fields[vol.Optional("caller_label", default=values.get("caller_label", ""))] = TextSelector()
            fields[vol.Optional("caller_label_position", default=values.get("caller_label_position", "before"))] = SelectSelector({
                "options": ["before", "after"], "translation_key": "caller_label_position", "mode": "dropdown"})
            fields[vol.Required("inherit_ringing_timeout", default=values.get("inherit_ringing_timeout", values.get(timeout_key) is None))] = BooleanSelector()
            fields[visible_required(timeout_key,
                    default=values.get(timeout_key) if values.get(timeout_key) is not None else entry.data.get("default_ringing_timeout", 0),
                    visible={"field": "inherit_ringing_timeout", "value": False})] = NumberSelector({
                        "min": 0, "max": 3600, "step": 0.1, "unit_of_measurement": "s", "mode": "box"})
        from .mailbox_config import mailbox_options
        self._fallback_choices = fallback_choices(
            options + await mailbox_options(self.hass, entry, self.context.get("language")), values)
        fallbacks = [{"value": label, "label": label} for label in self._fallback_choices]
        by_value = {value: label for label, value in self._fallback_choices.items()}
        for key in FALLBACK_FIELDS.intersection(values):
            values[key] = by_value.get(values[key], values[key])
        if self._kind == "ring":
            fields[vol.Required("strategy", default=values.get("strategy", "parallel"))] = SelectSelector({
                "options": ["parallel", "sequential"], "translation_key": "ring_strategy"})
            for key, default, maximum in (("step_timeout", INITIAL_RING_STEP_TIMEOUT, 3600),):
                fields[vol.Required(key, default=values.get(key, default))] = NumberSelector({
                    "min": 0.1, "max": maximum, "step": 0.1, "unit_of_measurement": "s", "mode": "box"})
            fields[vol.Optional("fallback", default=values.get("fallback", ""))] = SelectSelector({
                "options": fallbacks, "custom_value": True, "mode": "dropdown"})
        elif self._kind == "queue":
            for key, initial in (("join_when", "always"), ("stay_when", "online")):
                fields[vol.Optional(key, default=values.get(key, initial))] = SelectSelector({
                    "options": list(QUEUE_CRITERIA), "translation_key": "queue_criteria", "mode": "dropdown"})
            for key in ("join_exclude", "stay_exclude"):
                fields[vol.Optional(key, default=list(values.get(key, ("paused", "offline"))))] = SelectSelector({
                    "options": list(QUEUE_EXCLUSIONS), "translation_key": "queue_exclusions", "multiple": True,
                    "mode": "dropdown"})
            for key, default, minimum, maximum in (
                ("max_waiting", 10, 1, 64), ("max_wait", 60, *QUEUE_DURATION_LIMITS["max_wait"]),
                ("join_wait", 0, 0, 120), ("escalate_after", 0, 0, 3600),
                ("announcement_interval", 30, 1, 3600),
                ("no_agent_wait", 1, 0, 120), ("retry_delay", 1, 0.1, 120), ("wrap_up", 0, 0, 3600)):
                config = {"min": minimum, "max": maximum, "mode": "box", "step": 1 if key == "max_waiting" else 0.1}
                if key != "max_waiting":
                    config["unit_of_measurement"] = "s"
                fields[vol.Optional(key, default=values.get(key, default))] = NumberSelector(config)
            fields[vol.Optional("strategy", default=values.get("strategy", "ring_all"))] = SelectSelector({
                "options": ["ring_all", "round_robin", "longest_idle", "ordered"], "translation_key": "queue_strategy"})
            fields[vol.Optional("auto_pause_after", default=values.get("auto_pause_after", 0))] = NumberSelector({
                "min": 0, "max": 100, "step": 1, "mode": "box"})
            fields[vol.Optional("skip_empty_levels", default=values.get("skip_empty_levels", False))] = BooleanSelector()
            fields[vol.Optional("exit_key", default=values.get("exit_key", ""))] = SelectSelector({
                "options": ["", *"0123456789*#"], "mode": "dropdown"})
            for key in ("fallback", "fallback_full", "fallback_timeout", "fallback_join_empty", "fallback_no_agents",
                        "fallback_disabled", "fallback_removed", "fallback_key"):
                fields[vol.Optional(key, default=values.get(key, ""))] = SelectSelector({
                    "options": fallbacks, "custom_value": True, "mode": "dropdown"})
            media_default = values["hold_media"] if isinstance(values.get("hold_media"), dict) else (
                {"media_content_id": values["hold_media"], "media_content_type": "music"} if values.get("hold_media") else vol.UNDEFINED)
            fields[vol.Optional("hold_media", default=media_default)] = MediaSelector({"accept": ["audio/*"]})
            fields[vol.Optional("clear_hold_media", default=False)] = BooleanSelector()
            fields[vol.Optional("waiting_tone", default=values.get("waiting_tone", False))] = BooleanSelector()
            fields[vol.Optional("announcement_tts", default=values.get("announcement_tts") or vol.UNDEFINED)] = EntitySelector(
                {"domain": "tts"})
            fields[vol.Optional("announcement_language", default=values.get("announcement_language", ""))] = TextSelector()
            fields[vol.Optional("announcements", default=prompt_rows(values.get("announcements", ())))] = ObjectSelector({
                "multiple": True, "translation_key": "queue_prompts",
                "fields": {
                    "event": {"required": True, "selector": SelectSelector({
                        "options": list(QUEUE_PROMPTS), "translation_key": "queue_prompt_event", "mode": "dropdown"})},
                    "message": {"selector": TextSelector({"multiline": True})},
                    "media": {"selector": MediaSelector({"accept": ["audio/*"]})},
                    "position": {"selector": NumberSelector({"min": 1, "max": 64, "step": 1, "mode": "box"})},
                }})
        expanded_errors = ({**errors, **{name: errors["base"] for name in GROUP_FORM_SECTIONS}}
                           if "base" in errors else errors)
        return self.async_show_form(step_id="group", errors=errors,
            description_placeholders=placeholders, data_schema=SectionedSchema(
            vol.Schema(fields), GROUP_FORM_SECTIONS, errors=expanded_errors, error_key="invalid_group"))
