# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Validate a configured handset and render the files in its verified vendor bundle."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import re
from xml.etree import ElementTree

from jinja2 import DictLoader, StrictUndefined
from jinja2.sandbox import SandboxedEnvironment, safe_range

from ..configuration.profile_keys import key_event_package
from ...core.utilities.profile_path import safe_profile_path

# Common data contract adapted from our MIT-licensed phone profile reference.
def normalized_context(context: dict) -> dict:
    """Fill only documented optional fields; required values remain required."""
    c = deepcopy(context)
    p = c.setdefault("physical", {})
    p.setdefault("language", "")
    p.setdefault("language_code", "")
    p.setdefault("time_zone", "")
    c.setdefault("lines", [])
    c.setdefault("keys", [])
    retired = c.setdefault("retired", {})
    if not isinstance(retired, dict) or set(retired) - {"keys", "lines"}:
        raise ValueError("invalid_retired_slots")
    for kind in ("keys", "lines"):
        retired.setdefault(kind, [])
    for line in c["lines"]:
        for key, default in {
            "auth_username": "",
            "display_name": "",
            "expires": 3600,
            "outbound_proxy": "",
        }.items():
            line.setdefault(key, default)
    for key in c["keys"]:
        for field, default in {
            "dial_target": "",
            "subscription_target": "",
            "pickup_target": "",
            "event_package": "dialog",
            "label": "",
        }.items():
            key.setdefault(field, default)
    ldap = c.setdefault("directory", {}).setdefault("ldap", {})
    for key, default in {
        "mode": "plain",
        "host": "",
        "port": 389,
        "base_dn": "",
        "bind_dn": "",
        "password": "",
        "name_filter": "",
        "number_filter": "",
        "name_attributes": "cn sn displayName",
        "number_attributes": "telephonenumber mobile",
        "display_name": "LDAP",
        "display_attribute": "displayName",
    }.items():
        ldap.setdefault(key, default)
    c.setdefault("provisioning", {}).setdefault("url", "")
    return c


def validate_context(profile: dict, context: dict) -> dict:
    """Validate projection bounds before rendering; never trim a route or label."""
    c = normalized_context(context)
    if "profile_options" in profile:
        c["profile_options"] = deepcopy(profile["profile_options"])
    caps = profile["capabilities"]
    if not re.fullmatch(r"[0-9a-f]{12}", c["physical"]["mac"]):
        raise ValueError("physical.mac must be twelve lowercase hex digits")
    time_zone = c["physical"]["time_zone"]
    time_zones = caps.get("time_zones", {})
    if not isinstance(time_zone, str) or not isinstance(time_zones, dict):
        raise ValueError("invalid time zone mapping")
    if time_zone and not isinstance(time_zones.get(time_zone), dict):
        raise ValueError("time zone has no declared vendor mapping")
    # Vendor clock data is owned by the verified profile, never by the caller.
    c["clock"] = deepcopy(time_zones[time_zone]) if time_zone else {}
    c["dnd_sync"] = caps.get("dnd_sync") is True
    ldap = c["directory"]["ldap"]
    modes = caps.get("ldap_modes", ["plain"])
    if (not isinstance(modes, list) or any(not isinstance(mode, str) or mode not in {"plain", "ldaps"} for mode in modes)
            or not isinstance(ldap["mode"], str) or ldap["mode"] not in {"plain", "ldaps"}
            or (ldap["host"] and ldap["mode"] not in modes)
            or (ldap.get("tls") and ldap["mode"] != "ldaps")):
        raise ValueError("phone_ldap_mode_unsupported")

    def strings(value) -> None:
        if isinstance(value, str) and any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
            raise ValueError("control character in configuration input")
        if isinstance(value, dict):
            for item in value.values():
                strings(item)
        elif isinstance(value, list):
            for item in value:
                strings(item)

    strings(c)
    slots = []
    for line in c["lines"]:
        if "mailbox_code" in line and (not isinstance(line["mailbox_code"], str)
                or not re.fullmatch(r"(?:mailbox|\*[0-9]{1,8})?", line["mailbox_code"])):
            raise ValueError("invalid_mailbox_codes")
        slot = line["slot"]
        if type(slot) is not int or not 1 <= slot <= caps["max_lines"] or slot in slots:
            raise ValueError("line slot outside the projection or duplicated")
        slots.append(slot)
        if not line["username"] or not line["password"] or not line["server"]:
            raise ValueError("SIP username, password and server are required")
        if type(line["port"]) is not int or not 1 <= line["port"] <= 65535:
            raise ValueError("invalid SIP port")
        if line["transport"] not in ("udp", "tcp", "tls"):
            raise ValueError("unsupported SIP transport")
        if profile["vendor"] == "snom" and line["auth_username"] not in ("", line["username"]):
            raise ValueError("this Snom subset requires auth username equal to SIP username")
    key_caps = {k["slot"]: k for k in caps["key_slots"]}
    seen = set()
    for key in c["keys"]:
        slot = key["slot"]
        if slot not in key_caps or slot in seen:
            raise ValueError("unknown or duplicated key slot")
        seen.add(slot)
        bound = key_caps[slot]
        if key["function"] not in bound["functions"]:
            raise ValueError("unsupported key function")
        if type(key["line"]) is not int or key["line"] not in slots:
            raise ValueError("key must reference a configured line")
        for name in ("dial_target", "subscription_target", "pickup_target"):
            if len(key.get(name, "").encode()) > bound["max_value_bytes"]:
                raise ValueError("key target exceeds byte limit")
        if len(key["label"].encode()) > bound["max_label_bytes"]:
            raise ValueError("key label exceeds byte limit")
        if key["function"] != "line" and not key["dial_target"]:
            raise ValueError("key dial target is required")
        if key["subscription_target"] and key["subscription_target"] != key["dial_target"]:
            raise ValueError("this subset requires one common dial and subscription target")
        dialog_key = bool(key_event_package(key["function"]))
        if key["event_package"] != "dialog" and (dialog_key or key["event_package"] != ""):
            raise ValueError("only the dialog event package is mapped")
        if key["pickup_target"] and not (profile["vendor"] == "yealink"
                or (profile["vendor"] == "fanvil" and caps.get("separate_pickup_target") is True
                    and key["function"] == "blf")):
            raise ValueError("separate pickup target is not mapped for this subset")
    for kind, feature, allowed, active in (
        ("keys", "clear_keys", set(key_caps), seen),
        ("lines", "disable_lines", {str(slot) for slot in range(1, caps["max_lines"] + 1)},
         {str(slot) for slot in slots}),
    ):
        retired = c["retired"][kind]
        if (not isinstance(retired, list)
                or any(not isinstance(slot, str) or not re.fullmatch(r"[1-9][0-9]*", slot)
                       or slot not in allowed for slot in retired)
                or len(set(retired)) != len(retired)):
            raise ValueError(f"invalid_retired_{kind}")
        if set(retired) & active:
            raise ValueError(f"retired_{kind}_still_active")
        if retired and caps.get(feature, False) is not True:
            raise ValueError(f"profile_{feature}_unsupported")
    if first := caps.get("complete_key_range_start"):
        # A partial dynamic VPK sequence can delete subsequent handset keys.
        required = {slot for slot in key_caps if int(slot) >= int(first)}
        selected = seen.union(c["retired"]["keys"])
        if selected.intersection(required) and not required <= selected:
            raise ValueError("phone_key_unsupported")
    if any(key_caps[slot].get("clearable") is False for slot in c["retired"]["keys"]):
        raise ValueError("profile_clear_keys_unsupported")
    if c["physical"]["language"] not in ("", *caps["languages"].values()):
        raise ValueError("language has no declared vendor mapping")
    if c["directory"]["ldap"]["host"] and "ldap" not in caps["functions"]:
        raise ValueError("LDAP is not mapped for this subset")
    if not c["lines"] and c["directory"]["ldap"]["host"]:
        raise ValueError("unassigned hardware configuration cannot include LDAP credentials")
    if c["provisioning"]["url"] and "provision" not in caps["functions"]:
        raise ValueError("provisioning URL is not mapped for this subset")
    return c


def render_phone_bundle(profile, templates, context):
    """Render sparse templates only; downloaded Python is never imported."""
    context = validate_context(profile, context)
    environment = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False, keep_trailing_newline=True,
                                       loader=DictLoader(templates))
    # No unbounded helpers or ambient HA state are exposed to the template.
    environment.globals.clear()
    environment.globals["range"] = safe_range
    files = {}
    mac = str(context["physical"]["mac"])
    if not re.fullmatch(r"[0-9a-f]{12}", mac):
        raise ValueError("invalid_phone_mac")
    for output in profile.get("outputs", []):
        if "{" in str(output["path"]).replace("{mac}", "") or "}" in str(output["path"]).replace("{mac}", ""):
            raise ValueError("invalid_profile_path")
        path = safe_profile_path(str(output["path"]).replace("{mac}", mac))
        template_path = safe_profile_path(output["template"])
        if template_path not in templates:
            raise ValueError("missing_profile_template")
        environment.autoescape = output["format"] == "xml"
        value = environment.from_string(templates[template_path]).render(context).encode()
        if (len(value) > 256 * 1024 or b"PRIVATE KEY-----" in value
                or re.search(rb"\{\$[A-Za-z_]", value)):
            raise ValueError("unsafe_profile_output")
        if output["format"] == "xml":
            if b"<!DOCTYPE" in value.upper() or b"<!ENTITY" in value.upper():
                raise ValueError("unsafe_profile_xml")
            ElementTree.fromstring(value)
        elif output["format"] != "cfg":
            raise ValueError("unsupported_profile_format")
        if path in files:
            raise ValueError("duplicate_profile_output")
        files[path] = value
    if not files:
        raise ValueError("empty_profile_output")
    digest = hashlib.sha256()
    for name, value in sorted(files.items()):
        digest.update(name.encode() + b"\0" + value + b"\0")
    return files, digest.hexdigest()
