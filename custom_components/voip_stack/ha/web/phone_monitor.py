# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Passive, endpoint-authorized WebSocket views of the shared phone projection."""

from copy import deepcopy

from homeassistant.auth import EVENT_USER_REMOVED, EVENT_USER_UPDATED
from homeassistant.core import callback
from homeassistant.exceptions import Unauthorized

from .authorization import require_websocket_endpoint_read, require_websocket_read
from .phone_views import phone_views


class PhoneSubscriptionAccess:
    """Shared read boundary for phone streams, independent of media ownership."""

    def __init__(self, hass, connection):
        self.hass = hass
        self.connection = connection
        self.revoked = False

    @property
    def active(self):
        user = self.connection.user
        return bool(not self.revoked and user is not None and getattr(user, "id", "")
                    and getattr(user, "is_active", True))

    def terminal_reason(self, update):
        event = update.access_event
        user_id = getattr(self.connection.user, "id", None)
        if (event is not None and event.event_type == EVENT_USER_REMOVED
                and event.data.get("user_id") == user_id):
            self.revoked = True
        return "runtime_unloaded" if update.closed else "permissions_revoked" if not self.active else ""

    def readable(self, endpoint):
        if not self.active or endpoint is None:
            return False
        try:
            require_websocket_endpoint_read(self.hass, self.connection, endpoint)
        except Unauthorized:
            return False
        return True


class PhoneStateSubscription:
    """Stream a snapshot and changed DTOs, retaining no routing/media ownership.

    Events are ``{kind: 'snapshot', revision: 1, phones: [...]}``, followed by
    ``{kind: 'delta', revision: 2, phones: [...], removed: [...]}``. Revision is
    local to this subscription. Reconnecting starts with a new full snapshot.
    Optional ``activity`` is the globally READ-authorized activity projection
    under that same revision. Delta omission means unchanged; null retracts it.
    Snapshot omission means unavailable, never permission inherited from a
    previously closed subscription. Endpoint READ does not grant global READ.
    ``{kind: 'closed', reason: 'runtime_unloaded' | 'permissions_revoked'}``
    retracts the entire projection and terminates this subscription.
    """

    def __init__(self, hass, connection, msg_id):
        self.hass = hass
        self.connection = connection
        self.msg_id = msg_id
        self.revision = 0
        self.sent = {}
        self.sent_activity = None
        self.closed = False
        self.access = PhoneSubscriptionAccess(hass, connection)
        self.observer = None
        self.unsubscribe = None

    def _readable(self, endpoint_id):
        return self.access.readable(self.hass_runtime.endpoints.get(endpoint_id))

    @callback
    def start(self):
        from ..runtime.entry import require_runtime_data

        if not self.access.active:
            raise Unauthorized(permission="read", user_id=getattr(self.connection.user, "id", None))
        self.hass_runtime = require_runtime_data(self.hass)
        self.views = phone_views(self.hass)
        self.observer = self.views.observe()
        self.unsubscribe = self.observer.subscribe(self._changed, kind="projection")
        self.connection.subscriptions[self.msg_id] = self.close
        try:
            self.connection.send_result(self.msg_id)
            self._publish(snapshot=True)
        except Exception:
            self.close()
            raise

    @callback
    def _changed(self, update):
        if self.closed:
            return
        event = update.access_event
        if event is not None and event.event_type in (EVENT_USER_UPDATED, EVENT_USER_REMOVED):
            if event.data.get("user_id") != self.connection.user.id:
                return
        terminal = self.access.terminal_reason(update)
        try:
            if terminal:
                self.connection.send_event(self.msg_id, {"kind": "closed", "reason": terminal})
            else:
                self._publish(update=update)
        except Exception:
            self.close()
            raise
        if terminal:
            self.close()

    def _publish(self, *, snapshot=False, update=None):
        # Reuse the single observer's cached state. Per-user filtering never
        # recomputes dialogs, opens a media owner or changes browser presence.
        permissions = {}

        def readable(identity):
            if identity not in permissions:
                permissions[identity] = self._readable(identity)
            return permissions[identity]

        if snapshot or update.access_event is not None or update.closed:
            current = {}
            changed_phones = self.observer.previous
        else:
            current = dict(self.sent)
            changed_phones = dict(update.phones)
            # A SIP UPDATE can change the URI without changing the display
            # name. Recheck client and photo ownership on those commits too.
            for identity in update.call_endpoints:
                if identity in self.observer.previous:
                    changed_phones[identity] = self.observer.previous[identity]
            # Joining or leaving changes the remaining participants' view even
            # when their own media and call phases remain unchanged.
            if update.call_endpoints or update.removed or update.phones:
                for identity, phone in self.sent.items():
                    if identity in self.observer.previous and any(
                            "conference_count" in call or "paging_speaker" in call for call in phone["calls"]):
                        changed_phones[identity] = self.observer.previous[identity]
            for identity in update.removed:
                current.pop(identity, None)
            # A deleted peer loses its endpoint link while its already visible
            # caller label remains useful on the surviving conversation.
            if update.removed:
                deleted = set(update.removed)
                changed_phones.update(
                    (identity, self.observer.previous[identity])
                    for identity, phone in self.sent.items()
                    if identity in self.observer.previous and any(
                        call["peer_endpoint_id"] in deleted for call in phone["calls"]
                    )
                )
        for identity, phone in changed_phones.items():
            if readable(identity):
                current[identity] = self.views.monitor_row(phone, peer_readable=readable)
            else:
                current.pop(identity, None)
        changed = [phone for identity, phone in current.items() if self.sent.get(identity) != phone]
        removed = sorted(self.sent.keys() - current.keys())
        activity = None
        if self.access.active:
            try:
                require_websocket_read(self.hass, self.connection)
            except Unauthorized:
                pass
            else:
                activity = self.observer.monitor_activity(current)
        activity_changed = activity != self.sent_activity
        if not snapshot and not (changed or removed or activity_changed):
            return
        self.revision += 1
        self.sent = current
        payload = {
            "kind": "snapshot" if snapshot else "delta",
            "revision": self.revision,
            "phones": list(current.values()) if snapshot else changed,
        }
        if not snapshot:
            payload["removed"] = removed
        if activity_changed or (snapshot and activity is not None):
            payload["activity"] = deepcopy(activity)
            self.sent_activity = deepcopy(activity)
        self.connection.send_event(self.msg_id, payload)

    @callback
    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.unsubscribe is not None:
            self.unsubscribe()
            self.unsubscribe = None
        # HA owns this dictionary and may currently be iterating values() in
        # ActiveConnection.async_handle_close. Only release our own resources.
        self.sent.clear()
        self.sent_activity = None
        self.observer = None
        self.hass_runtime = None
