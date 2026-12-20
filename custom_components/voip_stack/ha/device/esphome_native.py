# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Borrow ESPHome's native phone inventory and its exact API connection.

HA resolves ordinary actions by service name and emits their parameters on the
service bus. SIP provisioning must keep credentials private and address the MAC,
connection and action inventory verified for this delivery. Different devices
can register the same public action name.

The ESPHome config entry supplies all references. SDK types are imported for
static checking so that standard SIP phones can load independently.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..runtime.esphome_inventory import (
    connected, connection_is_current, connection_scope, runtime_for_entry, service_inventory,
)

if TYPE_CHECKING:
    from aioesphomeapi import APIClient, UserService
    from ..runtime.esphome_inventory import RuntimeEntryData


@dataclass(frozen=True, slots=True, eq=False, repr=False)
class ProvisioningActions:
    """References captured for one delivery. The ESPHome entry owns all three."""

    _runtime: RuntimeEntryData
    _client: APIClient
    _services: Mapping[int, UserService]

    @classmethod
    def capture(cls, runtime: RuntimeEntryData) -> ProvisioningActions:
        return cls(*connection_scope(runtime), service_inventory(runtime))

    def current(self, origin) -> bool:
        return (
            runtime_for_entry(origin) is self._runtime
            and connection_is_current((self._runtime, self._client))
            and service_inventory(self._runtime) is self._services
            and connected(self._runtime)
        )

    def same_owner(self, previous: ProvisioningActions | None) -> bool:
        return (
            previous is not None
            and previous._runtime is self._runtime
            and previous._client is self._client
            and previous._services is self._services
        )

    def by_name(self) -> dict[str, UserService]:
        return {service.name: service for service in self._services.values()}

    async def execute(self, service: UserService, data: dict) -> None:
        """Send the captured UserService key via the same client whose inventory was checked."""
        await self._client.execute_service(service, data)

    async def read_lines(self) -> tuple[int, tuple[dict, ...]]:
        """Request only public registration fields on this handset's API session."""
        import json

        from aioesphomeapi.model import SupportsResponseType

        service = self.by_name()["get_sip_accounts"]
        if service.args or service.supports_response != SupportsResponseType.ONLY:
            raise ValueError("Unexpected ESPHome inventory action")
        response = await self._client.execute_service(service, {}, return_response=True, timeout=3)
        if response is None or not response.success:
            raise ValueError("ESPHome line inventory unavailable")
        data = json.loads(response.response_data)
        limit, items = data["capacity"], data["lines"]
        if type(limit) is not int or not 1 <= limit <= 4 or not isinstance(items, list) or len(items) > limit:
            raise ValueError("Invalid ESPHome capacity")
        lines = []
        ids = set()
        for item in items:
            key = item["id"]
            if (not isinstance(key, str) or not key or len(key) > 32 or key in ids
                    or type(item["selected"]) is not bool
                    or item["state"] not in ("connected", "disconnected", "connecting", "disconnecting")
                    or not all(isinstance(item[field], str) and item[field]
                               for field in ("username", "registrar"))):
                raise ValueError("Invalid ESPHome line")
            ids.add(key)
            lines.append({field: item[field] for field in ("id", "username", "registrar", "selected", "state")})
        return limit, tuple(lines)
