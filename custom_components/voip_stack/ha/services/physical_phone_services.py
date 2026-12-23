# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Administrative provisioning actions, separate from normal SIP call control."""

import secrets
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv

from ..configuration.physical_phone import physical_phone_for_device, physical_phone_id, physical_phone_records, physical_phone_subentries
from ..runtime.entry import require_runtime_data

SERVICES = ("provision_phone", "get_phone_provisioning_state", "refresh_phone_profiles", "rotate_phone_provisioning_token")


async def _manager(call):
    from ..web.authorization import async_require_service_admin
    await async_require_service_admin(call.hass, call)
    manager = require_runtime_data(call.hass).physical_phones
    if manager is None or not manager.owned():
        raise ServiceValidationError("Phone provisioning is disabled")
    return manager


def _phone(manager, data):
    identity = str(data.get("phone_id") or "")
    phone = physical_phone_records(manager.entry).get(identity)
    if phone is None and data.get("device_id"):
        phone = physical_phone_for_device(manager.hass, manager.entry, data["device_id"])
    if phone is None:
        raise ServiceValidationError("Choose a configured physical phone")
    return phone


async def async_provision_phone(call):
    from ..configuration.physical_phone import discovery_enabled
    from ..configuration.phone_enrollment import arm_dhcp_enrollment

    manager = await _manager(call)
    phone = _phone(manager, call.data)
    if discovery_enabled(manager.entry):
        arm_dhcp_enrollment(manager.hass, phone)
        for subentry in physical_phone_subentries(manager.entry):
            if (physical_phone_id(subentry) == phone["phone_id"]
                    and phone.get("pnp_enrollment") != subentry.data.get("pnp_enrollment")):
                manager.hass.config_entries.async_update_subentry(manager.entry, subentry,
                    data={**subentry.data, "pnp_enrollment": phone["pnp_enrollment"]})
                break
    state = manager.states.setdefault(phone["phone_id"], {})
    active = manager._active_apply
    if not (active is not None and active[0] == phone["phone_id"] and not active[1].done()):
        state.pop("apply_attempted_revision", None)
        state["apply_status"] = "pending"
        state["apply_error"] = ""
    manager.schedule({phone["phone_id"]})
    return {"phone_id": phone["phone_id"], "status": "queued"}


async def async_provisioning_state(call):
    manager = await _manager(call)
    phone = _phone(manager, call.data)
    result = {"phone_id": phone["phone_id"], **manager.public_state(phone["phone_id"])}
    if call.data.get("include_url", False):
        urls = await manager.async_setup_urls(phone)
        if not manager.owned() or physical_phone_records(manager.entry).get(phone["phone_id"]) != phone:
            raise ServiceValidationError("Phone provisioning configuration changed")
        result.update(urls)
        if phone["provisioning_token"] in urlsplit(urls["provisioning_url"]).path.split("/"):
            result["token_protected"] = True
    return result


async def async_refresh_profiles(call):
    manager = await _manager(call)
    manifest = await manager.catalog.async_manifest(refresh=True)
    return {"catalog_commit": manager.catalog.commit, "profiles": len(manifest["profiles"])}


async def async_rotate_provisioning_token(call):
    manager = await _manager(call)
    phone = _phone(manager, call.data)
    for subentry in physical_phone_subentries(manager.entry):
        if physical_phone_id(subentry) == phone["phone_id"]:
            manager.hass.config_entries.async_update_subentry(manager.entry, subentry,
                data={**subentry.data, "provisioning_token": secrets.token_urlsafe(32)})
            manager.files.pop(phone["phone_id"], None)
            manager.sync.forget(phone["phone_id"])
            manager.states.get(phone["phone_id"], {}).pop("sync_binding", None)
            manager.schedule({phone["phone_id"]})
            break
    return {"phone_id": phone["phone_id"], "status": "credential_rotated"}


def register_physical_phone_services(hass):
    schema = vol.Schema({vol.Optional("device_id"): cv.string, vol.Optional("phone_id"): cv.string})
    for name, handler in zip(SERVICES, (async_provision_phone, async_provisioning_state,
                                      async_refresh_profiles, async_rotate_provisioning_token), strict=True):
        hass.services.async_register("voip_stack", name, handler,
            schema=(vol.Schema({}) if name == "refresh_phone_profiles" else
                    schema.extend({vol.Optional("include_url", default=False): cv.boolean})
                    if name == "get_phone_provisioning_state" else schema),
            supports_response=SupportsResponse.OPTIONAL)


def unregister_physical_phone_services(hass):
    for name in SERVICES:
        hass.services.async_remove("voip_stack", name)
