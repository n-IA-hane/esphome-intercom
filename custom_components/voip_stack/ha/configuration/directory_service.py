# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native settings for the handset LDAP directory and its listening address."""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from ldap3.core.exceptions import LDAPInvalidDnError

from ...core.utilities.ldap_dn import parse_name_key

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry


class PhoneServiceSettings(TypedDict):
    enabled: bool
    listen_host: str
    ldap_port: int
    base_dn: str
    allow_anonymous: bool
    tls: bool
    certificate: str
    private_key: str


CONF_PHONE_SERVICES = "phone_services"


def settings(entry: ConfigEntry | None) -> PhoneServiceSettings:
    values = entry.data.get(CONF_PHONE_SERVICES, {}) if entry is not None else {}
    return dict(enabled=bool(values.get("enabled", True)),
        listen_host=str(values.get("listen_host") or "0.0.0.0"),
        ldap_port=int(values.get("ldap_port", 1389)),
        base_dn=str(values.get("base_dn") or "ou=phonebook,dc=voip"),
        allow_anonymous=bool(values.get("allow_anonymous", False)),
        tls=bool(values.get("tls", False)), certificate=str(values.get("certificate") or ""),
        private_key=str(values.get("private_key") or ""))


def validate_settings(config: PhoneServiceSettings) -> None:
    """Validate the same public configuration at the form and runtime boundary."""
    if not 0 <= config["ldap_port"] <= 65535 or not config["listen_host"].strip():
        raise ValueError("phone_service_configuration")
    try:
        if not parse_name_key(config["base_dn"]):
            raise ValueError
    except (ValueError, LDAPInvalidDnError):
        raise ValueError("phone_service_base_dn_invalid") from None
    if ((config["tls"] and not (config["certificate"] and config["private_key"]))
            or bool(config["certificate"]) != bool(config["private_key"])):
        raise ValueError("phone_service_certificate_required")
