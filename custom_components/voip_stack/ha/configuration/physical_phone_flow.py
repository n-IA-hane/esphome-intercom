# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native physical-phone editor, binding existing logical SIP account owners."""

from __future__ import annotations

from copy import deepcopy
from math import inf
import re
import time

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.config_entries import ConfigSubentry, ConfigSubentryFlow, SOURCE_USER
from homeassistant.data_entry_flow import Optional as visible_optional, section
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.selector import (
    AreaSelector, BooleanSelector, ObjectSelector,
    SelectSelector, TextSelector, TextSelectorConfig, TextSelectorType,
)

from .const import DOMAIN
from .device_selection import selection_device_picker, selection_device_refs
from .destination_visibility import viewer_id
from .phone_enrollment import yealink_sync_profile
from .physical_phone_quick import (
    account_layout, favorite_destinations, favorites_action, following, key_positions, position_order,
    preview_keys, reached, released_keys,
)
from .group_config import group_records
from .phone_config import _add_phone_subentry, endpoint_from_data, validate_sip_account_namespace
from .account_records import phone_subentries, phone_subentry_data
from ...pbx.account.phone_endpoint import EndpointKind
from ...pbx.plan.directory import DirectoryService
from .profile_keys import programmable_dial_targets, resolve_phone_language
from ..runtime.entry import phone_profile_catalog
from ..runtime.phone_profile_catalog import profile_selector
from .physical_phone import (
    KEY_FUNCTIONS, PHYSICAL_LINE_TRANSPORTS, PHYSICAL_PHONE_SUBENTRY_TYPE, physical_phone_records,
    provisioning_enabled, discovery_enabled, draft_physical_subentry, physical_phone_data, physical_phone_id, physical_phone_model,
    matches_announced_profile, phone_candidate_name, canonical_physical_keys, reorder_physical_keys, provisioning_panel_route,
    apply_account_bindings,
)
from .physical_phone_validation import (
    managed_keys_lose_owner, physical_binding_snapshot, physical_slot, physical_validation_runtime, validate_physical_inventory,
)

CREATE_ACCOUNT = "__create_account__"
_IDENTITY_FIELDS = frozenset({
    "name", "mac", "profile_id", "host", "area_id",
    "follow_ha_language", "enabled", "yealink_check_sync",
})
_PROFILE_FIELDS = {"mac", "profile_id", "catalog_origin", "catalog_revision", "catalog_commit"}
_EDITABLE_IDENTITY = _IDENTITY_FIELDS | _PROFILE_FIELDS | {"admin_username", "admin_password", "language", "catalog_model"}


_KEY_ORIGIN = "_original_slot"
_KEY_DETAIL = "detail"
_FAVORITE = "_favorite"


def _provisioning_link(record: ConfigSubentry) -> dict[str, str]:
    return {"provisioning_panel_url": "/" + provisioning_panel_route(record)}


def _plain(text):
    """A name as written. HA reads this text as Markdown."""
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", " ".join(str(text).split()))


def _address(item):
    """The number, extension or SIP address a favorite calls."""
    return item.get("extension") or item.get("number") or item.get("sip_uri") or ""


class _PhysicalKeyRowsSelector(ObjectSelector):
    """Accept physical positions on the wire and expose only useful editor choices."""

    def __init__(self, config, line_options, *, named=False, own=None):
        super().__init__(config)
        self.line_options = line_options
        self.named = named
        self.own = own

    def serialize(self):
        serialized = super().serialize()
        fields = serialized["selector"]["object"]["fields"]
        del fields[_KEY_ORIGIN]
        if not self.named:
            del fields["slot"]
        if len(self.line_options) > 1:
            fields["line"] = {"required": True, "selector": {"select": {
                "options": self.line_options, "mode": "dropdown"}}}
        else:
            del fields["line"]
        if self.own:
            # A row shows its name, so the browser asks for one. A new row starts as a key of this phone.
            text, note = self.own
            fields["label"]["required"] = True
            fields[_KEY_DETAIL] = {"selector": {"constant": {"value": text, "label": note}}, "default": text}
        return serialized


def _ordered_keys(rows, anchors, caps, followed=None):
    """Give each row the key at its place in the list, around the account's favorites.

    Favorites fill their keys without gaps, so a row listed before one of them sits exactly
    there. Rows after the last favorite are placed as on a phone that follows nobody.
    """
    taken = {key["slot"] for key in anchors}
    if len(taken) != len(anchors):
        raise ValueError("invalid_phone_key")
    if followed is not None:
        # A chosen position wins. The key that was there keeps its place in the list.
        rows = [{name: value for name, value in row.items() if name != "slot" or value not in taken} for row in rows]
    functions = caps.get("functions", ())
    slots = sorted((slot for slot in caps.get("key_slots", ())
                    if not slot.get("reserved") and str(slot["slot"]) not in taken), key=position_order)
    while favorites := [index for index, row in enumerate(rows) if _FAVORITE in row]:
        placed, free = [], iter(slots)
        for row in rows[:favorites[-1] + 1]:
            slot = next((slot for slot in free if row["function"] in slot.get("functions", functions)
                         and (_FAVORITE not in row or str(slot["slot"]) in followed)), None)
            if slot is None:
                break
            if _FAVORITE not in row:
                placed.append({**row, "slot": str(slot["slot"])})
        else:
            free = list(free)
            left = {str(slot["slot"]) for slot in free}
            tail = [{name: value for name, value in row.items() if name != "slot" or value in left}
                    for row in rows[favorites[-1] + 1:]]
            try:
                tail = _place_keys(tail, [], {**caps, "key_slots": free})
                return canonical_physical_keys([*anchors, *placed, *tail])
            except ValueError as error:
                if str(error) != "phone_key_unsupported":
                    raise
        # No key is left for a row of this phone. The last favorite gives up its own.
        del rows[favorites[-1]]
    return _place_keys(rows, anchors, caps)


def _place_keys(rows, anchors, caps):
    """Map the submitted order onto existing positions and any compatible new ones."""
    explicit = [int(key["slot"]) for key in (*rows, *anchors) if "slot" in key]
    occupied = set(explicit)
    if len(occupied) != len(explicit):
        raise ValueError("invalid_phone_key")
    if not rows:
        return anchors
    if len(explicit) == len(rows) + len(anchors):
        moved = reorder_physical_keys(rows, [row["slot"] for row in rows])
        return canonical_physical_keys([*moved, *anchors])
    fixed = {int(key["slot"]) for key in anchors}
    required = occupied - fixed
    last = max(occupied, default=0)
    # Each prefix includes all existing positions seen so far. Prefer new positions
    # after the last occupied key, then the earliest feasible positions in order.
    placements = {0: (0, ())}
    for slot in sorted(caps.get("key_slots", ()), key=lambda item: int(item["slot"])):
        number = int(slot["slot"])
        if number in fixed or slot.get("reserved") and number not in required:
            continue
        following = {} if number in required else placements.copy()
        functions = slot.get("functions", caps.get("functions", ()))
        for count, (holes, positions) in placements.items():
            if count == len(rows) or rows[count]["function"] not in functions:
                continue
            candidate = (holes + int(number < last and number not in required), (*positions, number))
            if count + 1 not in following or candidate < following[count + 1]:
                following[count + 1] = candidate
        placements = following
    if len(rows) not in placements or not required.issubset(placements[len(rows)][1]):
        raise ValueError("phone_key_unsupported")
    positions = placements[len(rows)][1]
    assigned = [{**row, "slot": str(number)} for row, number in zip(rows, positions, strict=True)]
    return canonical_physical_keys([*assigned, *anchors])


def _filled(row):
    return {name: value for name, value in row.items() if value not in (None, "")}


def _readable_refs(names, *, reserved=None):
    """HA's editable select prints its wire value. Scope readable choices to this form."""
    refs = dict(reserved or {})
    for ref, name in sorted(names.items()):
        label = name
        # A number remains available to type verbatim, even when a contact has that name.
        count = 1
        while label in refs or re.fullmatch(r"[+*#0-9]+", label):
            label = f"{name} ({count})"
            count += 1
        refs[label] = ref
    return refs


class PhysicalPhoneSubentryFlowHandler(ConfigSubentryFlow):
    """Keep configuration drafts private until the complete phone is valid."""

    def __init__(self):
        self._current = None
        self._seed = {}
        self._draft = {}
        self._accounts = {}
        self._account_flows = {}
        self._retry_account = None
        self._inventory_draft = None
        self._inventory_mac = ""
        self._account_flow = None
        self._catalog = None
        self._manifest = None
        self._manifest_commit = ""
        self._profile = None
        self._language_override = False
        self._account_devices = {}
        self._target_devices = {}
        self._queue_control_refs = {}
        self._other_accounts = {}
        self._other_targets = {}
        self._functions = {}
        self._selector_labels = {}
        self._rendered_key_slots = set()
        self._favorite_rows = None
        self._key_names = {}
        self._row_names = {}
        self._phones = set()
        self._quick_lines = {}
        self._preview = None

    def _previous(self):
        return physical_phone_data(self._current) if self._current is not None else self._seed

    def _phone_accounts(self):
        return {str(phone_subentry_data(item)["endpoint_id"]): phone_subentry_data(item)
                for item in phone_subentries(self._get_entry())
                if item.data.get("kind") == EndpointKind.SIP_ACCOUNT.value}

    def _selection_devices(self, identities, *, groups=()):
        return selection_device_refs(self.hass, self._get_entry(), identities, groups=groups)

    def _device_selector(self, refs):
        return selection_device_picker(self.hass, refs)

    async def _load_selector_labels(self):
        language = self.context.get("language") or self.hass.config.language
        self._selector_labels = await async_get_translations(self.hass, language, "selector", [DOMAIN])

    def _option_label(self, category, value):
        return self._selector_labels.get(f"component.{DOMAIN}.selector.{category}.options.{value}", value)

    def _profile_catalog(self):
        if self._catalog is None:
            owner = getattr(getattr(self._get_entry(), "runtime_data", None), "physical_phones", None)
            self._catalog = getattr(owner, "catalog", None) or phone_profile_catalog(self.hass)
        return self._catalog

    async def _manifest_for_form(self):
        if self._manifest is None:
            pin = self._previous().get("catalog_commit", "")
            self._manifest = await self._profile_catalog().async_manifest(commit=pin)
            self._manifest_commit = pin or self._catalog.commit
        return self._manifest

    async def async_step_reconfigure(self, user_input=None):
        self._current = self._get_reconfigure_subentry()
        self._opened = self._current.data
        self._draft = deepcopy(physical_phone_data(self._current))
        self._initial_bindings = physical_binding_snapshot(self._current)
        if not provisioning_enabled(self._get_entry()):
            return self.async_abort(reason="phone_provisioning_disabled")
        return self.async_show_menu(step_id="reconfigure", menu_options=["user", "bindings"],
                                    description_placeholders=_provisioning_link(self._current))

    def _new_inventory_draft(self):
        if self._current is not None:
            return
        mac = re.sub(r"[:-]", "", str(self._draft.get("mac") or "")).lower()
        if not mac:
            return
        if self._inventory_mac and self._inventory_mac != mac:
            self._inventory_draft = None
            self._seed = {key: value for key, value in self._seed.items() if key not in {"phone_id", "provisioning_token"}}
        discovery = getattr(getattr(self._get_entry(), "runtime_data", None), "phone_discovery", None)
        candidate = getattr(discovery, "candidates", {}).get(mac)
        if (candidate is not None and discovery_enabled(self._get_entry())
                and not getattr(discovery, "_closed", False) and time.monotonic() - candidate.seen < 86400
                and candidate.current_host(self.hass)):
            self._seed.update(candidate.setup_data())
            self._inventory_draft = candidate.native_subentry
        if self._inventory_draft is None:
            self._inventory_draft = draft_physical_subentry({key: value for key, value in self._seed.items() if key != "phone_id"})
        self._inventory_mac = mac
        self._seed = {**self._seed, **physical_phone_data(self._inventory_draft)}

    def _store_inventory(self, data):
        if (self._current is not None and "pnp_enrollment" in data
                and any(data[key] != self._current.data[key] for key in ("mac", "profile_id"))):
            data["pnp_enrollment"] = {}
        record = draft_physical_subentry(data, previous=self._current or self._inventory_draft, title=data["name"])
        if self._current is not None:
            self.hass.config_entries.async_update_subentry(self._get_entry(), self._current,
                data=record.data, title=record.title, unique_id=record.unique_id)
            return self.async_abort(reason="reconfigure_successful", description_placeholders=_provisioning_link(record))
        self.hass.config_entries.async_add_subentry(self._get_entry(), record)
        return self.async_abort(reason="phone_configured", description_placeholders=_provisioning_link(record))

    async def _finish_identity(self):
        if self._current is None:
            identity = str(self._draft.pop("account_id", "") or "")
            if identity and identity not in self._phone_accounts():
                raise ValueError("phone_sip_account_required")
            self._draft["lines"] = [{"slot": "1", "endpoint_id": identity, "transport": "udp"}] if identity else []
            self._draft["keys"] = []
        else:
            # HA replaces the subentry's data mapping on update. Rebase disjoint
            # edits and require a fresh selection if the device or profile changed.
            if self._current.data is not self._opened:
                edits = {key: value for key, value in self._draft.items()
                         if key in _EDITABLE_IDENTITY and value != self._opened.get(key)}
                self._draft = deepcopy(physical_phone_data(self._current))
                if any(self._draft.get(key) != self._opened.get(key) for key in _PROFILE_FIELDS | edits.keys()):
                    self._opened = self._current.data
                    self._manifest = None
                    raise ValueError("invalid_phone_configuration")
                self._draft.update(edits)
        data = self._validate_phone()
        if self._current is None and data["lines"] and favorites_action(data, self._profile) == "follow":
            entry = self._get_entry()
            owner = viewer_id(entry, data["lines"][0]["endpoint_id"])
            directory = getattr(entry.runtime_data, "directory", None)
            if owner and directory and directory.contact_book is not None:
                await self._load_selector_labels()
                self._quick_primary = "1"
                self._quick_lines = {"1": owner}
                _, preview = self._review_quick(data, {"quick_action": "follow"}, None)
                return preview
        return self._store_inventory(data)

    async def async_step_user(self, user_input=None):
        if not provisioning_enabled(self._get_entry()):
            return self.async_abort(reason="phone_provisioning_disabled")
        if (user_input is not None and "discovery_candidate" in user_input
                and self.context.get("source") == SOURCE_USER and not self._draft):
            candidate = user_input["discovery_candidate"]
            if not isinstance(candidate, dict):
                return self.async_abort(reason="invalid_phone_discovery")
            self._seed = {key: candidate[key] for key in
                          ("phone_id", "mac", "provisioning_token") if candidate.get(key)}
            self._draft = {"mac": candidate["mac"]} if candidate.get("mac") else {}
            self._draft["name"] = phone_candidate_name(candidate.get("vendor"), candidate.get("model"))
            self._discovery_initial_name = self._draft["name"]
            self._discovery_model = (candidate.get("vendor"), candidate.get("model"))
            user_input = None
        self._new_inventory_draft()
        errors = {}
        try:
            manifest = await self._manifest_for_form()
        except (OSError, ValueError, TimeoutError, ClientError):
            return self.async_abort(reason="phone_catalog_unavailable")
        profiles = [item for item in manifest["profiles"] if item.get("status") in {
            "software_validated", "protocol_verified", "hardware_qualified"}]
        choices = []
        for item in profiles:
            model = item["model"] if item.get("catalog_origin") else physical_phone_model(item["id"])
            choices.append({"value": item["id"], "label": f"{item['vendor'][:1].upper()}{item['vendor'][1:]} {model}"})
        if not choices:
            return self.async_abort(reason="phone_catalog_unavailable")
        suggestion = ""
        if hasattr(self, "_discovery_model"):
            # A live subscription can identify an ambiguous DHCP family after
            # the picker opens. Keep the same editor, draft and entered values.
            live = getattr(self, "_candidate", None)
            vendor, model = (live.vendor, live.model) if live else self._discovery_model
            matches = [item["id"] for item in profiles if matches_announced_profile(item, vendor, model)]
            if len(matches) == 1:
                suggestion, = matches
                selected = (user_input or {}).get("profile_id") or self._draft.get("profile_id")
                name = (user_input or {}).get("name", self._draft.get("name"))
                if name == self._discovery_initial_name and (not selected or selected == suggestion):
                    label = next(item["label"] for item in choices if item["value"] == suggestion)
                    self._discovery_initial_name = self._draft["name"] = label
                    if user_input is not None:
                        user_input = {**user_input, "name": label}
        if user_input is not None:
            self._draft.update({key: value for key, value in user_input.items() if key in _IDENTITY_FIELDS})
            if self._current is None:
                device = user_input.get("account_device")
                account = user_input.get("account_id")
                if device and (device not in self._account_devices or account):
                    errors["base"] = "phone_sip_account_required"
                else:
                    self._draft["account_id"] = self._account_devices.get(device) or account or ""
            if "advanced" in user_input:
                advanced = user_input["advanced"]
                if not isinstance(advanced, dict):
                    return self.async_show_form(step_id="user", errors={"base": "invalid_phone_host"}, last_step=False)
                self._draft["host"] = advanced.get("host", self._draft.get("host", ""))
                self._draft.update({key: advanced[key] for key in ("area_id", "follow_ha_language", "enabled") if key in advanced})
                if "admin_username" in advanced:
                    self._draft["admin_username"] = advanced["admin_username"]
                if advanced.get("admin_password"):
                    self._draft["admin_password"] = advanced["admin_password"]
            try:
                if errors:
                    raise ValueError(errors["base"])
                name = str(self._draft.get("name") or "").strip()
                mac = re.sub(r"[:-]", "", str(self._draft.get("mac") or "")).lower()
                if not re.fullmatch(r"[0-9a-f]{12}", mac):
                    raise ValueError("invalid_phone_mac")
                if not name or len(name) > 100:
                    raise ValueError("invalid_phone_profile")
                self._draft.update(name=name, mac=mac)
                self._check_mac(mac)
                self._new_inventory_draft()
                identity = str(self._draft.get("profile_id") or "")
                changed = bool(self._current is not None and identity != self._current.data.get("profile_id"))
                choice = next((item for item in profiles if item["id"] == identity), None)
                if choice is None:
                    raise ValueError("invalid_phone_profile")
                if not yealink_sync_profile(choice):
                    self._draft.pop("yealink_check_sync", None)
                origin = choice.get("catalog_origin", "")
                update = user_input.get("update_profile") or changed
                previous = self._previous()
                if self._current and not changed and previous.get("catalog_origin", "") != origin:
                    raise ValueError("phone_profile_not_ready")
                if update and not origin:
                    self._manifest = await self._catalog.async_manifest(refresh=True)
                    self._manifest_commit = self._catalog.commit
                if not origin and not re.fullmatch(r"[0-9a-f]{40}", self._manifest_commit):
                    raise ValueError("phone_catalog_unavailable")
                if origin or previous.get("catalog_origin"):
                    revision = choice.get("catalog_revision", "")
                    if origin and self._current and not update:
                        revision = previous.get("catalog_revision", "")
                    self._draft.update(catalog_origin=origin, catalog_revision=revision,
                                       catalog_model=choice["model"] if origin else "")
                self._draft["catalog_commit"] = "" if origin else self._manifest_commit
                self._profile, _templates = await self._catalog.async_profile(identity, **profile_selector(self._draft))
                caps = self._profile["capabilities"]
                if not 1 <= int(caps["max_lines"]) <= 64:
                    raise ValueError("invalid_phone_profile")
                host = str(self._draft.get("host") or "")
                if len(host) > 253 or any(ord(char) <= 32 or char in "/\\@?#" for char in host):
                    raise ValueError("invalid_phone_host")
                follow = bool(self._draft.get("follow_ha_language", True))
                if not follow:
                    if not caps.get("languages"):
                        raise ValueError("phone_language_unsupported")
                    return await self.async_step_language()
                if caps.get("languages"):
                    try:
                        canonical, _vendor = resolve_phone_language(self._profile, self.hass.config.language)
                    except ValueError:
                        if self._current is not None and self._previous().get("language"):
                            try:
                                canonical, _vendor = resolve_phone_language(self._profile, self._previous()["language"])
                            except ValueError:
                                pass
                            else:
                                self._draft["language"] = canonical
                                return await self._finish_identity()
                        self._language_override = True
                        return await self.async_step_language()
                    self._draft["language"] = canonical
                else:
                    self._draft["language"] = ""
                return await self._finish_identity()
            except (ValueError, KeyError, TypeError, OSError, TimeoutError, ClientError) as error:
                errors["base"] = self._error(error)
        values = self._draft
        default_profile = values.get("profile_id") or suggestion
        fields = {
            vol.Required("name", default=values.get("name", "")): TextSelector(),
            vol.Required("mac", default=values.get("mac", "")): TextSelector(),
            vol.Required("profile_id", **({"default": default_profile} if default_profile else {})):
                SelectSelector({"options": choices}),
            vol.Optional("advanced"): section(vol.Schema({
                vol.Optional("host", default=values.get("host", "")): TextSelector(),
                vol.Optional("admin_username", default=values.get("admin_username", "")): TextSelector(),
                visible_optional("admin_password", visible={"field": "admin_username", "operator": "not_eq", "value": ""}):
                    TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional("area_id", **({"default": values["area_id"]} if values.get("area_id") else {})): AreaSelector(),
                vol.Required("follow_ha_language", default=values.get("follow_ha_language", True)): BooleanSelector(),
                vol.Required("enabled", default=values.get("enabled", True)): BooleanSelector(),
            }), {"collapsed": True}),
        }
        eligible = [profile["id"] for profile in profiles if yealink_sync_profile(profile)]
        if eligible:
            fields[visible_optional("yealink_check_sync", default=values.get("yealink_check_sync") is True,
                visible={"field": "profile_id", "operator": "in", "value": eligible})] = BooleanSelector()
        if self._current is not None:
            fields[vol.Optional("update_profile", default=False)] = BooleanSelector()
        else:
            accounts = self._phone_accounts()
            self._account_devices = self._selection_devices(accounts)
            selected = values.get("account_id")
            if self._account_devices:
                device = next((key for key, ref in self._account_devices.items() if ref == selected), None)
                fields[vol.Optional("account_device", **({"default": device} if device else {}))] = (
                    self._device_selector(self._account_devices))
            others = [{"value": ref, "label": row["name"]} for ref, row in accounts.items()
                      if ref not in self._account_devices.values()]
            if others:
                fields[visible_optional("account_id", visible={"field": "account_device", "operator": "not_exists"},
                    **({"default": selected} if selected in {row["value"] for row in others} else {}))] = SelectSelector({"options": others, "mode": "dropdown"})
        return self.async_show_form(step_id="user", errors=errors, data_schema=vol.Schema(fields), last_step=False)

    async def async_step_language(self, user_input=None):
        if not provisioning_enabled(self._get_entry()):
            return self.async_abort(reason="phone_provisioning_disabled")
        languages = self._profile["capabilities"].get("languages", {})
        if not languages:
            return self.async_abort(reason="phone_language_unsupported")
        errors = {"base": "phone_language_unsupported"} if self._language_override else {}
        if user_input is not None:
            try:
                canonical, _vendor = resolve_phone_language(self._profile, user_input.get("language"))
                self._draft.update(language=canonical, follow_ha_language=False)
                return await self._finish_identity()
            except ValueError as error:
                errors["base"] = self._error(error)
                if self._manifest is None:
                    # The other editor may have selected a profile without languages.
                    form = await self.async_step_user()
                    if form["type"] == "form":
                        form["errors"] = errors
                    return form
        return self.async_show_form(step_id="language", errors=errors, data_schema=vol.Schema({
            vol.Required("language", default=self._draft.get("language") or next(iter(languages))):
                SelectSelector({"options": list(languages)})}))

    def _check_mac(self, mac):
        own = physical_phone_id(self._current) if self._current is not None else None
        if any(phone["mac"] == mac and phone["phone_id"] != own
               for phone in physical_phone_records(self._get_entry()).values()):
            raise ValueError("phone_mac_exists")

    @staticmethod
    def _error(error):
        code = str(error)
        return code if re.fullmatch(r"(?:phone_|invalid_phone_)[a-z_]+", code) else "invalid_phone_configuration"

    def _canonical_bindings(self, user_input):
        selection = self._draft.get("quick_keys") or {}
        converted = set(selection.get("slots", ())) if not following(self._draft) else set()
        shown = self._favorite_rows or {}
        without = selection.get("without", [])
        if "line" in user_input or "key" in user_input:
            line, key = user_input.get("line", {}), dict(user_input.get("key", {}))
            if queue := key.pop("queue_device", None):
                key["target_device"] = queue
            for name in ("other_phone", "other_queue", "parking_target"):
                if value := key.pop(name, None):
                    key["target"] = value
            slot = str(self._profile["capabilities"]["key_slots"][0]["slot"])
            user_input = {
                "lines": [{**line, "slot": "1"}] if line.get("account_device") or line.get("endpoint_id") else [],
                "keys": [{**key, "slot": slot, "line": "1"}] if key.get("function") else [],
            }
            if slot in converted and user_input["keys"]:
                user_input["keys"][0][_KEY_ORIGIN] = slot
                self._rendered_key_slots = {slot}
        raw_lines, raw_keys = user_input.get("lines", []), user_input.get("keys", [])
        if (not isinstance(raw_lines, list) or not isinstance(raw_keys, list)
                or any(not isinstance(row, dict) for row in [*raw_lines, *raw_keys])):
            raise ValueError("invalid_phone_bindings")
        lines = []
        ordered, anchored, origins = [], [], set()
        for raw in raw_lines:
            line = {"slot": physical_slot(raw.get("slot")), "transport": str(raw.get("transport") or "udp").lower()}
            if line["transport"] not in PHYSICAL_LINE_TRANSPORTS:
                raise ValueError("invalid_phone_transport")
            device = raw.get("account_device")
            other = raw.get("endpoint_id")
            if device and other:
                raise ValueError("invalid_phone_bindings")
            reference = self._account_devices.get(device) if device else self._other_accounts.get(other)
            if reference is None:
                raise ValueError("invalid_phone_bindings")
            line["endpoint_id"] = reference
            lines.append(line)
        bound_lines = {line["slot"] for line in lines}
        max_lines = int(self._profile["capabilities"]["max_lines"])
        if len(bound_lines) != len(lines) or any(int(slot) > max_lines for slot in bound_lines):
            raise ValueError("phone_line_unsupported")
        if not lines and managed_keys_lose_owner(self._previous(), self._profile, lines):
            return lines, [], without
        named = self._named_positions() and self._favorite_rows is None
        for raw in raw_keys:
            key = {name: raw[name] for name in ("function", "target", "label") if name in raw}
            origin = raw.get(_KEY_ORIGIN)
            if _KEY_ORIGIN in raw:
                if not isinstance(origin, str) or origin not in self._rendered_key_slots or origin in origins:
                    raise ValueError("invalid_phone_key_order")
                origins.add(origin)
            if origin in shown and _filled(raw) == _filled(shown[origin][0]):
                ordered.append({"function": shown[origin][1]["function"], _FAVORITE: origin})
                continue
            slot = raw.get("slot", origin)
            if slot is not None:
                key["slot"] = physical_slot(slot)
            line = raw.get("line")
            if line is None and len(bound_lines) == 1:
                line = next(iter(bound_lines))
            if not line or physical_slot(line) not in bound_lines:
                # A second SIP line may have been added in the same submission.
                self._draft["lines"] = lines
                raise ValueError("phone_key_line_required")
            key["line"] = physical_slot(line)
            automatic = not key.get("function")
            key["function"] = self._functions.get(key.get("function"), key.get("function")) or "speed_dial"
            device, other = raw.get("target_device"), key.get("target")
            if device:
                if device not in self._target_devices or other:
                    raise ValueError("invalid_phone_key_target")
                key["target"] = self._target_devices[device]
            elif other and key["function"] in {"blf", "speed_dial", "queue_login", "queue_pause"}:
                key["target"] = self._other_targets.get(other, other)
            if key["function"] in {"queue_login", "queue_pause"} and "target" in key:
                key["target"] = self._queue_control_refs.get(key["target"], key["target"])
            if automatic and key.get("target") in self._phones and "blf" in self._functions.values():
                # A favorite lights up for a phone. So does a key added here.
                key["function"] = "blf"
            if self._favorite_rows is not None and self._given_name(key, origin):
                key["label"] = ""
            if origin in converted and key["line"] == selection["line"] and key["function"] in {"blf", "speed_dial"}:
                key["_converted"] = True
            if named:
                if slot is None:
                    raise ValueError("invalid_phone_key")
                anchored.append(key)
            elif slot is None or origin == key["slot"]:
                ordered.append(key)
            else:
                anchored.append(key)
        ordered, changed = self._settle_favorites(ordered, anchored)
        followed = None if self._favorite_rows is None else {
            *selection["slots"], *(key["slot"] for key in self._draft["keys"])
        }.intersection(key_positions(self._draft, self._profile, automatic=True))
        return lines, _ordered_keys(ordered, anchored, self._profile["capabilities"], followed), [
            *without, *(key for key in changed if key not in without)]

    def _settle_favorites(self, rows, anchored):
        """Favorites left in the account's order keep following it. Any other change stays on this phone."""
        if (shown := self._favorite_rows) is None:
            return rows, []
        entry = self._get_entry()
        runtime = entry.runtime_data
        rank = {slot: index for index, slot in enumerate(shown)}
        # Moving a row moves only that row: the longest run still in the account's order stays.
        runs = {}
        for slot in (row[_FAVORITE] for row in rows if _FAVORITE in row):
            runs[slot] = [*max((run for run in runs.values() if rank[run[-1]] < rank[slot]), key=len, default=()), slot]
        kept = max(runs.values(), key=len, default=())
        settled = []
        for row in rows:
            slot = row.get(_FAVORITE)
            settled.append(row if slot is None or slot in kept else shown[slot][1])
        # A key of this phone replaces the favorite that calls the same destination.
        own = {reached(runtime, row) for row in (*settled, *anchored) if _FAVORITE not in row}
        settled = [row for row in settled if _FAVORITE not in row or reached(runtime, shown[row[_FAVORITE]][1]) not in own]
        changed = [item["key"] for slot, (_shown, _key, item) in shown.items() if slot not in kept]
        # Removing that key removes the destination. Its favorite must not come back in the same place.
        if lost := {reached(runtime, key) for key in self._draft["keys"]} - own:
            favorites = favorite_destinations(self.hass, entry, self._draft["quick_keys"]["account"])
            changed += [favorites[target] for target in lost if target in favorites]
        return settled, changed

    def _given_name(self, key, origin):
        """Whether a row still shows the name of its destination, which it follows when it changes."""
        name, target = key.get("label"), key.get("target")
        shown, unnamed = self._row_names.get(origin, (None, None))
        # A name the form filled in belongs to the former destination, not to the one chosen instead.
        return name == self._key_names.get(target, target) or name == shown and (unnamed is None or target != unnamed)

    def _named_positions(self):
        """Only integrations declaring named physical keys require an explicit choice."""
        slots = self._profile["capabilities"].get("key_slots", [])
        return bool(self._draft.get("catalog_origin") and slots and all(item.get("label") for item in slots))

    def _validation_runtime(self):
        return physical_validation_runtime(self.hass, self._get_entry(), self._accounts)

    def _validate_phone(self, draft=None):
        draft = self._draft if draft is None else draft
        if self._current is not None and self._get_entry().subentries.get(self._current.subentry_id) is not self._current:
            raise ValueError("invalid_phone_configuration")
        if draft.get("catalog_origin") and not self._profile_catalog().current_source(draft):
            raise ValueError("phone_profile_not_ready")
        return validate_physical_inventory(self.hass, self._get_entry(), draft, self._profile,
            previous=self._previous(), current_subentry_id=self._current.subentry_id if self._current else None,
            account_drafts=self._accounts)

    def _followed_layout(self):
        """What the followed keys show now, or None while the account's list cannot be read."""
        selection = following(self._draft)
        if not selection or self._accounts or self._current is None:
            return None
        try:
            return account_layout(self.hass, self._get_entry(), self._draft, self._profile, selection)
        except ValueError:
            return None

    def _binding_schema(self, layout=None, *, retry_keys=None):
        caps = self._profile["capabilities"]
        accounts = {**self._phone_accounts(), **self._accounts}
        self._account_devices = self._selection_devices(accounts)
        registry = getattr(getattr(self._get_entry(), "runtime_data", None), "endpoints", None)
        targets = {endpoint.endpoint_id: endpoint.name for endpoint in getattr(registry, "endpoints", ())}
        targets.update({ref: item["name"] for ref, item in accounts.items() if ref not in targets})
        phones = self._phones = set(targets)
        runtime = self._validation_runtime()
        dial_targets = programmable_dial_targets(runtime)
        queues = group_records(self._get_entry(), "queue")
        self._queue_control_refs = {
            row.reference.endpoint_id or row.id: service.identity
            for row in runtime.directory.snapshot()
            if row.enabled and (service := row.service) is not None
            and service.kind is DirectoryService.QUEUE and service.identity
        }
        queue_dial_refs = {identity: ref for ref, identity in self._queue_control_refs.items()}
        self._target_devices = {device: queue_dial_refs.get(ref, ref)
                                for device, ref in self._selection_devices(targets, groups=queues).items()}
        targets.update({queue_dial_refs.get(ref, ref): row["name"] for ref, row in queues.items()})
        targets.update(dial_targets)

        account_names = {ref: item["name"] for ref, item in accounts.items()}
        unavailable = self._option_label("physical_phone_accounts", "unavailable")
        for line in self._draft.get("lines", []):
            ref = line.get("endpoint_id")
            if ref and ref != CREATE_ACCOUNT:
                account_names.setdefault(ref, unavailable)
        for key in self._draft.get("keys", []):
            ref = key.get("target")
            if ref and (key["function"] in {"blf", "queue_login", "queue_pause"} or (
                    key["function"] == "speed_dial" and not re.fullmatch(r"[+*#0-9]+", ref))):
                targets.setdefault(queue_dial_refs.get(ref, ref), unavailable)
        self._key_names = {**targets, **{identity: targets[ref] for identity, ref in queue_dial_refs.items()
                                         if ref in targets}}
        account_device_refs = set(self._account_devices.values())
        target_device_refs = set(self._target_devices.values())
        self._other_accounts = _readable_refs(
            {ref: name for ref, name in account_names.items() if ref not in account_device_refs},
            reserved={self._option_label("physical_phone_accounts", CREATE_ACCOUNT): CREATE_ACCOUNT})
        self._other_targets = _readable_refs(
            {ref: name for ref, name in targets.items() if ref in dial_targets or ref not in target_device_refs})
        line_slots = [str(slot) for slot in range(1, int(caps["max_lines"]) + 1)]
        functions = sorted(KEY_FUNCTIONS & {function for slot in caps.get("key_slots", [])
                                          for function in slot.get("functions", caps.get("functions", []))})
        self._functions = {self._option_label("physical_phone_key_function", key): key for key in functions}

        def displayed_rows(rows, field, devices, device_field, others, aliases=None):
            display = {ref: (field, name) for name, ref in others.items()}
            display.update({ref: (device_field, device) for device, ref in devices.items()})
            rendered = []
            for row in rows:
                data = dict(row)
                if ref := data.pop(field, None):
                    if aliases:
                        ref = aliases.get(ref, ref)
                    name, value = display.get(ref, (field, ref))
                    data[name] = value
                rendered.append(data)
            return rendered

        lines = displayed_rows(self._draft.get("lines", []), "endpoint_id", self._account_devices,
                               "account_device", self._other_accounts)
        def key_rows(rows):
            return displayed_rows(rows, "target", self._target_devices, "target_device",
                                  self._other_targets, queue_dial_refs)

        keys = key_rows(self._draft.get("keys", []))
        self._favorite_rows, self._row_names = None, {}
        account_fields = {}
        if self._account_devices:
            account_fields["account_device"] = {"selector": self._device_selector(self._account_devices)}
        account_fields["endpoint_id"] = {"selector": SelectSelector({"options": list(self._other_accounts), "mode": "dropdown"})}
        target_fields = {}
        if self._target_devices:
            target_fields["target_device"] = {"selector": self._device_selector(self._target_devices)}
        target_fields["target"] = {"selector": SelectSelector({"options": list(self._other_targets), "custom_value": True})}
        if len(line_slots) == 1 and len(caps.get("key_slots", [])) == 1 and len(lines) <= 1 and len(keys) <= 1:
            return self._single_binding_schema(lines, keys, functions, set(queues) | self._queue_control_refs.keys(),
                                               account_fields, phones, dial_targets)
        line_options = []
        for binding in self._draft.get("lines", []):
            ref = binding["endpoint_id"]
            account = accounts.get(ref)
            name = account_names.get(ref, unavailable)
            extension = account.get("extension") if account else ""
            label = f"{name} ({extension})" if extension and extension != name else name
            line_options.append({"value": binding["slot"], "label": f"{label} · {binding['slot']}"})
        slots = caps.get("key_slots", [])
        if layout:
            keys += key_rows(layout.keys)
            order = {str(slot["slot"]): position_order(slot) for slot in slots}
            keys.sort(key=lambda key: order.get(key["slot"], (inf,)))
        self._rendered_key_slots = {key["slot"] for key in keys}
        for key in keys:
            key[_KEY_ORIGIN] = key["slot"]
            key["function"] = self._option_label("physical_phone_key_function", key["function"])
        options = [str(item["slot"]) for item in slots]
        named = self._named_positions()
        if named:
            options = [{"value": str(item["slot"]), "label": item.get("label") or str(item["slot"])} for item in slots]
        positions = {"slot": {"required": named and not layout, "selector": SelectSelector({"options": options})}}
        # The rows of a phone that follows its account read like the account's list.
        listed = {"label_field": "label", "description_field": _KEY_DETAIL} if layout else {}
        if layout:
            self._describe_keys(keys, layout)
        return vol.Schema({
            vol.Required("lines", default=lines): ObjectSelector({
                "multiple": True,
                "translation_key": "physical_phone_lines", "fields": {
                    "slot": {"required": True, "selector": SelectSelector({"options": line_slots})},
                    **account_fields,
                    "transport": {"selector": SelectSelector({"options": list(PHYSICAL_LINE_TRANSPORTS)})},
                }}),
            # Any other row joins its fields in this order. HA cuts the end on a small screen, so the name leads.
            vol.Required("keys", default=keys if retry_keys is None else retry_keys): _PhysicalKeyRowsSelector({
                "multiple": True, **listed,
                "translation_key": "physical_phone_keys", "fields": {
                    _KEY_ORIGIN: {"selector": TextSelector()},
                    **({} if listed else positions),
                    "label": {"selector": TextSelector()},
                    **target_fields,
                    "function": {"selector": SelectSelector({"options": list(self._functions)})},
                    "line": {"selector": SelectSelector({"options": line_slots})},
                    **({**positions, _KEY_DETAIL: {"selector": TextSelector()}} if listed else {}),
                }}, line_options, named=named,
                own=(self._quick_label("own"), self._quick_label("own_note")) if listed else None),
        })

    def _describe_keys(self, keys, layout):
        """Name every row and tell the keys of this phone from the account's favorites."""
        directory = self._get_entry().runtime_data.directory
        own = {key["slot"]: key for key in self._draft["keys"]}
        favorites = {key["slot"]: (key, item) for key, item in zip(layout.keys, layout.items, strict=True)}
        self._favorite_rows = {}
        for row in keys:
            slot = row["slot"]
            if slot in favorites:
                key, item = favorites[slot]
                row.update(label=item["name"], **{_KEY_DETAIL: _address(item)})
                # A favorite moves with the account's list. Only a key of this phone has its own position.
                del row["slot"]
                # Only a number the directory cannot name needs its label saved. The others follow a rename.
                unnamed = item.get("number") and directory.resolve(item["number"]) is None
                self._row_names[slot] = (item["name"], key["target"] if unnamed else None)
                self._favorite_rows[slot] = (dict(row), key if unnamed else {**key, "label": ""}, item)
                continue
            target, function = own[slot].get("target"), own[slot]["function"]
            if not row.get("label"):
                row["label"] = self._key_names.get(target, target) or row["function"]
                self._row_names[slot] = (row["label"], None)
            row[_KEY_DETAIL] = self._quick_label("own")
            if function not in {"blf", "speed_dial"}:
                row[_KEY_DETAIL] += f" · {row['function']}"

    def _single_binding_schema(self, lines, keys, functions, queues, account_fields, phones, dial_targets):
        # A single physical position can be edited inline with HA's normal device field.
        # Suggested values display the existing assignments and allow the user to clear them.
        line_fields = {}
        if "account_device" in account_fields:
            line_fields[vol.Optional("account_device")] = account_fields["account_device"]["selector"]
        line_fields[visible_optional("endpoint_id", visible={"field": "account_device", "operator": "not_exists"})] = (
            account_fields["endpoint_id"]["selector"])
        line_fields[vol.Optional("transport")] = SelectSelector({"options": list(PHYSICAL_LINE_TRANSPORTS)})

        key_fields = {vol.Optional("function"): SelectSelector({"options": functions, "mode": "dropdown",
                                                                "translation_key": "physical_phone_key_function"})}
        grouped_devices = {}
        for name, kinds, is_queue in (
            ("target_device", ("speed_dial", "blf"), False),
            ("queue_device", ("queue_login", "queue_pause"), True),
        ):
            refs = {device: ref for device, ref in self._target_devices.items() if (ref in queues) == is_queue}
            active = [kind for kind in kinds if kind in functions]
            if refs and active:
                grouped_devices[name] = refs
                key_fields[visible_optional(name, visible={"field": "function", "operator": "in", "value": active})] = (
                    self._device_selector(refs))
        queue_refs = set(queues)
        for row in self._draft.get("keys", []):
            if row["function"] in {"queue_login", "queue_pause"}:
                queue_refs.add(row.get("target"))
        other_queues = [name for name, ref in self._other_targets.items() if ref in queue_refs]
        speed_dials = [name for name, ref in self._other_targets.items() if ref in dial_targets or ref in phones]
        other_phones = [name for name, ref in self._other_targets.items() if ref in phones and ref not in self._target_devices.values()]
        alternate_fields = {}
        for name, kinds, choices, custom, device_field in (
            ("target", ("speed_dial",), speed_dials, True, "target_device"),
            ("other_phone", ("blf",), other_phones, False, "target_device"),
            ("other_queue", ("queue_login", "queue_pause"), other_queues, False, "queue_device"),
            ("parking_target", ("park", "park_call"), None, True, None),
        ):
            active = [kind for kind in kinds if kind in functions]
            if not active or not (custom or choices):
                continue
            conditions = [{"field": "function", "operator": "in", "value": active}]
            if device_field in grouped_devices:
                conditions.append({"field": device_field, "operator": "not_exists"})
            key_fields[visible_optional(name, visible=conditions)] = (
                TextSelector() if choices is None else SelectSelector(
                    {"options": choices, "custom_value": custom, "mode": "dropdown"}))
            alternate_fields.update(dict.fromkeys(active, name))
        key_fields[visible_optional("label", visible={"field": "function", "operator": "exists"})] = TextSelector()
        schema = vol.Schema({
            vol.Optional("line"): section(vol.Schema(line_fields), {"collapsed": False}),
            vol.Optional("key"): section(vol.Schema(key_fields), {"collapsed": False}),
        })
        line = lines[0] if lines else {}
        key = dict(keys[0]) if keys else {}
        if "target" in key and key["function"] in alternate_fields:
            key[alternate_fields[key["function"]]] = key.pop("target")
        if key.get("target_device") in grouped_devices.get("queue_device", {}):
            key["queue_device"] = key.pop("target_device")
        return self.add_suggested_values_to_schema(schema, {"line": line, "key": key})

    def _quick_label(self, value):
        return self._option_label("physical_phone_quick_action", value)

    def _layout_text(self, selection, layout, manual, *, listed=False):
        labels = {}
        for pos in self._profile["capabilities"]["key_slots"]:
            slot = str(pos["slot"])
            labels[slot] = pos.get("label") or slot
            if pos.get("page") and pos.get("position"):
                labels[slot] = f"{self._quick_label('page')} {pos['page']} · {pos['position']}"
        own = {key["slot"] for key in manual}
        assigned = {key["slot"]: key for key in layout.keys}
        rows, free = [], 0
        for slot in selection["slots"]:
            if slot in own:
                continue
            if not (key := assigned.get(slot)):
                free += 1
                continue
            if listed:
                continue
            function = self._option_label("physical_phone_key_function", key["function"])
            rows.append(f"- {_plain(labels[slot])} · {_plain(key['label'])} · {function}")
        if free:
            rows.append(f"- {self._quick_label('free')} · {free}")
        if manual and not listed:
            kept = ", ".join(_plain(labels[key["slot"]]) for key in manual)
            rows.append(f"- {self._quick_label('manual')} · {kept}")
        if layout.conflicts:
            rows.append(f"- {self._quick_label('conflicts')} · {layout.conflicts}")
        for title, items in (("without", layout.removed), ("overflow", layout.overflow)):
            if not items:
                continue
            rows.append(f"\n**{self._quick_label(title)} · {len(items)}**")
            # Bound the form even if an entire address book is in the list.
            for item in items[:24]:
                rows.append(f"- {_plain(' · '.join(filter(None, (item.get('name') or item['id'], _address(item)))))}")
            if len(items) > 24:
                rows.append(f"- +{len(items) - 24}")
        return "\n".join(rows)

    def _quick_schema(self, schema, layout):
        action = favorites_action(self._draft, self._profile)
        ldap = "ldap" in self._profile["capabilities"].get("functions", ())
        if not (action or ldap) or self._accounts or self._current is None:
            return schema, ""
        entry = self._get_entry()
        self._quick_lines = {row["slot"]: owner for row in self._draft.get("lines", ())
                             if (owner := viewer_id(entry, row["endpoint_id"]))}
        if not self._quick_lines and action != "follow":
            return schema, ""
        selected = following(self._draft)
        fields, switch = {}, {"follow": "inherit_favorites", "copy": "copy_favorites"}.get(action)
        if switch:
            fields[vol.Optional(switch, default=bool(selected))] = BooleanSelector()
        if selected and selected.get("without"):
            fields[vol.Optional("reset_favorites", default=False)] = BooleanSelector()
        previous = self._draft.get("quick_keys") or {}
        self._quick_primary = previous.get("line", next(iter(self._quick_lines), ""))
        options = [{"value": slot, "label": f"{entry.subentries[owner].title} · {slot}"}
                   for slot, owner in self._quick_lines.items()]
        if len(options) > 1 and not selected:
            field = vol.Optional("quick_line", description={"suggested_value": self._quick_primary})
            if not ldap:
                field = visible_optional("quick_line", description=field.description,
                                         visible={"field": switch, "operator": "in", "value": [True]})
            fields[field] = SelectSelector({"options": options, "mode": "dropdown"})
        summary = ""
        if selected and layout is None:
            summary = self._option_label("physical_phone_accounts", "unavailable")
        elif selected:
            listed = self._favorite_rows is not None
            summary = self._layout_text(selected, layout, self._draft["keys"], listed=listed)
            if not listed:
                name = entry.subentries[selected["account"]].title
                summary = f"**{self._quick_label('active')} · {_plain(name)}**\n{summary}"
        # The switch comes right before the keys it fills.
        own = {k: v for k, v in schema.schema.items() if k.schema in {"key", "keys"}}
        lines = {k: v for k, v in schema.schema.items() if k not in own}
        return vol.Schema({**lines, **fields, **own}), summary

    def _review_quick(self, data, user_input, confirmation):
        action = user_input["quick_action"]
        # A submitted line can have moved or changed owner since the form opened.
        line = user_input.get("quick_line", self._quick_primary)
        proposed, selection, layout = preview_keys(self.hass, self._get_entry(), data, self._profile,
                                                   action, line, self._quick_lines.get(line))
        account = self._get_entry().subentries[selection["account"]].title
        preview = {"action": self._quick_label(action), "account": f"{_plain(account)} · {selection['line']}",
                   "layout": self._layout_text(selection, layout, data["keys"]),
                   "notice": self._quick_label(action + "_notice")}
        witness = selection, layout, preview
        if confirmation == witness:
            return self._validate_phone(proposed), None
        self._preview = user_input, witness
        return None, self.async_show_form(step_id="quick_preview", last_step=True,
            description_placeholders=preview, errors={"base": "phone_quick_changed"} if confirmation else {},
            data_schema=vol.Schema({vol.Required("confirm", default=True): BooleanSelector()}))

    async def async_step_quick_preview(self, user_input=None):
        values, witness = self._preview
        self._preview = None
        if self._current is None and "lines" not in values and "line" not in values:
            try:
                data = self._validate_phone()
                if user_input and user_input.get("confirm"):
                    data, preview = self._review_quick(data, values, witness)
                    if preview is not None:
                        return preview
                return self._store_inventory(data)
            except ValueError as err:
                return self.async_abort(reason=self._error(err))
        if not user_input or not user_input.get("confirm"):
            return await self.async_step_bindings()
        return await self.async_step_bindings(values, confirmation=witness)

    async def async_step_bindings(self, user_input=None, *, confirmation=None):
        if not provisioning_enabled(self._get_entry()):
            return self.async_abort(reason="phone_provisioning_disabled")
        errors = {}
        if self._current is not None and physical_binding_snapshot(self._current) != self._initial_bindings:
            self._initial_bindings = physical_binding_snapshot(self._current)
            self._draft = deepcopy(physical_phone_data(self._current))
            self._manifest = self._profile = None
            user_input = None
            errors["base"] = "invalid_phone_configuration"
        if self._profile is None:
            try:
                if not self._draft.get("catalog_origin"):
                    await self._manifest_for_form()
                self._profile, _templates = await self._profile_catalog().async_profile(
                    self._draft["profile_id"], **profile_selector(self._draft))
            except (ValueError, KeyError, TypeError, OSError, TimeoutError, ClientError):
                return self.async_abort(reason="phone_catalog_unavailable")
        if user_input is not None:
            try:
                lines, keys, without = self._canonical_bindings(user_input)
                if self._current is not None:
                    self._draft = physical_phone_data(self._current)
                self._draft.update(lines=lines, keys=keys)
                if (selection := self._draft.get("quick_keys")) and not following(self._draft):
                    copied = [key["slot"] for key in keys if key.pop("_converted", False)]
                    if copied:
                        self._draft["quick_keys"] = {**selection, "slots": copied}
                    else:
                        self._draft["quick_keys"] = {**selection, "mode": "directory", "slots": []}
                wanted = user_input.get("inherit_favorites", bool(following(self._draft)))
                if selected := following(self._draft):
                    if user_input.get("reset_favorites"):
                        entry = self._get_entry()
                        favorites = favorite_destinations(self.hass, entry, selected["account"])
                        self._draft["keys"] = [key for key in keys if reached(entry.runtime_data, key) not in favorites]
                        without = []
                    self._draft["quick_keys"] = {
                        **{name: value for name, value in selected.items() if name != "without"},
                        "slots": released_keys(physical_phone_data(self._current), self._draft, self._profile),
                        **({"without": without} if without else {})}
                    if not wanted:
                        user_input = {**user_input, "quick_action": "stop"}
                elif wanted or user_input.get("copy_favorites"):
                    # Resolve the current submission, including a first assignment
                    # or a replacement of the only line on this phone.
                    self._quick_lines = {row["slot"]: owner for row in lines
                                         if (owner := viewer_id(self._get_entry(), row["endpoint_id"]))}
                    if not self._quick_lines:
                        raise ValueError("phone_quick_unavailable")
                    if self._quick_primary not in self._quick_lines:
                        self._quick_primary = next(iter(self._quick_lines))
                    user_input = {**user_input, "quick_action": "follow" if wanted else "copy"}
                selected_line = user_input.get("quick_line")
                if selected_line and not user_input.get("quick_action") and selected_line != self._quick_primary:
                    if selected_line not in self._quick_lines or following(self._draft):
                        raise ValueError("phone_quick_changed")
                    self._draft["quick_keys"] = {**(selection or {"mode": "directory", "slots": []}),
                        "line": selected_line, "account": self._quick_lines[selected_line]}
                if any(line.get("endpoint_id") == CREATE_ACCOUNT for line in lines):
                    return await self.async_step_account()
                data = self._validate_phone()
                # Without its line there is nothing left to stop.
                if user_input.get("quick_action") and (user_input["quick_action"] != "stop" or following(data)):
                    data, preview = self._review_quick(data, user_input, confirmation)
                    if preview is not None:
                        return preview
                selected = {line["endpoint_id"] for line in data["lines"]}
                drafts = [value for identity, value in self._accounts.items() if identity in selected]
                if drafts:
                    validate_sip_account_namespace(self._get_entry(), [*self._phone_accounts().values(), *drafts])
                # The administrator may have paused on the bindings page.
                # Check every draft before writing even the first account.
                for account in drafts:
                    identity = account["endpoint_id"]
                    flow = self._account_flows[identity]
                    try:
                        flow._validate_person(account.get("person"))
                    except ValueError:
                        self._retry_account = identity
                        self._account_flow = self._account_flows.pop(identity)
                        draft = self._accounts.pop(identity)
                        draft.pop("person", None)
                        return self.async_show_form(step_id="account", last_step=False,
                            errors={"person": "invalid_account_person"}, data_schema=await flow._common_schema(draft=draft))
            except (ValueError, TypeError, KeyError, AttributeError) as error:
                errors["base"] = self._error(error)
            else:
                for account in drafts:
                    flow = self._account_flows[account["endpoint_id"]]
                    record = _add_phone_subentry(self.hass, self._get_entry(), data=account, title=account["name"],
                        draft=flow.account_draft)
                    flow.save_new_favorites(record)
                    allowed = flow._allow_external_calls
                    if allowed is not None:
                        from .account_records import phone_endpoint_id
                        from .account_policy import async_update_external_call_access

                        async_update_external_call_access(self.hass, self._get_entry(), phone_endpoint_id(record), allowed)
                if self._current is None:
                    return self._store_inventory(data)
                apply_account_bindings(self.hass, self._get_entry(), [(self._current, data)])
                return self.async_abort(reason="reconfigure_successful",
                                        description_placeholders=_provisioning_link(self._current))
        quick_layout, layout = "", None
        try:
            await self._load_selector_labels()
            retry_keys = user_input.get("keys") if errors.get("base") == "phone_key_line_required" else None
            layout = self._followed_layout()
            schema = self._binding_schema(layout, retry_keys=retry_keys)
            schema, quick_layout = self._quick_schema(schema, layout)
        except ValueError as error:
            errors["base"] = self._error(error)
            schema = vol.Schema({})
        # A phone that already follows its account is saved from here. A review comes first for the others.
        return self.async_show_form(step_id="bindings", errors=errors, data_schema=schema, last_step=layout is not None,
            description_placeholders={"max_lines": str(self._profile["capabilities"]["max_lines"]),
                                      "quick_layout": quick_layout,
                                      "max_keys": str(len(self._profile["capabilities"].get("key_slots", [])))})

    async def async_step_account(self, user_input=None):
        if not provisioning_enabled(self._get_entry()):
            return self.async_abort(reason="phone_provisioning_disabled")
        from ...core.codec_capabilities import preload_codec_capabilities

        await self.hass.async_add_executor_job(preload_codec_capabilities)
        if self._account_flow is None:
            from .phone_flow import PhoneSubentryFlowHandler
            self._account_flow = PhoneSubentryFlowHandler()
            self._account_flow.hass = self.hass
            self._account_flow._get_entry = self._get_entry
        errors = {}
        if user_input is not None:
            data, errors = await self._account_flow.async_normalized_account(user_input)
            if not errors:
                try:
                    endpoint_from_data(self._get_entry(), data)
                    validate_sip_account_namespace(self._get_entry(), [
                        *self._phone_accounts().values(), *self._accounts.values(), data])
                except ValueError:
                    errors["base"] = "phone_alias_conflict"
            if not errors:
                self._accounts[data["endpoint_id"]] = data
                self._account_flows[data["endpoint_id"]] = self._account_flow
                for line in self._draft["lines"]:
                    if line.get("endpoint_id") == (self._retry_account or CREATE_ACCOUNT):
                        line["endpoint_id"] = data["endpoint_id"]
                        if self._retry_account is None:
                            break
                self._retry_account = None
                self._account_flow = None
                if any(line.get("endpoint_id") == CREATE_ACCOUNT for line in self._draft["lines"]):
                    return await self.async_step_account()
                return await self.async_step_bindings()
        return self.async_show_form(step_id="account", errors=errors, last_step=False,
            data_schema=await self._account_flow._common_schema(errors))


class DiscoveredPhoneEditor(PhysicalPhoneSubentryFlowHandler):
    """Reuse the editor in a discovery card without a second pending flow."""

    def __init__(self, parent, entry, candidate):
        super().__init__()
        self._parent = parent
        self._entry = entry
        self._candidate = candidate
        self.hass = parent.hass
        self.context = {**parent.context, "source": SOURCE_USER}

    def _get_entry(self):
        return self._entry

    def _candidate_error(self, mac=None):
        entry, candidate, error = self._parent._observed_phone_candidate()
        if error:
            return error
        if entry is not self._entry or candidate is not self._candidate:
            return "phone_discovery_expired"
        if not provisioning_enabled(entry):
            return "phone_provisioning_disabled"
        if mac is not None and re.sub(r"[:-]", "", str(mac)).lower() != candidate.mac:
            return "invalid_phone_discovery"
        return None

    async def async_step_user(self, user_input=None):
        mac = user_input.get("mac") if isinstance(user_input, dict) else None
        if error := self._candidate_error(mac):
            return self.async_abort(reason=error)
        result = await super().async_step_user(user_input)
        if result.get("type") == "form" and (error := self._candidate_error()):
            return self.async_abort(reason=error)
        return result

    def _store_inventory(self, data):
        if error := self._candidate_error(data.get("mac")):
            return self.async_abort(reason=error)
        from .phone_enrollment import arm_dhcp_enrollment

        # A family-only DHCP proposal requires the admin to choose an exact
        # model. A previously observed SIP device retains its own PnP binding.
        arm_dhcp_enrollment(self.hass, data, allow_family=not self._candidate.last_pnp)
        return super()._store_inventory(data)

    def async_show_form(self, *, step_id, **kwargs):
        return self._parent.async_show_form(step_id="phone_" + step_id, **kwargs)

    def async_abort(self, **kwargs):
        return self._parent.async_abort(**kwargs)

    def async_create_entry(self, *, title, data, unique_id=None, **kwargs):
        record = ConfigSubentry(subentry_type=PHYSICAL_PHONE_SUBENTRY_TYPE, title=title, data=data, unique_id=unique_id)
        self.hass.config_entries.async_add_subentry(self._entry, record)
        return self.async_abort(reason="phone_configured", description_placeholders=_provisioning_link(record))
