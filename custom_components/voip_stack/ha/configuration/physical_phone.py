# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Physical SIP inventory and line bindings, independent of logical endpoints."""

from __future__ import annotations

from .device_identifiers import device_identifier_values
from .managed_phones import MANAGED_ACCOUNT_ID
from copy import deepcopy
from dataclasses import replace
import json
import re
import secrets
from types import MappingProxyType
from urllib.parse import quote, urlsplit

from homeassistant.config_entries import ConfigSubentry

PHYSICAL_PHONE_SUBENTRY_TYPE = "physical_phone"
PHYSICAL_LINE_TRANSPORTS = ("udp", "tcp")
CONF_PHONE_PROVISIONING = "phone_provisioning"
PHONE_PROVISIONING_PATH = "/api/voip/"
PHONE_PROVISIONING_CHANGED = "voip_stack.physical_phone_changed"
KEY_FUNCTIONS = frozenset({"line", "speed_dial", "blf", "queue_login", "queue_pause", "park", "park_call", "directory",
                           "direct_number"})
# Discovery runs before the catalog is available. The catalog contract test
# checks these labels against every installable Fanvil profile.
FANVIL_MODELS = {
    label.lower().replace(" ", "-"): label
    for label in (
        "H2U", "H2U V2", "H3", "H3W", "H5", "H5W", "H6W", "i12", "i20S", "i30",
        "i60", "i61", "i62", "i63", "i64", "V50G", "V61G", "V61W", "V62", "V62G", "V62W",
        "V62 Pro", "V63", "V64", "V65", "V66", "V67", "W610W", "W611W", "W620W",
        "X1S", "X1SG", "X1SP", "X2", "X210", "X210i", "X2P", "X3G", "X3S", "X3SG",
        "X3SG Pro", "X301", "X301G", "X301W", "X303", "X303G", "X303W",
        "X3SP", "X3SW", "X3U", "X3U Pro", "X4", "X4G", "X4SG", "X4U", "X5S",
        "X5U", "X6", "X6U", "X7", "X7A", "X7C",
    )
}


def phone_candidate_name(vendor, model):
    """Format an advertised model for HA without changing the identity on the wire."""
    brand = str(vendor or "").strip()
    brand = {"snom": "Snom", "fanvil": "Fanvil", "yealink": "Yealink",
             "grandstream": "Grandstream", "gigaset": "Gigaset"}.get(brand.casefold(), brand)
    model = str(model or "").strip()
    if brand and model.casefold().startswith(brand.casefold()):
        model = model[len(brand):].lstrip(" -_")
    return " ".join(part for part in (brand, model) if part)


def physical_phone_model(profile_id):
    """Display verified model labels without guessing other model names."""
    vendor, _, model = profile_id.partition("/")
    if vendor == "yealink":
        return model.upper()
    if profile_id == "snom/PA1plus":
        return "PA1+"
    return FANVIL_MODELS.get(model, model) if vendor == "fanvil" else model


def matches_announced_model(declared_vendor, declared_model, vendor, model):
    """Strip the manufacturer's own prefix only after confirming the vendor."""
    def normalized(value):
        return re.sub(r"[ _-]", "", str(value or "").casefold())

    brand = normalized(declared_vendor)
    if not brand or normalized(vendor) != brand:
        return False

    def product(value):
        name = normalized(value).removeprefix(brand)
        if brand == "yealink" and name.startswith(("sipt", "sipcp", "sipax")):
            return name.removeprefix("sip")
        if brand == "snom" and name == "pa1+":
            return "pa1plus"
        return name

    announced = product(model)
    return bool(announced) and announced == product(declared_model)


def matches_announced_profile(profile, vendor, model):
    """Use complete model names and the profile's declared SIP aliases."""
    spec = profile.get("capabilities", {}).get("resync")
    aliases = spec.get("models") if isinstance(spec, dict) and spec.get("method") == "sip_check_sync" else None
    names = [profile["model"]]
    if isinstance(aliases, list):
        names.extend(alias for alias in aliases if isinstance(alias, str))
    return any(matches_announced_model(profile["vendor"], name, vendor, model) for name in names)


def discovery_enabled(entry) -> bool:
    """Listen for phone announcements independently of file provisioning."""
    return bool(entry and entry.data.get(CONF_PHONE_PROVISIONING, {}).get("discovery_enabled", True))


def sync_capability(phone, profile):
    # Only an installed integration can opt into device registration. A remote
    # catalog can limit URL length, but cannot open a registration namespace.
    spec = profile.get("capabilities", {}).get("resync")
    if (phone.get("catalog_origin") and phone["profile_id"] == profile.get("id")
            and isinstance(spec, dict) and spec.get("method") == "sip_check_sync"
            and len(phone["lines"]) <= 1 and spec.get("standby_registration") is True
            and isinstance(spec.get("user_agent"), str) and spec["user_agent"]
            and isinstance(spec.get("models"), list) and spec["models"]
            and all(isinstance(model, str) and model for model in spec["models"])):
        return spec
    return None


def validate_sync_capability(phone, profile):
    """Do not downgrade a malformed managed profile to ordinary file delivery."""
    spec = profile.get("capabilities", {}).get("resync")
    managed = sync_capability(phone, profile)
    if (phone.get("catalog_origin") and isinstance(spec, dict)
            and spec.get("method") == "sip_check_sync" and not managed):
        if len(phone["lines"]) > 1:
            raise ValueError("phone_line_unsupported")
        raise ValueError("phone_profile_not_ready")
    return managed


def provisioning_enabled(entry) -> bool:
    return bool(entry and entry.data.get(CONF_PHONE_PROVISIONING, {}).get("enabled", False))


def physical_phone_subentries(entry):
    return [item for item in entry.subentries.values() if item.subentry_type == PHYSICAL_PHONE_SUBENTRY_TYPE]


def physical_phone_records(entry):
    return {physical_phone_id(item): physical_phone_data(item) for item in physical_phone_subentries(entry)}


def physical_phone_id(subentry):
    unique = str(subentry.unique_id or "")
    return unique.removeprefix("physical_phone:") if unique.startswith("physical_phone:") else unique or str(subentry.data.get("phone_id") or "")


def physical_phone_data(subentry):
    return {**subentry.data, "phone_id": physical_phone_id(subentry)}


def provisioning_panel_route(subentry: ConfigSubentry) -> str:
    """Link to the admin panel using only the public inventory identity."""
    return "voip-stack-provisioning/" + quote(physical_phone_id(subentry), safe="")


def draft_physical_subentry(data=None, *, previous=None, title=""):
    """Allocate one native ID and retain it throughout an inventory draft."""
    data = dict(data or {})
    record = previous or ConfigSubentry(subentry_type=PHYSICAL_PHONE_SUBENTRY_TYPE,
        title=title, unique_id=None, data=MappingProxyType({}))
    identity = physical_phone_id(record) or record.subentry_id
    data.pop("phone_id", None)
    data.setdefault("provisioning_token", record.data.get("provisioning_token") or secrets.token_urlsafe(32))
    return replace(record, data=MappingProxyType(data), title=title or str(data.get("name") or record.title),
        unique_id=record.unique_id or "physical_phone:" + identity)


def physical_phone_identity_updates(entry):
    """Preflight every native identity before the entry migration writes any."""
    updates, seen = [], set()
    for record in physical_phone_subentries(entry):
        identity = physical_phone_id(record)
        legacy = str(record.data.get("phone_id") or "")
        if not identity or identity in seen or (legacy and identity != legacy):
            from .account_records import PhoneIdentityConflict
            raise PhoneIdentityConflict(record.title, identity, legacy, subentry_id=record.subentry_id)
        seen.add(identity)
        data = {key: value for key, value in record.data.items() if key != "phone_id"}
        unique = record.unique_id or "physical_phone:" + identity
        if data != record.data or unique != record.unique_id:
            updates.append((record, unique, data))
    return tuple(updates)


def canonical_physical_keys(keys):
    return sorted(deepcopy(keys), key=lambda key: int(key["slot"]))


def reorder_physical_keys(keys, order):
    by_slot = {key["slot"]: key for key in keys}
    positions = sorted(by_slot, key=int)
    if (not isinstance(order, list) or len(order) != len(positions)
            or any(not isinstance(slot, str) for slot in order)
            or set(order) != set(positions) or len(set(order)) != len(order)):
        raise ValueError("invalid_phone_key_order")
    return canonical_physical_keys([{**by_slot[source], "slot": destination}
        for destination, source in zip(positions, order, strict=True)])


def normalize_physical_phone(data, *, previous=None):
    """Validate a configuration draft without adopting endpoint device IDs."""
    old = previous or {}
    address = data.get("provisioning_address", old.get("provisioning_address", ""))
    if address not in ("", "local", "internet"):
        raise ValueError("invalid_phone_address")
    mac = re.sub(r"[:-]", "", str(data.get("mac") or old.get("mac") or "")).lower()
    if not re.fullmatch(r"[0-9a-f]{12}", mac):
        raise ValueError("invalid_phone_mac")
    name = str(data.get("name") or "").strip()
    profile = str(data.get("profile_id") or "").strip()
    if not name or len(name) > 100 or not re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", profile):
        raise ValueError("invalid_phone_profile")
    origin = data.get("catalog_origin", old.get("catalog_origin", ""))
    revision = data.get("catalog_revision", old.get("catalog_revision", ""))
    if origin and (not re.fullmatch(r"[a-z][a-z0-9_]*", origin)
                   or not re.fullmatch(r"[0-9a-f]{64}", revision)):
        raise ValueError("invalid_phone_profile")
    lines = deepcopy(data.get("lines") or [])
    keys = deepcopy(data.get("keys") or [])
    if not isinstance(lines, list) or len(lines) > 64 or not isinstance(keys, list) or len(keys) > 256:
        raise ValueError("invalid_phone_bindings")
    slots = set()
    for line in lines:
        slot = str(line.get("slot") or "")
        if not slot.isascii() or not slot.isdigit() or int(slot) < 1 or slot in slots or not line.get("endpoint_id"):
            raise ValueError("invalid_phone_line")
        slots.add(slot)
        line["slot"] = slot
        line["endpoint_id"] = str(line["endpoint_id"])
    seen_keys = set()
    for key in keys:
        key["slot"] = str(key.get("slot") or "")
        key["line"] = str(key.get("line") or "1")
        if (not key["slot"].isascii() or not key["slot"].isdigit() or int(key["slot"]) < 1
                or key["slot"] in seen_keys or key.get("function") not in KEY_FUNCTIONS
                or key["line"] not in slots):
            raise ValueError("invalid_phone_key")
        seen_keys.add(key["slot"])
        key["target"] = str(key.get("target") or "").strip()
        key["label"] = str(key.get("label") or "").strip()
        if len(key["target"]) > 512 or len(key["label"]) > 100:
            raise ValueError("invalid_phone_key")
    person = str(data.get("person", old.get("person")) or "")
    if person and not re.fullmatch(r"person\.[a-z0-9_]+", person):
        raise ValueError("invalid_phone_person")
    admin_username = str(data.get("admin_username", old.get("admin_username", "")) or "").strip()
    admin_password = str(data.get("admin_password") or old.get("admin_password") or "") if admin_username else ""
    if (len(admin_username) > 128 or ":" in admin_username or len(admin_password) > 512
            or any(ord(char) < 32 or ord(char) == 127 for char in admin_username + admin_password)):
        raise ValueError("invalid_phone_admin_credentials")
    # Confirmation of the running Yealink setting belongs to this handset only.
    same_handset = not old or (old.get("mac", mac) == mac and old.get("profile_id", profile) == profile)
    confirmed = same_handset and data.get("yealink_check_sync", old.get("yealink_check_sync")) is True
    return {
        "schema_version": 1,
        **({"yealink_check_sync": confirmed} if confirmed or "yealink_check_sync" in old else {}),
        **({"provisioning_address": address} if address else {}),
        "phone_id": str(old.get("phone_id") or data.get("phone_id") or physical_phone_id(draft_physical_subentry())),
        "mac": mac, "name": name, "profile_id": profile,
        "host": str(data.get("host", old.get("host", "")) or ""),
        "area_id": data.get("area_id") or None, "person": person,
        "lines": lines, "keys": canonical_physical_keys(keys),
        "follow_ha_language": bool(data.get("follow_ha_language", True)),
        "language": str(data.get("language") or old.get("language") or ""),
        "catalog_commit": "" if origin else str(data.get("catalog_commit") or old.get("catalog_commit") or ""),
        **({"catalog_origin": origin, "catalog_revision": revision,
            "catalog_model": data.get("catalog_model", old.get("catalog_model", ""))}
           if origin or old.get("catalog_origin") else {}),
        "provisioning_token": str(old.get("provisioning_token") or secrets.token_urlsafe(32)),
        "enabled": bool(data.get("enabled", True)),
        "admin_username": admin_username, "admin_password": admin_password,
    }


def sync_physical_phone_devices(hass, entry):
    from homeassistant.helpers import device_registry as dr
    from .const import DOMAIN

    from homeassistant.helpers import area_registry as ar

    devices = dr.async_get(hass)
    areas = ar.async_get(hass)
    for subentry in physical_phone_subentries(entry):
        data = physical_phone_data(subentry)
        vendor = str(data["profile_id"]).split("/", 1)[0]
        mac = ":".join(data["mac"][i:i + 2] for i in range(0, 12, 2))
        devices.async_get_or_create(
            config_entry_id=entry.entry_id, config_subentry_id=subentry.subentry_id,
            identifiers={(DOMAIN, "physical_phone:" + data["phone_id"])},
            configuration_url="homeassistant://" + provisioning_panel_route(subentry),
            connections={(dr.CONNECTION_NETWORK_MAC, mac)}, name=data["name"],
            manufacturer=vendor.title(), model=data.get("catalog_model") or physical_phone_model(data["profile_id"]),
            suggested_area=area.name if (area := areas.async_get_area(data.get("area_id"))) else None,
        )


def physical_phone_for_device(hass, entry, device_id):
    from homeassistant.helpers import device_registry as dr
    from .const import DOMAIN

    device = dr.async_get(hass).async_get(str(device_id))
    if device is None:
        return None
    records = physical_phone_records(entry)
    return next((records[value.removeprefix("physical_phone:")] for value in device_identifier_values(device, DOMAIN)
                 if value.startswith("physical_phone:")
                 and value.removeprefix("physical_phone:") in records), None)


def physical_line_endpoint(runtime, phone, *, line_id="", call_id=""):
    """Choose only an unambiguous existing logical account binding."""
    lines = phone["lines"]
    if line_id:
        lines = [line for line in lines if line["slot"] == str(line_id)]
    endpoints = [runtime.endpoints.get(line["endpoint_id"]) for line in lines]
    endpoints = list({endpoint.endpoint_id: endpoint for endpoint in endpoints if endpoint is not None}.values())
    if call_id:
        endpoints = [endpoint for endpoint in endpoints if endpoint.active_call_id == call_id
                     or (runtime.sip is not None
                         and runtime.sip.is_terminated_for_endpoint(call_id, endpoint.endpoint_id))]
    if len(endpoints) != 1:
        raise ValueError("phone_line_selection_required")
    return endpoints[0]


def account_physical_bindings(entry, endpoint_id):
    """Return the inverse view of canonical physical lines, never another store."""
    return [{"phone_id": phone["phone_id"], "slot": line["slot"],
             "transport": str(line.get("transport") or "udp")}
            for phone in physical_phone_records(entry).values() for line in phone["lines"]
            if line["endpoint_id"] == endpoint_id]


def account_physical_bindings_form_rows(rows, *, options=None):
    """Keep the binding wire value separate from its server-derived row label."""
    labels = {option["value"]: option["label"] for option in options or ()}
    result = []
    for row in rows:
        binding = json.dumps([str(row["phone_id"]), str(row["slot"])], separators=(",", ":"))
        form = {"binding": binding}
        if row["slot"] != MANAGED_ACCOUNT_ID:
            form["transport"] = str(row.get("transport") or "udp")
        if binding in labels:
            form["_label"] = labels[binding]
        result.append(form)
    return result


def account_physical_bindings_from_form(rows):
    if not isinstance(rows, list):
        raise ValueError("invalid_phone_bindings")
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("invalid_phone_bindings")
        if "binding" in row:
            if set(row) - {"binding", "transport", "_label"}:
                raise ValueError("invalid_phone_bindings")
            try:
                pair = json.loads(row["binding"])
            except (TypeError, ValueError) as error:
                raise ValueError("invalid_phone_bindings") from error
            if not isinstance(pair, list) or len(pair) != 2 or any(not isinstance(value, str) for value in pair):
                raise ValueError("invalid_phone_bindings")
            result.append({"phone_id": pair[0], "slot": pair[1], "transport": str(row.get("transport") or "udp")})
        elif set(row) <= {"phone_id", "slot", "transport", "_label"} and {"phone_id", "slot"} <= set(row):
            result.append({key: value for key, value in row.items() if key != "_label"})
        else:
            raise ValueError("invalid_phone_bindings")
    return result


async def async_account_physical_binding_options(hass, entry, endpoint_id):
    """Describe only generated, unoccupied positions of each pinned profile."""
    records = physical_phone_records(entry)
    choices = []
    def existing(phone):
        for line in phone["lines"]:
            if line["endpoint_id"] == endpoint_id:
                add(phone, line["slot"])

    def add(phone, slot):
        row, = account_physical_bindings_form_rows([{"phone_id": phone["phone_id"], "slot": slot}])
        choices.append({"value": row["binding"], "label": f"{phone['name']} ({slot})"})

    if not records or not provisioning_enabled(entry):
        for phone in records.values():
            existing(phone)
        return choices
    from aiohttp import ClientError
    from ..runtime.entry import phone_profile_catalog
    from ..runtime.phone_profile_catalog import profile_selector
    owner = getattr(getattr(entry, "runtime_data", None), "physical_phones", None)
    catalog = getattr(owner, "catalog", None) or phone_profile_catalog(hass)
    limits = {}
    for phone in records.values():
        selector = profile_selector(phone)
        key = phone["profile_id"], tuple(selector.items())
        if key not in limits:
            try:
                profile, _templates = await catalog.async_profile(phone["profile_id"], **selector)
            except ValueError:
                if not phone.get("catalog_origin"):
                    raise
                limits[key] = None
            except (ClientError, OSError):
                # The account stays editable while the public catalog cannot be reached.
                limits[key] = None
            else:
                limits[key] = int(profile["capabilities"]["max_lines"])
        if limits[key] is None:
            # An unavailable profile cannot authorize new positions.
            existing(phone)
            continue
        occupied = {line["slot"] for line in phone["lines"] if line["endpoint_id"] != endpoint_id}
        for slot in range(1, limits[key] + 1):
            if str(slot) not in occupied:
                add(phone, str(slot))
    return choices


def readable_form_choices(options, reserved_labels=None):
    # HA previews the raw field value immediately after Add, before a trip to
    # the server. Resolve these labels only against this open form's inventory.
    # A validation retry may remove the first of two identically named devices.
    # Never let its previous selection resolve to the remaining device.
    if reserved_labels is None:
        reserved_labels = {}
    by_label = {}
    for option in options:
        label = option["label"]
        number = 1
        while label in reserved_labels and reserved_labels[label] != option["value"]:
            number += 1
            label = f"{option['label']} #{number}"
        reserved_labels[label] = by_label[label] = option["value"]
    return by_label


def account_physical_bindings_selector(entry, *, options=None, show_transport=True, reserved_labels=None):
    from homeassistant.helpers.selector import ObjectSelector, SelectSelector

    if options is None:
        options = [{"value": row["binding"], "label": phone["name"] + " (" + line["slot"] + ")"}
            for phone in physical_phone_records(entry).values() for line in phone["lines"]
            for row in account_physical_bindings_form_rows([{"phone_id": phone["phone_id"], "slot": line["slot"]}])]
    by_label = readable_form_choices(options, reserved_labels)
    labels = {binding: label for label, binding in by_label.items()}

    class CompatibleBindingsSelector(ObjectSelector):
        def display_rows(self, rows):
            return [{**row, "binding": labels[row["binding"]]}
                    for row in account_physical_bindings_form_rows(rows)]

        def __call__(self, data):
            from voluptuous import Invalid
            try:
                if not isinstance(data, list):
                    raise ValueError
                decoded = [{**item, "binding": by_label.get(item["binding"], item["binding"])}
                           if isinstance(item, dict) and "binding" in item else item for item in data]
                rows = account_physical_bindings_from_form(decoded)
                super().__call__(self.display_rows(rows))
            except (KeyError, TypeError, ValueError) as error:
                raise Invalid("invalid_phone_bindings") from error
            return account_physical_bindings_form_rows(rows, options=options)

    fields = {
        "binding": {"required": True, "selector": SelectSelector({"options": list(by_label)})},
    }
    if show_transport:
        fields["transport"] = {"selector": SelectSelector({"options": list(PHYSICAL_LINE_TRANSPORTS)})}
    return CompatibleBindingsSelector({"multiple": True, "label_field": "binding",
        "translation_key": "account_physical_bindings", "fields": fields})


def apply_account_bindings(hass, entry, prepared):
    """Publish prevalidated physical drafts without an intervening await."""
    for subentry, data in prepared:
        # A catalog await may span an identity edit, a first download or token rotation.
        updated = {**subentry.data, "lines": data["lines"], "keys": data["keys"]}
        if data.get("quick_keys"):
            updated["quick_keys"] = data["quick_keys"]
        else:
            updated.pop("quick_keys", None)
        hass.config_entries.async_update_subentry(entry, subentry, data=updated)


def provisioning_base_url(hass, entry, *, config=None, address=""):
    """Resolve the same validated URL for saved and provisional configuration."""
    if config is None:
        config = entry.data.get(CONF_PHONE_PROVISIONING, {})
    if address not in ("", "local", "internet"):
        raise ValueError("invalid_phone_address")
    value = "" if address else str(config.get("base_url") or "").strip().rstrip("/")
    if not value:
        from homeassistant.helpers.network import NoURLAvailableError, get_url
        try:
            if address:
                value = get_url(hass, allow_cloud=False, allow_internal=address == "local",
                                allow_external=address == "internet", allow_ip=True).rstrip("/")
            else:
                value = get_url(hass, allow_cloud=False,
                    require_ssl=not config.get("allow_insecure_http", False)).rstrip("/")
        except NoURLAvailableError:
            raise ValueError("phone_provisioning_url_unavailable") from None
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme in {"http", "https"} and parsed.hostname
                 and parsed.username is None and parsed.password is None
                 and not parsed.query and not parsed.fragment
                 and (parsed.port is None or 1 <= parsed.port <= 65535)
                 and (parsed.scheme == "https" or (address != "internet" and config.get("allow_insecure_http", False))))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("phone_provisioning_url_invalid")
    return value


def _declared_slots(phone, *, owned=False):
    keys = {str(key["slot"]) for key in phone.get("keys", ())}
    if owned and (selection := phone.get("quick_keys")) and selection["mode"] == "follow":
        keys.update(selection["slots"])
    return {"keys": sorted(keys),
            "lines": {str(line["slot"]): [str(line["endpoint_id"])] for line in phone.get("lines", ())}}


def validate_slot_removal(previous, proposed, profile, footprint=None):
    """Validate administrative removal against only the slots HA already owns."""
    owned = footprint if footprint is not None else _declared_slots(previous or proposed, owned=True)
    active = _declared_slots(proposed)
    retired = {"keys": sorted(set(owned.get("keys", ())) - set(active["keys"])),
               "lines": sorted(set(owned.get("lines", {})) - set(active["lines"]))}
    caps = profile["capabilities"]
    if ((previous and previous.get("mac") != proposed.get("mac") and any(owned.values()))
            or owned.get("mac", proposed.get("mac")) != proposed.get("mac")):
        raise ValueError("phone_owned_mac_change_unsupported")
    declared_keys = {str(item["slot"]) for item in caps.get("key_slots", ())}
    if (set(owned.get("keys", ())) - declared_keys
            or any(not str(slot).isdigit() or not 1 <= int(slot) <= int(caps["max_lines"])
                   for slot in owned.get("lines", {}))):
        raise ValueError("phone_retired_slot_unsupported")
    for kind, capability in (("keys", "clear_keys"), ("lines", "disable_lines")):
        if retired[kind] and caps.get(capability) is not True:
            raise ValueError("phone_" + capability + "_unsupported")
    if any(str(key["slot"]) in retired["keys"] and key.get("clearable") is False
           for key in caps.get("key_slots", ())):
        raise ValueError("phone_clear_keys_unsupported")
    return retired
