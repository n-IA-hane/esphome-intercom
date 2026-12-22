# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Rewrite only public fields that hold a typed account reference; retain other saved data."""

from copy import deepcopy


def account_reference(value, mapping):
    return mapping.get(value, value) if isinstance(value, str) else value


def _route_reference(value, mapping):
    if isinstance(value, str) and value.casefold().startswith("voicemail."):
        return "voicemail." + account_reference(value[len("voicemail."):], mapping)
    return account_reference(value, mapping)


def rewrite_account_policy(data, mapping):
    for field in ('always', 'busy', 'unavailable', 'no_answer'):
        destination = data.get(field)
        if isinstance(destination, dict) and destination.get('kind') in {'contact', 'voicemail'}:
            destination['target'] = account_reference(destination.get('target', ''), mapping)


def rewrite_account_record(data, kind, mapping):
    result = deepcopy(dict(data))
    if kind == 'phone':
        if isinstance(result.get('call_policy'), dict):
            rewrite_account_policy(result['call_policy'], mapping)
        if 'offline_forward_target' in result:
            result['offline_forward_target'] = account_reference(result['offline_forward_target'], mapping)
        for binding in result.get('ha_bindings', ()):
            if isinstance(binding, dict) and 'endpoint_id' in binding:
                binding['endpoint_id'] = account_reference(binding['endpoint_id'], mapping)
    if kind in {'paging', 'group'}:
        for field in ('members', 'ring_members', 'agent_order', 'member_update'):
            if isinstance(result.get(field), (list, tuple)):
                result[field] = [account_reference(value, mapping) for value in result[field]]
        policy = result.get('policy')
        if isinstance(policy, dict) and isinstance(policy.get('agent_order'), (list, tuple)):
            policy['agent_order'] = [account_reference(value, mapping) for value in policy['agent_order']]
        if isinstance(policy, dict):
            if isinstance(policy.get("agent_levels"), (list, tuple)):
                for row in policy["agent_levels"]:
                    if isinstance(row, dict) and "phone" in row:
                        row["phone"] = account_reference(row["phone"], mapping)
            for field in ('fallback', 'fallback_full', 'fallback_timeout', 'fallback_no_agents',
                          'fallback_disabled', 'fallback_removed', 'fallback_key', 'fallback_join_empty'):
                if field in policy:
                    policy[field] = _route_reference(policy[field], mapping)
    if kind == 'physical_phone':
        for line in result.get('lines', ()):
            if isinstance(line, dict) and 'endpoint_id' in line:
                line['endpoint_id'] = account_reference(line['endpoint_id'], mapping)
        for key in result.get('keys', ()):
            if isinstance(key, dict) and key.get('function') in {'line', 'blf', 'speed_dial'}:
                key['target'] = account_reference(key.get('target', ''), mapping)
    if kind == 'contact':
        metadata = result.get('metadata')
        if isinstance(metadata, dict):
            for field in ('endpoint_id', 'offline_forward_target'):
                if field in metadata:
                    metadata[field] = account_reference(metadata[field], mapping)
            for field in ('members', 'ring_members'):
                if isinstance(metadata.get(field), list):
                    metadata[field] = [account_reference(value, mapping) for value in metadata[field]]
            if isinstance(metadata.get('call_policy'), dict):
                rewrite_account_policy(metadata['call_policy'], mapping)
    if kind == 'trunk':
        for field in ('inbound_default_target', 'trunk_inbound_default_target', 'trunk_did_unassigned'):
            if field in result:
                result[field] = _route_reference(result[field], mapping)
        for exception in result.get("trunk_did_exceptions", ()):
            if isinstance(exception, dict) and "destination" in exception:
                exception["destination"] = _route_reference(exception["destination"], mapping)
    return result
