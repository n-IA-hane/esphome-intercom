# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Identify native DHCP observations and persist an administrator's enrollment grant."""

import hashlib
import ipaddress
import re
import time

from .physical_phone import FANVIL_MODELS, matches_announced_model


# Offering an exact profile does not qualify a phone for automatic check-sync.
_YEALINK_SYNC_DESKS = frozenset({
    "t23g", "t23p", "t27g", "t27p", "t29g", "t31g", "t33g", "t40g", "t40p",
    "t41p", "t41s", "t42g", "t42s", "t42u", "t43u", "t46g", "t46s", "t46u",
    "t48g", "t48s", "t52s", "t53", "t53w", "t54s", "t57w",
})
_YEALINK_SIP_HOSTS = _YEALINK_SYNC_DESKS | {
    "t19p", "t19p-e2", "t20p", "t21-e2", "t21p", "t21p-e2", "t22p", "t26p", "t28p", "t30",
    "t30p", "t31", "t31p", "t31w", "t32g", "t33p", "t34w", "t38g", "t41u", "t44u", "cp935w",
    "t44w", "t48u", "t49g", "t54w", "t56a", "t58a", "t58v", "t58w", "t73u", "t73w",
    "t74u", "t74w", "t77u", "t85w", "t87w", "t88v", "t88w", "cp920", "cp925", "cp960", "cp965",
}
_SNOM_MODELS = frozenset({
    "d120", "d140", "d150", "d315", "d335", "d345", "d375", "d385", "d710", "d712", "d713",
    "d715", "d717", "d725", "d735", "d745", "d765", "d785", "d810", "d812", "d815", "d862",
    "d865", "d892", "d895", "sp800",
})
_DHCP_FAMILIES = {
    ("fanvil", "X3U / X3U Pro"): {"fanvil/x3u", "fanvil/x3u-pro"},
    ("yealink", "T58A / T58V"): {"yealink/t58a", "yealink/t58v"},
}


def yealink_sync_profile(profile):
    """Only stock, validated profiles with an exact DHCP model match are eligible."""
    model = profile.get("model")
    return (profile.get("vendor") == "yealink" and not profile.get("catalog_origin")
            and profile.get("status") in {"software_validated", "protocol_verified", "hardware_qualified"}
            and isinstance(model, str) and (model in _YEALINK_SYNC_DESKS or model == "w70b")
            and profile.get("id") == f"yealink/{model}")


def _model_matches(profile_id, vendor, model):
    brand, _, name = profile_id.partition("/")
    return matches_announced_model(brand, name, vendor, model)


def dhcp_address(info):
    """Validate the unique physical address independently of vendor discovery."""
    if not all(isinstance(getattr(info, key, None), str) for key in ("macaddress", "ip")):
        raise ValueError("invalid_phone_discovery")
    raw_mac = info.macaddress.lower()
    if not re.fullmatch(r"[0-9a-f]{12}|(?:[0-9a-f]{2}:){5}[0-9a-f]{2}|(?:[0-9a-f]{2}-){5}[0-9a-f]{2}", raw_mac):
        raise ValueError("invalid_phone_discovery")
    mac = re.sub(r"[:-]", "", raw_mac)
    host = ipaddress.ip_address(info.ip)
    if (host.version != 4 or not host.is_private or host.is_loopback
            or host.is_link_local or host.is_unspecified or host.is_multicast):
        raise ValueError("invalid_phone_discovery")
    return mac, host.compressed


def dhcp_identity(info):
    """Identify an inventory candidate from a vendor OUI and a known model hostname."""
    mac, address = dhcp_address(info)
    if not isinstance(getattr(info, "hostname", None), str):
        raise ValueError("invalid_phone_discovery")
    hostname = info.hostname.lower()
    if mac.startswith(("000413", "1c7126")):
        if re.fullmatch(r"snom360(?:-[a-z0-9][a-z0-9._-]*)?", hostname):
            return mac, address, "snom", "snom360"
        # Snom's default phone name ends in the last six digits of its MAC.
        if hostname.startswith("snom") and hostname.endswith(("_" + mac[-6:], "-" + mac[-6:])):
            model = hostname[4:-7]
            if model == "360" or model in _SNOM_MODELS:
                return mac, address, "snom", "snom" + model.upper()
    if mac.startswith("0c383e"):
        # Match complete catalog names, never a partial name like X3U-guest.
        name = hostname.strip().replace(" ", "-").replace("_", "-").removeprefix("fanvil-")
        if name == "x3u":
            # Both models advertise this name. Ask which one to use at setup.
            return mac, address, "fanvil", "X3U / X3U Pro"
        if model := FANVIL_MODELS.get(name):
            return mac, address, "fanvil", model
    if mac.startswith("7c2f80") and hostname == "a540-ip":
        return mac, address, "gigaset", "A540 IP"
    # DHCP option 12 factory values and IEEE assignments are cited in the capability matrix.
    # Backfilled HA cache records pass through this same check as native manifest matches.
    if mac[:6] in {"001565", "249ad8", "3497d7", "44dbd2", "644f56", "805e0c",
                   "805ec0", "b061a9", "c4fc22", "ec1da9", "f01653"}:
        if hostname in {"ax83h", "ax86r", "cp860", "w60b", "w70b"}:
            return mac, address, "yealink", hostname.upper()
        if hostname == "sip-t58":
            return mac, address, "yealink", "T58A / T58V"
        prefix, _, model = hostname.partition("-")
        model = model.replace("_", "-")
        if prefix == "sip" and model in _YEALINK_SIP_HOSTS:
            return mac, address, "yealink", model.upper()
    raise ValueError("invalid_phone_discovery")


def _observed_mac(info):
    value = getattr(info, "macaddress", "")
    return value.lower().replace(":", "").replace("-", "") if isinstance(value, str) else ""


def phone_dhcp_unobserved(hass, mac, host):
    """Distinguish a missing lease from any observation of the device or its IP."""
    if "dhcp" not in hass.config.components:
        return False
    from homeassistant.components.dhcp import async_discovered_service_info

    return not any(_observed_mac(info) == mac or getattr(info, "ip", None) == host
                   for info in async_discovered_service_info(hass))


def phone_dhcp_host(hass, phone, *, require_model=True, enrollment=False):
    """Match both directions. Discovery and PnP always require a recognized model.

    An already enrolled managed handset may instead confirm its model in
    the authenticated SIP registration after a direct private download.
    """
    if "dhcp" not in getattr(getattr(hass, "config", None), "components", ()):
        return ""
    from homeassistant.components.dhcp import async_discovered_service_info

    records = async_discovered_service_info(hass)
    host = ""
    for info in records:
        if _observed_mac(info) != phone.get("mac"):
            continue
        try:
            if require_model:
                _, address, vendor, model = dhcp_identity(info)
                # A DHCP family can open a pending enrollment after explicit model
                # selection. The live SIP announcement must still match exactly.
                profile = phone.get("profile_id", "")
                family = enrollment and profile in _DHCP_FAMILIES.get((vendor, model), ())
                if not family and not _model_matches(profile, vendor, model):
                    return ""
            else:
                _, address = dhcp_address(info)
        except ValueError:
            return ""
        if host and host != address:
            return ""
        host = address
    if host and any(getattr(other, "ip", None) == host and _observed_mac(other) != phone["mac"] for other in records):
        return ""
    return host


def phone_enrollment_identity(phone):
    """Bind a provisioning exchange to the same physical record and credential."""
    values = (phone["phone_id"], phone["mac"], phone["profile_id"], phone["provisioning_token"])
    return hashlib.sha256("\0".join(values).encode()).hexdigest()


def arm_dhcp_enrollment(hass, phone, *, allow_family=True):
    """Called only on confirmation of discovery or an explicit admin retry."""
    if phone.get("enabled", True) and (host := phone_dhcp_host(hass, phone, enrollment=allow_family)):
        phone["pnp_enrollment"] = {"issued": time.time(), "host": host, "identity": phone_enrollment_identity(phone)}


def enrollment_matches(hass, phone, source, vendor, model):
    grant = phone.get("pnp_enrollment") or {}
    return (isinstance(grant, dict) and grant.get("identity") == phone_enrollment_identity(phone)
            and isinstance(grant.get("issued"), (int, float)) and isinstance(grant.get("host"), str)
            and 0 <= time.time() - grant["issued"] < 3600
            and _model_matches(phone["profile_id"], vendor, model)
            and phone_dhcp_host(hass, phone, enrollment=True) == source)
