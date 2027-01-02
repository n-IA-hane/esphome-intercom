# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Switch an account between the default line and the line that owns its direct number.

There is no separate saved state. The switch is on while the account's outgoing
line is the one whose number plan contains its outgoing caller number.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from ...drivers.sip.dialog_info import DialogState
from ...drivers.sip.outbound_identity import normalized_outbound_identity_config
from ...pbx.plan.feature_address import Feature, parse_feature_address
from ...pbx.plan.inbound_numbers import owns_number
from ..configuration.config import trunk_enabled
from ..configuration.const import DOMAIN
from ..runtime.entry import require_runtime_data

if TYPE_CHECKING:
    from ...pbx.account.phone_endpoint import PhoneEndpoint

_RESOURCE = "direct-number:"


def shows_direct_number(config, endpoint: PhoneEndpoint | None) -> bool:
    """Whether this line presents the number that it owns for this account."""
    return (endpoint is not None and owns_number(config, endpoint.policy.outbound_caller_id)
            and normalized_outbound_identity_config(config)["trunk_caller_id_policy"] in {"direct", "caller"})


def direct_line(runtime, endpoint: PhoneEndpoint | None) -> str:
    """Return the enabled line that shows this account's own number, if any."""
    return next((identity for identity, config in runtime.trunk_configs.items()
                 if trunk_enabled(config) and shows_direct_number(config, endpoint)), "")


def direct_switchable(runtime, endpoint: PhoneEndpoint | None) -> bool:
    """A default line that is already the direct one leaves nothing to switch."""
    return direct_line(runtime, endpoint) not in {"", runtime.default_trunk_id}


def direct_selected(runtime, endpoint: PhoneEndpoint) -> bool:
    line = direct_line(runtime, endpoint)
    return bool(line) and (endpoint.policy.outbound_trunk_id or runtime.default_trunk_id) == line


@callback
def set_direct_number(hass: HomeAssistant, endpoint_id: str, enabled: bool) -> None:
    """Save the line for the account's next calls. A current call is unchanged."""
    from ..configuration.entry import config_entry
    from ..configuration.phone_config import update_phone_policy

    runtime, entry = require_runtime_data(hass), config_entry(hass)
    endpoint = runtime.endpoints.get(endpoint_id)
    if entry is None or not direct_switchable(runtime, endpoint):
        raise ServiceValidationError("This account has no direct number on another line",
                                     translation_domain=DOMAIN, translation_key="direct_number_unavailable")
    update_phone_policy(hass, entry, endpoint_id,
                        {"outbound_trunk_id": direct_line(runtime, endpoint) if enabled else ""})


def is_direct_number_key(target: str) -> bool:
    return parse_feature_address(str(target or "").strip()) == (Feature.DIRECT_NUMBER, None)


def direct_number_resource(runtime, endpoint: PhoneEndpoint | None) -> str:
    """A lamp belongs to the authenticated subscriber, never to another account."""
    return _RESOURCE + endpoint.endpoint_id if endpoint is not None and direct_switchable(runtime, endpoint) else ""


def direct_number_snapshot(runtime, resource: str) -> tuple[DialogState, ...] | None:
    endpoint = runtime.endpoints.get(resource.removeprefix(_RESOURCE))
    if not direct_switchable(runtime, endpoint):
        return None
    return (DialogState(resource, "confirmed", "recipient"),) if direct_selected(runtime, endpoint) else ()


def is_direct_number_resource(resource: str) -> bool:
    return resource.startswith(_RESOURCE)


@callback
def observe_direct_number(hass: HomeAssistant, changed: Callable[[], None]) -> Callable[[], None]:
    """Report account and line changes, the only two inputs of the switch."""
    from ..configuration.trunk_config import TRUNK_UPDATE_SIGNAL

    @callback
    def account_changed(event) -> None:
        if event.previous is None or event.previous.policy != event.endpoint.policy:
            changed()

    releases = (require_runtime_data(hass).endpoints.subscribe(account_changed),
                async_dispatcher_connect(hass, TRUNK_UPDATE_SIGNAL, callback(lambda _identity: changed())))

    def release() -> None:
        for stop in releases:
            stop()

    return release
