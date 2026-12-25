# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""LAN filename delivery and compatibility with previously configured phones."""

import secrets

from aiohttp import web
from homeassistant.components.http import HomeAssistantView, KEY_HASS

from ..configuration.physical_phone import PHONE_PROVISIONING_PATH, physical_phone_records
from ..runtime.entry import runtime_data, registration_data


class PhysicalPhoneView(HomeAssistantView):
    url = PHONE_PROVISIONING_PATH + "{phone_id}/{token}/{filename:.*}"
    name = "api:voip_stack:phone_provisioning"
    requires_auth = False

    async def get(self, request, phone_id, token, filename, *, local_file=False, internet_file=False):
        from ...core.utilities.profile_path import safe_profile_path
        runtime = runtime_data(request.app[KEY_HASS])
        manager = runtime.physical_phones if runtime is not None else None
        if manager is None:
            return web.Response(status=404)
        try:
            safe_profile_path(filename)
        except ValueError:
            return web.Response(status=404)
        # Only a direct connection can tie a download to a handset on its LAN.
        transport = getattr(request, "transport", None)
        peer = transport.get_extra_info("peername") if transport else None
        options = {}
        if any(header in getattr(request, "headers", {}) for header in ("Forwarded", "X-Forwarded-For", "X-Real-IP")):
            # Only HA can validate the proxy chain. A proxied HTTPS request
            # can suggest a LAN address for a later REGISTER, never enroll a device.
            remote = getattr(request, "remote", None)
            if internet_file and peer and remote and remote != peer[0]:
                options["proxy_candidate"] = remote
            peer = None
        if local_file:
            options["local_file"] = True
        if internet_file:
            options["internet_file"] = True
        if getattr(request, "secure", False):
            options["secure"] = True
        value = await manager.async_file(phone_id, token, filename, peer_host=peer[0] if peer else "", **options)
        if value is None:
            return web.Response(status=404, headers={"Cache-Control": "no-store"})
        format = manager.states.get(phone_id, {}).get("file_formats", {}).get(filename)
        return web.Response(body=value, content_type="application/xml" if format == "xml" else "text/plain",
                            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


class PhoneFileView(HomeAssistantView):
    url = PHONE_PROVISIONING_PATH + "{filename:.+}"
    name = "api:voip_stack:phone_file"
    requires_auth = False

    async def get(self, request, filename):
        denied = web.Response(status=404, headers={"Cache-Control": "no-store"})
        hass = request.app[KEY_HASS]
        runtime = runtime_data(hass)
        manager = runtime.physical_phones if runtime else None
        if not manager or not manager.owned():
            return denied
        phones = physical_phone_records(manager.entry)
        head, _, tail = filename.partition("/")
        token, separator, path = tail.partition("/")
        if separator and head in phones:
            # The original ID/token URL still points at the same record.
            return await PhysicalPhoneView().get(request, head, token, path)
        if tail and len(head) == 43:
            # The scheme comes from HA's HTTP stack, including its trusted
            # proxy processing. Never trust a forwarded header ourselves.
            if not request.secure:
                return denied
            matches = [(identity, phone) for identity, phone in phones.items()
                       if secrets.compare_digest(phone["provisioning_token"].encode(), head.encode())]
            if len(matches) != 1:
                return denied
            identity, phone = matches[0]
            path = _filename(manager, identity, phone, tail)
            if not path:
                return denied
            return await PhysicalPhoneView().get(request, identity, head, path, internet_file=True)
        if any(key in request.headers for key in ("Forwarded", "X-Forwarded-For", "X-Real-IP", "X-Forwarded-Proto")):
            return denied
        peer = request.transport.get_extra_info("peername") if request.transport else None
        if not peer:
            return denied
        candidates = []
        for identity, phone in phones.items():
            path = _filename(manager, identity, phone, filename)
            if not path or phone["mac"] not in path:
                continue
            candidates.append((identity, phone, path))
        if len(candidates) != 1:
            return denied
        identity, phone, path = candidates[0]
        # Share the download transaction, revision and enrollment lifecycle with legacy URLs.
        return await PhysicalPhoneView().get(request, identity, phone["provisioning_token"], path, local_file=True)


def _filename(manager, identity, phone, filename):
    prepared = manager.files.get(identity)
    if not prepared or not phone.get("enabled", True):
        return None
    mac = phone["mac"]
    path = filename.replace(mac.upper(), mac)
    if path == mac + ".cfg" and path not in prepared.files:
        path = mac + ".xml"
    return path if path in prepared.files else None


def async_register_physical_phone_http(hass):
    registration = registration_data(hass)
    if not registration.physical_phone_view:
        hass.http.register_view(PhoneFileView())
        registration.physical_phone_view = True
