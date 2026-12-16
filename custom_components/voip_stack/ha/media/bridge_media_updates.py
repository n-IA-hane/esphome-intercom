# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose an outbound SIP bridge with the installed Call registry and offer host."""

from __future__ import annotations

from functools import partial

from homeassistant.core import HomeAssistant

from ...drivers.sip.bridge_media_updates import BridgeMediaUpdateBinder
from ..runtime.entry import call_runtime_artifacts as call_registry, sip_endpoint_manager
from .media_renegotiation import _prepare_route_media_update


def bridge_media_binder(hass: HomeAssistant) -> BridgeMediaUpdateBinder:
    return BridgeMediaUpdateBinder(call_registry(hass), partial(_prepare_route_media_update, hass),
        lambda: sip_endpoint_manager(hass))
