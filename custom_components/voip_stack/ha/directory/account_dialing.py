# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose account transports using the existing PBX fork and call owner."""

from dataclasses import replace

from .account_runtime import account_has_ha_receiver
from ...pbx.plan.routing import AccountCallPlan


def account_uses_ha_only(hass, endpoint):
    """Whether a configured account currently has only the HA receive path."""
    if endpoint is None or not getattr(endpoint, "supports_ha_client", False):
        return False
    if not account_has_ha_receiver(hass, endpoint.endpoint_id):
        return False
    from ..runtime.entry import sip_registrar
    registrar = sip_registrar(hass)
    return not (registrar and registrar.registered_contacts(endpoint.username))


def select_account_plan(hass, endpoint, entry, *, all_transports=False):
    """Describe one account's mixed offer without creating another endpoint.

    HA receivers and SIP Contacts expand through the contact planner. This value
    is local to the operation; it is never published as a new ring group.
    """
    if endpoint is None or entry is None:
        return None
    contacts = entry.sip_contacts.declared or ()
    browser = (getattr(endpoint, "supports_ha_client", False)
               and account_has_ha_receiver(hass, endpoint.endpoint_id))
    if (not contacts and not (all_transports and browser)) or (
            len(contacts) == 1 and not browser and not all_transports):
        return None
    from ..configuration.duration_policy import resolve_service_timeout

    step_timeout = resolve_service_timeout(hass, "contact_step_timeout")
    return AccountCallPlan(endpoint.endpoint_id, step_timeout)


def account_dial_decision(hass, decision, *, all_transports=False):
    """Select the existing multi-transport fork after account policy resolution."""
    row = decision.entry
    identity = row.reference.endpoint_id if row is not None else ""
    if not identity:
        return decision
    from ...pbx.plan.routing import RouteAction
    from ..runtime.entry import endpoint_directory

    allowed = {RouteAction.DIRECT, RouteAction.FORWARD, RouteAction.BRIDGE}
    if all_transports:
        allowed.add(RouteAction.ANSWER_HA)
    if decision.action not in allowed:
        return decision
    endpoint = endpoint_directory(hass).get(identity)
    account = select_account_plan(hass, endpoint, row, all_transports=all_transports)
    return replace(decision, action=RouteAction.GROUP, account=account) if account else decision
