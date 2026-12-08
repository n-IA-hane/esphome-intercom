"""Supply the entry's active SIP providers and Call permissions to outbound routing."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ...drivers.sip.trunk_identity import is_trunk_uri
from ..runtime.entry import require_runtime_data
from ...pbx.plan import routing
from ...pbx.plan.trunk_policy import registry_external_call_denied

if TYPE_CHECKING:
    from ..runtime.entry import VoipStackRuntime


def call_external_call_denied(runtime: VoipStackRuntime, call_id: str, *endpoint_ids: str) -> str:
    """Preserve the restriction through existing call/group ownership links."""
    config = getattr(runtime, "transport_config", {}) or {}
    return registry_external_call_denied(config, getattr(runtime, "sip", None), call_id, *endpoint_ids)


def is_any_trunk_uri(runtime: VoipStackRuntime, uri: str) -> bool:
    """Access restrictions cover every configured provider, including non-default lines."""
    configs = getattr(runtime, "trunk_configs", {}) or {"": runtime.trunk_config}
    calls = getattr(runtime, "sip", None)
    for identity, config in configs.items():
        client = runtime.services.get(f"trunk:{identity}" if identity else "trunk") if calls is not None else None
        if is_trunk_uri(uri, config, getattr(client, "active_registrar_target", None)):
            return True
    return False


def check_selection(hass, selection, decision):
    """Preserve lazy resolution and check before any owner is changed."""
    routing.check_selection(selection, decision, is_external_uri=lambda uri:
        is_any_trunk_uri(require_runtime_data(hass), uri))


def admit_selection(hass, selection, decision):
    """Attach the exact selection after its domain policy accepts the route."""
    return routing.admit_selection(selection, decision, is_external_uri=lambda uri:
        is_any_trunk_uri(require_runtime_data(hass), uri))
