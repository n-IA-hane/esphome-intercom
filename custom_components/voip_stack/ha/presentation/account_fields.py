# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Project canonical accounts and their persisted HA aliases into call event fields."""

from __future__ import annotations

from ..configuration.account_references import _typed_ha_reference, canonical_ha_destination, resolve_ha_endpoint


def automation_account_fields(hass, payload):
    """Project configured extensions without inferring accounts from SIP labels."""
    from ..runtime.entry import runtime_data
    from ..configuration.entry import config_entry

    result = dict(payload)
    runtime = runtime_data(hass)
    if runtime is None:
        return result
    entry = config_entry(hass)

    def endpoint_for(canonical, legacy):
        if canonical is not None:
            return runtime.endpoints.by_username(canonical) if canonical else None
        if not legacy:
            return None
        return runtime.endpoints.get(legacy) or resolve_ha_endpoint(runtime.endpoints, legacy, entry=entry)

    for side, prefix in (('caller', 'source_'), ('destination', 'dest_')):
        canonical, legacy = payload.get(prefix + 'account_username'), payload.get(prefix + 'endpoint_id')
        if canonical is None and not legacy and side == 'destination':
            canonical, legacy = payload.get('target_account_username'), payload.get('target_endpoint_id')
        if canonical is None and not legacy and payload.get('direction') == ('outgoing' if side == 'caller' else 'incoming'):
            canonical, legacy = payload.get('account_username'), payload.get('endpoint_id')
        endpoint = endpoint_for(canonical, legacy)
        if endpoint is not None:
            result[prefix + 'account_username'] = endpoint.username
            result[prefix + 'extension'] = endpoint.extension
        if payload.get('direction') == ('outgoing' if side == 'caller' else 'incoming'):
            owner = endpoint_for(payload.get('account_username'), payload.get('endpoint_id'))
            if owner is not None:
                result[side + '_account_username'] = owner.username
                if endpoint is None:
                    result[prefix + 'extension'] = owner.extension
    return result


def ha_event_payload(hass, payload):
    """Preserve existing HA event filters while publishing canonical usernames."""
    from ..configuration.entry import config_entry

    entry = config_entry(hass)
    runtime = getattr(entry, 'runtime_data', None)
    mapping = getattr(entry, "data", {}).get("legacy_phone_references", {})
    current_usernames = {str(row.data.get('username') or '').casefold(): str(row.data.get('username') or '')
                         for row in getattr(entry, 'subentries', {}).values() if row.subentry_type == 'phone'} if mapping else {}
    reverse = {}
    for legacy, username in mapping.items():
        current = current_usernames.get(legacy.casefold())
        if legacy != username and _typed_ha_reference(legacy, mapping) and (current is None or current.casefold() == username.casefold()):
            reverse.setdefault(username, legacy)
    result = dict(payload)
    for prefix in ("", "source_", "dest_", "target_", "peer_"):
        field = prefix + "endpoint_id"
        identity = result.get(prefix + "account_username") or result.get(field)
        if isinstance(identity, str) and identity:
            canonical = (result[prefix + 'account_username'] if prefix + 'account_username' in result
                         else canonical_ha_destination(hass, identity, device_selector=True))
            result[prefix + "account_username"] = canonical
            result[field] = reverse.get(canonical, identity)
            endpoint = runtime.endpoints.by_username(canonical) if runtime is not None else None
            if endpoint is not None:
                result.update({prefix + key: value for key, value in ha_phone_device_fields(endpoint).items()})
                if prefix == "dest_" and result.get("event_type") == "account_offered":
                    result["destination"] = endpoint.name
                    result["dest_extension"] = endpoint.extension
    if isinstance(result.get("participant_endpoint_ids"), (list, tuple)):
        usernames = (list(result['participant_account_usernames'])
                     if isinstance(result.get('participant_account_usernames'), (list, tuple)) else
                     [canonical_ha_destination(hass, value) for value in result["participant_endpoint_ids"]])
        result["participant_account_usernames"] = usernames
        result["participant_endpoint_ids"] = [reverse.get(value, value) for value in usernames]
    return result


def ha_phone_device_fields(endpoint):
    """Keep the established device field and name the account/hardware associations."""
    return {'device_id': endpoint.device_id, 'account_device_id': endpoint.ha_device_id,
            'hardware_device_id': endpoint.device_id if endpoint.account_device_id
                or str(endpoint.kind) == 'esphome' else ''}
