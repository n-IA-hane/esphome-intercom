# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional local provisioning catalogs contributed by installed HA integrations."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

# Public capability negotiation for optional local profile providers.
DEVICE_DELIVERY_CAPABILITIES = frozenset({"compact_url", "sip_check_sync", "standby_registration", "picture_header", "hold_as_busy", "connected_pai"})
_PRESENTATION = re.compile(r"explicit_idle|login_available|hold_as_busy|connected_pai|picture_header:[A-Za-z][A-Za-z0-9-]{0,39}")


def async_register_phone_profiles(
    hass: HomeAssistant,
    domain: str,
    loader: Callable[[], tuple[dict, dict[str, bytes]]],
    *,
    options: Mapping | None = None,
    presentation: Mapping[str, frozenset[str]] | None = None,
) -> Callable[[], None]:
    """Register local v1 assets on the HA event loop and return their unload callback.

    The integration supplies only data. The provisioning owner runs the loader
    in the executor on first use and retains ownership of SIP, secrets and HTTP.
    """
    from .entry import registration_data, runtime_data
    from .phone_profile_catalog import LocalProfileSource

    registration = registration_data(hass)
    sources = registration.phone_profile_sources
    if not re.fullmatch(r"[a-z][a-z0-9_]*", domain) or domain in sources:
        raise ValueError("invalid_phone_profile_source")
    styles = {key: frozenset(values) for key, values in (presentation or {}).items()}
    if any(not all(map(_PRESENTATION.fullmatch, flags)) or sum(":" in flag for flag in flags) > 1
           for flags in styles.values()):
        raise ValueError("invalid_phone_presentation")
    source = LocalProfileSource(loader, deepcopy(dict(options or {})), styles)
    sources[domain] = source
    if registration.phone_profiles is not None:
        registration.phone_profiles.sources = sources

    def reconcile() -> None:
        runtime = runtime_data(hass)
        if runtime is not None and (owner := runtime.physical_phones) is not None:
            owner.source_changed(domain)

    def remove() -> None:
        if sources.get(domain) is source:
            del sources[domain]
            source.revision, source.profiles = "", {}
            reconcile()

    reconcile()
    return remove
