# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read-only phone projections shared by HA actions and state observers."""

from ..runtime.event_types import PHONE_STATE_CHANGED
from ..directory.mailbox_snapshot import mailbox_counts
from .mailbox_state import mailbox_state
from ..runtime.entry import integration_services as _integration_services


from . import call_occurrence


from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from types import SimpleNamespace
import logging

from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

from .dialog_info import snapshot, snapshot_all
from .call_presentation import incoming_offer_fields
from ...pbx.account.endpoint_registry import EndpointRegistryEvent, EndpointRegistryEventType
from ...pbx.call.phases import SessionPhase
from ..runtime.entry import require_runtime_data

_LOGGER = logging.getLogger(__name__)



@dataclass(frozen=True, slots=True)
class PhoneProjectionUpdate:
    """One shared projection update, separate from call ownership."""

    phones: dict
    removed: tuple[str, ...] = ()
    access_event: object = None
    closed: bool = False
    call_endpoints: tuple[str, ...] = ()


def phone_state_dto(phone, *, peer_readable, hass=None):
    """Expose the monitor's UI contract from the existing phone projection.

    Legacy ``phone_states`` retains its richer service/BLF-compatible shape.
    This detached view contains canonical call identities and display fields.
    """
    from ..configuration.entry import config_entry
    from .monitor_identity import account_photo, monitor_peer

    entry = config_entry(hass) if hass is not None else None
    owner = phone["endpoint_id"]
    photo = account_photo(hass, entry, owner) if entry else ""
    calls = []
    for call in phone["calls"]:
        peer_id = str(call.get("peer_endpoint_id") or "")
        readable = bool(peer_id and peer_readable(peer_id))
        calls.append({
            "id": str(call.get("call_id") or ""),
            "generation": int(call.get("generation") or 0),
            "leg_id": str(call.get("leg_id") or ""),
            "direction": "outgoing" if call["direction"] == "initiator" else "incoming",
            "state": call["state"],
            "held": bool(call.get("held")),
            "peer_endpoint_id": peer_id if readable else "",
            "peer_name": str(call.get("peer_name") or ""),
            "pickup_available": bool(call.get("pickup_available")),
            **(monitor_peer(hass, entry, owner, call, peer_readable) if entry else {}),
            **{key: call[key] for key in ("incoming_display_name", "caller_number", "ringtone_source") if key in call},
        })
    mailbox = phone["mailbox"]
    return {
        **{key: phone[key] for key in (
            "schema_version", "endpoint_id", "device_id", "name", "extension",
            "kind", "availability", "dnd", "state",
        )},
        **{key: phone.get(key, '') for key in ('account_device_id', 'hardware_device_id', 'account_username')},
        **({"photo": photo} if photo else {}),
        "calls": calls,
        "queues": list(phone.get("queues", ())),
        "ring_group": str(phone.get("ring_group") or ""),
        **({"paging_groups": list(phone["paging_groups"])} if "paging_groups" in phone else {}),
        "queue_states": deepcopy(phone.get("queue_states", [])),
        "mailbox": {key: mailbox[key] for key in ("enabled", "waiting", "new", "old")},
    }


def phone_states(hass, *, dialogs=None, endpoint_ids=None):
    """Build one detached projection, without changing call ownership."""
    runtime = require_runtime_data(hass)
    from ..configuration.paging_config import paging_group_memberships
    from ..configuration.entry import config_entry

    entry = config_entry(hass)
    paging = paging_group_memberships(entry) if entry is not None else None
    dialogs = snapshot_all(runtime) if dialogs is None else dialogs
    endpoints = runtime.endpoints.endpoints if endpoint_ids is None else (
        runtime.endpoints.get(identity) for identity in endpoint_ids
    )
    counts = mailbox_counts(hass)
    return {
        endpoint.endpoint_id: _phone_projection(hass, runtime, endpoint, dialogs, paging, counts)
        for endpoint in endpoints if endpoint is not None
    }


def phone_state(hass, endpoint_id, *, dialogs=None):
    """Project one current endpoint without building the rest of the roster."""
    runtime = require_runtime_data(hass)
    endpoint = runtime.endpoints.get(endpoint_id)
    if endpoint is None:
        return None
    from ..configuration.paging_config import paging_group_memberships
    from ..configuration.entry import config_entry

    entry = config_entry(hass)
    paging = paging_group_memberships(entry) if entry is not None else None
    if dialogs is None:
        dialogs = {endpoint.endpoint_id: snapshot(runtime, endpoint.endpoint_id)}
    return _phone_projection(hass, runtime, endpoint, dialogs, paging)


def _phone_projection(hass, runtime, endpoint, dialogs, paging, counts=None):
    """Use the same detached DTO for single-phone and full-roster readers."""
    states = tuple(
        item
        for item in dialogs.get(endpoint.endpoint_id, ())
        if item.state != "terminated"
    )
    ringing = any(
        item.state == "early" and item.direction == "recipient" for item in states
    )
    confirmed = tuple(item for item in states if item.state == "confirmed")
    state = (
        "ringing"
        if ringing
        else "held"
        if confirmed and all(item.held for item in confirmed)
        else "in_call"
        if confirmed
        else "calling"
        if states
        else "idle"
        if endpoint.availability.value == "available"
        else "unavailable"
    )
    calls = []
    for item in states:
        value = asdict(item)
        value["sip_call_id"] = value.pop("call_id")
        value["call_id"] = value.pop("session_id")
        value["pickup_available"] = (
            item.state == "early" and item.direction == "recipient"
        )
        if item.direction == "recipient" and item.state in {"trying", "proceeding", "early"}:
            session = runtime.sip.get_session(item.session_id, generation=item.generation)
            value.update(incoming_offer_fields(session, endpoint.endpoint_id))
        calls.append(value)
    from .account_fields import ha_phone_device_fields
    from ...pbx.plan.trunk_policy import EXTERNAL_CALL_ALLOWED_NUMBERS, external_call_denied
    config = runtime.transport_config
    return {
        "schema_version": 1,
        "endpoint_id": endpoint.endpoint_id,
        **ha_phone_device_fields(endpoint),
        'account_username': endpoint.username,
        "name": endpoint.name,
        "extension": endpoint.extension,
        "kind": endpoint.kind.value,
        "availability": endpoint.availability.value,
        "dnd": endpoint.dnd,
        "allow_external_calls": not external_call_denied(config, endpoint.endpoint_id),
        "external_call_exception_count": len(config.get(EXTERNAL_CALL_ALLOWED_NUMBERS, {}).get(endpoint.endpoint_id, ())),
        "queues": list(endpoint.queues),
        "ring_group": endpoint.ring_group,
        "conference_group": endpoint.conference_group,
        "conference_ring": endpoint.conference_ring,
        **({"paging_groups": list(paging.get(endpoint.endpoint_id, ()))} if paging is not None else {}),
        "queue_states": (runtime.queues.phone_summary(endpoint.endpoint_id)
                         if getattr(runtime, "queues", None) is not None else []),
        "state": state,
        "calls": calls,
        "mailbox": mailbox_state(hass, endpoint.endpoint_id, counts=counts),
    }


class PhoneStateObserver:
    """One runtime-owned projection feeds HA and SIP without per-card scans."""

    def __init__(self, hass):
        self.hass = hass
        self.listeners = set()
        self.activity_listeners = set()
        self.dialog_listeners = set()
        self.media_listeners = set()
        self.projection_listeners = set()
        self.access_unsubscribers = []
        self.registry_change = None
        self.unsubscribers = []
        self.previous = {}
        self.dialogs = {}
        self.activity = {"phones": [], "parked": []}

    def monitor_activity(self, phones):
        """Link occupied slots only to occurrences already visible to this reader."""
        if not self.activity["parked"]:
            return self.activity
        slots = {(dialog.session_id, dialog.generation): slot
                 for slot in self.activity["parked"]
                 for dialog in self.dialogs.get("parking:" + slot, ())}
        linked = [{"slot": slot, "endpoint_id": identity, "id": call["id"], "generation": call["generation"]}
                  for identity, phone in phones.items() for call in phone["calls"]
                  if (slot := slots.get((call["id"], call["generation"])))]
        return {**self.activity, "parked_calls": linked} if linked else self.activity

    def _start(self):
        from ..configuration.const import EVENT_QUEUE_CHANGED
        from ..configuration.const import EVENT_VOICEMAIL_CHANGED
        from ..configuration.const import PARKING_CHANGED
        from .dialog_info import activity_snapshot

        if self.unsubscribers:
            return
        runtime = require_runtime_data(self.hass)
        self.dialogs = snapshot_all(runtime)
        self.previous = phone_states(self.hass, dialogs=self.dialogs)
        self.activity = activity_snapshot(runtime, dialogs=self.dialogs)
        self.unsubscribers = [
            self.hass.bus.async_listen(name, self.refresh)
            for name in (EVENT_VOICEMAIL_CHANGED, PARKING_CHANGED, EVENT_QUEUE_CHANGED)
        ]
        self.unsubscribers.append(runtime.sip.subscribe_state(self._committed))
        self.unsubscribers.append(runtime.sip.subscribe_terminating(self._terminating))
        self.unsubscribers.append(runtime.endpoints.subscribe(self._endpoint_changed))

    @callback
    def _committed(self, snapshot):
        # Terminal DTOs carry their ending occurrence through the state path;
        # only live ownership changes need an unchanged-phone supplement.
        endpoints = set()
        if snapshot.phase != SessionPhase.TERMINATED:
            endpoints.update(snapshot.participants)
            endpoints.update(leg.endpoint_id for leg in snapshot.legs if leg.endpoint_id)
        self._refresh_call(snapshot, call_endpoints=tuple(sorted(endpoints)))

    @callback
    def _terminating(self, session):
        """Remove the dialog while retaining its last committed occurrence for automations."""
        if self.unsubscribers and session.answer_committed and session.committed_state is not None:
            self._refresh_call(session.committed_state)

    @callback
    def _refresh_call(self, snapshot, *, call_endpoints=()):
        runtime = require_runtime_data(self.hass)
        self.refresh(SimpleNamespace(
            event_type="call_commit",
            data=self._call_fields(runtime.sip, snapshot),
            context=runtime.sip.ha_context(snapshot.call_id),
        ), call_endpoints=call_endpoints)

    def _call_fields(self, registry, snapshot):
        fields = {"call_id": snapshot.call_id, "generation": snapshot.generation,
                "sequence": snapshot.sequence, "revision": snapshot.revision,
                "state": snapshot.state, "caller": snapshot.caller,
                "callee": snapshot.callee, "route_kind": snapshot.route_kind,
                "event_type": "state_changed", "scope": "call_commit",
                **call_occurrence.event_fields(registry, snapshot.call_id, snapshot.state)}
        from .trunk_events import add_trunk_names

        add_trunk_names(self.hass, fields)
        return fields

    @callback
    def _endpoint_changed(self, event: EndpointRegistryEvent):
        previous = event.previous
        if previous is not None and previous.endpoint_id != event.endpoint.endpoint_id:
            identity = event.endpoint.endpoint_id
            before = self.previous.pop(previous.endpoint_id, None)
            if before is not None:
                self.previous[identity] = {**before, 'endpoint_id': identity}
            if previous.endpoint_id in self.dialogs:
                self.dialogs[identity] = self.dialogs.pop(previous.endpoint_id)
        if (
            event.event_type is EndpointRegistryEventType.UPDATED
            and previous is not None
            and replace(event.endpoint, active_call_id=previous.active_call_id)
            == previous
        ):
            # Claims precede the committed call projection and its action context.
            # Call events publish those transitions; registry events cover identity
            # and availability changes independently of a call.
            return
        self.refresh(dialogs=self.dialogs)
        if previous is not None and (
            previous.entity_ids != event.endpoint.entity_ids
            or previous.ha_device_id != event.endpoint.ha_device_id
            or previous.kind != event.endpoint.kind
        ):
            self._access_changed(event)

    def subscribe(self, listener, *, kind="state"):
        self._start()
        listeners = {
            "state": self.listeners,
            "activity": self.activity_listeners,
            "dialog": self.dialog_listeners,
            "media": self.media_listeners,
            "projection": self.projection_listeners,
        }[kind]
        listeners.add(listener)
        if kind == "projection" and not self.access_unsubscribers:
            from homeassistant.auth import EVENT_USER_UPDATED, EVENT_USER_REMOVED
            from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED

            self.access_unsubscribers = [
                self.hass.bus.async_listen(EVENT_USER_UPDATED, self._access_changed),
                self.hass.bus.async_listen(EVENT_USER_REMOVED, self._access_changed),
                self.hass.bus.async_listen(EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed),
            ]

            store = require_runtime_data(self.hass).contacts
            if store is not None:
                self.access_unsubscribers.append(store.subscribe(
                    lambda: self._deliver(self.projection_listeners, PhoneProjectionUpdate(self.previous))))

        def unsubscribe():
            listeners.discard(listener)
            if not self.projection_listeners:
                self._stop_access_observation()
            if not (self.listeners or self.activity_listeners or self.dialog_listeners or self.media_listeners or self.projection_listeners):
                self._stop()

        return unsubscribe

    @callback
    def media_changed(self, token):
        """Notify native diagnostics without generating call-state or BLF events."""
        self._deliver(self.media_listeners, token)

    def _stop(self):
        self._stop_access_observation()
        for unsubscribe in self.unsubscribers:
            unsubscribe()
        self.unsubscribers.clear()
        self.previous = {}
        self.dialogs = {}
        self.activity = {"phones": [], "parked": []}

    def _stop_access_observation(self):
        for unsubscribe in self.access_unsubscribers:
            unsubscribe()
        self.access_unsubscribers.clear()
        if self.registry_change is not None:
            self.registry_change.cancel()
            self.registry_change = None

    @callback
    def _registry_changed(self, event):
        """Entities added together are one access change for every open card."""
        if self.registry_change is None:
            self.registry_change = self.hass.loop.call_soon(self._registry_settled, event)

    @callback
    def _registry_settled(self, event):
        self.registry_change = None
        self._access_changed(event)

    @callback
    def _access_changed(self, event):
        # Access changes reuse the cached projection and never scan call sessions.
        self._deliver(self.projection_listeners, PhoneProjectionUpdate({}, access_event=event))

    @staticmethod
    def _deliver(listeners, *args):
        for listener in tuple(listeners):
            try:
                listener(*args)
            except Exception:
                _LOGGER.exception("Phone state observer failed")

    @callback
    def refresh(self, event=None, *, dialogs=None, call_endpoints=()):
        from .dialog_info import activity_snapshot
        from ..configuration.const import CALL_EVENT
        from ..configuration.const import PARKING_CHANGED

        runtime = require_runtime_data(self.hass)
        if dialogs is None:
            dialogs = (
                snapshot_all(runtime)
                if event is None or event.event_type in {CALL_EVENT, PARKING_CHANGED, "call_commit"}
                else self.dialogs
            )
        if event is not None and event.event_type == "call_commit" and self.previous:
            # Claims can move between calls or disappear before the terminal
            # commit. Include changed and vanished dialogs as well as the
            # current participants whose incoming offer may have changed.
            affected = set(call_endpoints)
            affected.update(identity for identity in self.dialogs.keys() | dialogs.keys()
                            if self.dialogs.get(identity) != dialogs.get(identity))
            updated = phone_states(self.hass, dialogs=dialogs, endpoint_ids=affected)
            current = self.previous | updated
            compare = updated.keys()
        else:
            current = phone_states(self.hass, dialogs=dialogs)
            compare = self.previous.keys() | current.keys()
        activity = activity_snapshot(runtime, dialogs=dialogs)
        previous, self.previous = self.previous, current
        previous_dialogs, self.dialogs = self.dialogs, dialogs
        previous_activity, self.activity = self.activity, activity
        event_data = getattr(event, "data", {}) or {}
        context = getattr(event, "context", None)
        changed, removed = {}, []
        for identity in compare:
            before, after = previous.get(identity), current.get(identity)
            if before == after:
                continue
            if after is None:
                removed.append(identity)
            else:
                changed[identity] = after
            payload = {
                "endpoint_id": identity,
                "previous": before,
                "phone": after,
                "removed": after is None,
            }
            phone_context = context
            if event_data.get("call_id"):
                candidates = (after or {}).get("calls", ()) or (before or {}).get("calls", ())
                selected = next((item for item in candidates
                                 if item["call_id"] == event_data["call_id"]),
                                candidates[0] if candidates else None)
                selected_id = selected["call_id"] if selected else event_data["call_id"]
                session = runtime.sip.get_session(selected_id)
                payload["call"] = (
                    self._call_fields(runtime.sip, session.committed_state)
                    if selected_id != event_data["call_id"] and session is not None
                    and session.committed_state is not None else dict(event_data)
                )
                phone_context = runtime.sip.ha_context(selected_id)
            from .account_fields import ha_event_payload
            projected = ha_event_payload(self.hass, payload)
            for field in ('phone', 'call'):
                if isinstance(projected.get(field), dict):
                    projected[field] = ha_event_payload(self.hass, projected[field])
            self.hass.bus.async_fire(PHONE_STATE_CHANGED, deepcopy(projected), context=phone_context)
            self._deliver(self.listeners, payload, phone_context)
        if changed or removed or call_endpoints or previous_activity != activity:
            # Closing a losing HA leg changes its account's media/control view
            # even when the SIP dialog DTO was already confirmed. Keep those
            # commit endpoints on this projection path; dialog/presence streams
            # retain their existing change suppression. Slot-only activity
            # changes belong to this same ordered projection notification.
            self._deliver(self.projection_listeners, PhoneProjectionUpdate(
                changed, tuple(removed), call_endpoints=call_endpoints))
        if changed or removed or previous_dialogs != dialogs:
            self._deliver(self.dialog_listeners, dialogs)
        if previous_activity != activity:
            self._deliver(self.activity_listeners, activity)

    async def close(self):
        removed = tuple(self.previous)
        self._stop()
        self._deliver(self.projection_listeners, PhoneProjectionUpdate({}, removed, closed=True))
        self.listeners.clear()
        self.activity_listeners.clear()
        self.dialog_listeners.clear()
        self.media_listeners.clear()
        self.projection_listeners.clear()


def phone_state_observer(hass):
    runtime = require_runtime_data(hass)
    owner = runtime.sip
    if owner is None or not owner.active:
        raise ServiceValidationError("VoIP Stack is not ready")
    observer = _integration_services(hass).get("phone_state")
    if observer is None:
        observer = PhoneStateObserver(hass)
        _integration_services(hass).adopt("phone_state", observer, closer=observer.close)
    return observer
