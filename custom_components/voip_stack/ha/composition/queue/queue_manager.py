# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Queues derived from native group declarations, with persistent agent intent.

The ordered group members feed the single application coordinator. Operator
intent and statistics are stored independently of the native configuration.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Callable

from ....pbx.plan.directory import DirectoryService, ServiceDestination
from ....apps.queue.policy import QueuePolicy
from ...runtime.queues import EntryQueue
from ....apps.queue.coordinator import (
    QueueDefinition,
)
from ....pbx.account.phone_endpoint import EndpointAvailability
from ....pbx.account.endpoint_registry import EndpointRegistryEventType
from ....pbx.plan.roster import RosterEntry
from ....pbx.account.identity import normalize_roster_key

from ...configuration.const import EVENT_QUEUE_CHANGED
from ...configuration.group_devices import group_device_enabled
from ...configuration.group_records import group_records, group_subentries
from ...configuration.queue_storage import _normalized_agent_stats, _storage_mapping, normalize_queue_operations


class QueueManager(EntryQueue):
    """HA declarations, persistence and projection around the sole coordinator."""

    def __init__(self, hass, entry, *, store=None, clock=None):
        from .host import QueueHostPorts

        self.hass, self.entry, self.store = hass, entry, store
        self.endpoints = entry.runtime_data.endpoints
        self._listeners: set[Callable[[], None]] = set()
        self._unsub = None
        super().__init__(QueueHostPorts(hass, entry, self.endpoints,
            lambda persist: self.notify_changed(persist=persist), clock=clock))

    def notify_changed(self, *, persist: bool) -> None:
        """Publish the coordinator's current state through existing HA observers."""
        if persist and self.store is not None:
            self.store.async_delay_save(self._snapshot, 0.2)
        if self.hass is not None:
            self.hass.bus.async_fire(EVENT_QUEUE_CHANGED)
        for callback in tuple(self._listeners):
            callback()

    def reconcile(self, memberships=(), *, records=None):
        """Only persistent declarations create or remove queues, never presence."""
        if records is not None:
            definitions = {
                identity: QueueDefinition(identity, record["name"], tuple(record["members"]),
                                          record.get("extension", ""))
                for identity, record in records.items()
            }
            policies = {
                identity: QueuePolicy.from_data({**record["policy"], "agent_order": record["members"],
                                                 "enabled": record.get("enabled", True) and
                                                 group_device_enabled(self.hass, f"group:{identity}")})
                for identity, record in records.items()
            }
            self.replace_catalog(definitions, policies)
            return

        grouped: dict[str, tuple[str, list[str]]] = {}
        for endpoint_id, names in memberships:
            for name in names:
                key = normalize_roster_key(name)
                if key:
                    row = grouped.setdefault(key, (name, []))
                    if endpoint_id not in row[1]:
                        row[1].append(endpoint_id)
        wanted = {key: QueueDefinition(key, name, tuple(members), name if name.isdigit() else "")
                  for key, (name, members) in grouped.items()}
        if missing := wanted.keys() - self.policies.keys():
            raise ValueError(f"Queue policies must be configured before reconciliation: {', '.join(sorted(missing))}")
        self.replace_catalog(wanted, {key: self.policies[key] for key in wanted})

    def refresh(self):
        from ...configuration.group_config import reconcile_group_records
        reconcile_group_records(self.hass, self.entry)
        self.reconcile(records=group_records(self.entry, "queue"))

    def configure(self, ref, changes):
        if self.hass is not None:
            # A native write is already visible while its HA update listener is pending.
            self.reconcile(records=group_records(self.entry, "queue"))
        updated = QueuePolicy.from_data({**asdict(self.policy(ref)), **changes})
        queue, updated = self.prepare_policy(ref, updated)
        if self.hass is not None:
            for item in group_subentries(self.entry):
                if (item.data.get("group_id") or item.subentry_id) == queue.queue_id:
                    break
            else:
                raise ValueError("Unknown queue")
            data = dict(item.data)
            if "agent_order" in changes:
                data["members"] = list(queue.members)
            if "enabled" in changes:
                data["enabled"] = updated.enabled
            settings = asdict(updated)
            policy_fields = {key: settings[key] for key in changes if key not in {"agent_order", "enabled"}}
            if policy_fields:
                data["policy"] = {**data["policy"], **policy_fields}
            self.hass.config_entries.async_update_subentry(self.entry, item, data=data)
        if updated.enabled and not group_device_enabled(self.hass, f"group:{queue.queue_id}"):
            from dataclasses import replace
            updated = replace(updated, enabled=False)
        self.install_policy(queue, updated)

    @staticmethod
    def _is_online(endpoint):
        return bool(endpoint and endpoint.availability is EndpointAvailability.AVAILABLE)

    def _stats(self, queue_id, endpoint_id):
        if not isinstance(self.agent_stats, dict):
            self.agent_stats = dict(_storage_mapping(self.agent_stats))
        rows = self.agent_stats.get(queue_id)
        if not isinstance(rows, dict):
            rows = dict(_storage_mapping(rows))
            self.agent_stats[queue_id] = rows
        rows[endpoint_id] = _normalized_agent_stats(rows.get(endpoint_id))
        return rows[endpoint_id]

    def endpoint_changed(self, event):
        previous = event.previous
        endpoint = event.endpoint
        affected = self._queues_for_endpoints(endpoint.endpoint_id,
            previous.endpoint_id if previous is not None else "")
        # Config and directory owners reconcile declarations. Runtime presence,
        # DND and call-claim events only affect queues containing this endpoint.
        membership_changed = (previous is None
            or event.event_type is EndpointRegistryEventType.REMOVED
            or (previous.endpoint_id, previous.username, previous.queues)
                != (endpoint.endpoint_id, endpoint.username, endpoint.queues))
        if membership_changed and self.hass is not None:
            self.refresh()
            affected |= self._queues_for_endpoints(endpoint.endpoint_id)
        persist = False
        if previous is not None and previous.active_call_id and previous.active_call_id != endpoint.active_call_id:
            sip = self.entry.runtime_data.sip
            session = sip.get_session(previous.active_call_id) if sip is not None else None
            connected_leg = session is not None and any(
                leg.endpoint_id == endpoint.endpoint_id and (leg.state == "in_call" or leg.phase in {"answered", "held"})
                for leg in session.legs.values())
            persist = self.endpoint_departed(endpoint.endpoint_id, previous.active_call_id, connected=connected_leg)
        if affected:
            self._changed(queue_ids=affected, persist=persist)

    def subscribe(self, callback):
        self._listeners.add(callback)
        return lambda: self._listeners.discard(callback)

    def _snapshot(self):
        return {"policies": {key: asdict(value) for key, value in self.policies.items()},
                "agent_states": {key: dict(value) for key, value in self.agent_states.items()},
                "agent_stats": self.agent_stats, "round_robin": self.round_robin, "last_ended": self.last_ended}

    def get_state(self, ref, phone=None):
        queue = self.resolve(ref)
        if queue is None:
            raise ValueError("Unknown queue")
        endpoints = self.endpoints
        eligible = frozenset(self.eligible(queue.queue_id))
        members = []
        for member in queue.members:
            if phone and member != phone:
                continue
            endpoint = endpoints.get(member)
            state = self.agent_states[queue.queue_id][member]
            members.append({"phone": member, "state": state, "logged_in": state != "logged_out",
                "paused": state == "paused", "busy": bool(endpoint and endpoint.active_call_id),
                "available": member in eligible,
                "online": self._is_online(endpoint),
                "dnd": bool(endpoint and endpoint.dnd),
                **self._stats(queue.queue_id, member),
                "reserved_queue_id": self.reservations[member].queue_id if member in self.reservations else None,
                "reserved_attempt_id": next((identity for identity, (phone, _) in self.reservations[member].offers.items()
                    if phone == member), None) if member in self.reservations else None,
                "wrap_up_remaining": max(0, self.wrap_until.get(member, 0) - self.clock())})
            row = members[-1]
            reasons = []
            if not self.policies[queue.queue_id].enabled:
                reasons.append("queue_disabled")
            if state != "available":
                reasons.append(state)
            if not row["online"]:
                reasons.append("offline")
            if row["dnd"]:
                reasons.append("dnd")
            if row["busy"]:
                reasons.append("busy")
            if row["reserved_queue_id"]:
                reasons.append("reserved")
            if row["wrap_up_remaining"]:
                reasons.append("wrap_up")
            row["unavailable_reasons"] = reasons
            row["unavailable_reason"] = reasons[0] if reasons else None
        return {"queue_id": queue.queue_id, "name": queue.name,
                "policy": asdict(self.policies[queue.queue_id]),
                "waiting": len(self.waiting.get(queue.queue_id, ())), "members": members,
                "oldest_wait_seconds": max((max(0, self.clock() - ticket.enqueued)
                    for ticket in self.waiting.get(queue.queue_id, ())), default=0)}

    def phone_summary(self, endpoint_id):
        rows = []
        for queue in self.definitions.values():
            if endpoint_id not in queue.members:
                continue
            snapshot = self.get_state(queue.queue_id, endpoint_id)
            rows.append({"queue_id": queue.queue_id, "name": queue.name,
                         "waiting": snapshot["waiting"], **snapshot["members"][0]})
        return rows

    def roster_entries(self):
        return [RosterEntry(id=f"queue:{queue.queue_id}", name=queue.name,
            extension=queue.extension, ha_bridge=True,
            service=ServiceDestination(DirectoryService.QUEUE, queue.queue_id),
            metadata={"queue_enabled": self.policies[queue.queue_id].enabled,
                "endpoint_id": f"service:queue:{queue.queue_id}", "endpoint_kind": "service"})
            for queue in self.definitions.values()]

    async def close(self):
        self.stop()
        if self._unsub is not None:
            self._unsub()
        self._listeners.clear()
        if self.store is not None:
            await self.store.async_save(self._snapshot())


async def async_setup_queues(hass, entry):
    from homeassistant.helpers.storage import Store
    from ...configuration.group_config import async_apply_group_updates
    store = Store(hass, 1, f"voip_stack.queues.{entry.entry_id}")
    data = _storage_mapping(await store.async_load())
    policies = _storage_mapping(data.get("policies"))
    previous_ids = set(group_records(entry))
    # A saved form command can survive a restart before the update listener ran.
    await async_apply_group_updates(hass, entry)
    for item in group_subentries(entry):
        identity = item.data["group_id"]
        legacy = normalize_roster_key(item.data["name"])
        if (item.data["kind"] == "queue" and identity not in previous_ids
                and legacy in policies):
            try:
                from ...configuration.queue_config import initial_queue_policy

                policy = QueuePolicy.from_data(initial_queue_policy(policies[legacy]))
            except (ValueError, TypeError):
                continue
            saved_policy = asdict(policy)
            saved_policy.pop("agent_order", None)
            saved_policy.pop("enabled", None)
            hass.config_entries.async_update_subentry(entry, item,
                data={**item.data, "policy": saved_policy, "enabled": policy.enabled})
    manager = QueueManager(hass, entry, store=store)
    for key, value in policies.items():
        try:
            manager.policies[key] = QueuePolicy.from_data(value)
        except (ValueError, TypeError):
            continue
    operations = normalize_queue_operations(data)
    manager.agent_states = operations["agent_states"]
    manager.agent_stats = operations["agent_stats"]
    manager.round_robin = operations["round_robin"]
    manager.last_ended = operations["last_ended"]
    for identity, record in group_records(entry, "queue").items():
        legacy = normalize_roster_key(record["name"])
        if identity not in manager.agent_states and legacy in manager.agent_states:
            manager.agent_states[identity] = dict(manager.agent_states[legacy])
    entry.runtime_data.queues = manager
    manager.refresh()
    manager._unsub = entry.runtime_data.endpoints.subscribe(manager.endpoint_changed)
    return manager
