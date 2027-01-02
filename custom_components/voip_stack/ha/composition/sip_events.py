# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Connect the SIP event server to the active entry and native HA events."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace

from homeassistant.core import HomeAssistant, callback

from ...drivers.sip.dialog_info import DialogRecipient, DialogState, IndicatorState
from ...drivers.sip.event_services import DialogIndex, DialogPresentations, MailboxCounts, Unsubscribe
from ...drivers.sip.event_methods import SipApplicationMethods
from ...drivers.sip.queue_blf import parse_queue_agent_resource, queue_agent_resource, queue_agent_snapshot
from ...drivers.sip.sip_registrar import SipRegistrar
from ...pbx.plan.directory import QueueAgentDestination
from ...apps.queue.agent import queue_agent_address
from ...pbx.plan.feature_address import is_direct_number_key
from ..sip.direct_number import (direct_number_resource, direct_number_snapshot, is_direct_number_resource,
                                 observe_direct_number)
from ..configuration.const import (
    CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES,
    EVENT_SIP_MESSAGE, EVENT_SIP_PRESENCE,
)
from ..runtime.entry import (
    endpoint_directory, get_queue_manager, require_runtime_data, runtime_data, sip_trunks,
)


@dataclass(frozen=True, slots=True)
class HAEventServices:
    hass: HomeAssistant

    @property
    def calls(self):
        runtime = runtime_data(self.hass)
        return runtime.sip if runtime is not None else None

    @property
    def endpoints(self):
        runtime = runtime_data(self.hass)
        return runtime.endpoints if runtime is not None else None

    @property
    def trunks(self):
        return sip_trunks(self.hass)

    @property
    def max_dialog_expiry(self) -> int:
        runtime = runtime_data(self.hass)
        config = runtime.transport_config if runtime is not None else {}
        return int(config.get(CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES))

    def inbound_server(self, call_id: str):
        from ..sip.signaling import inbound_server
        return inbound_server(require_runtime_data(self.hass), call_id)[0]

    async def discover_profile(self, request, address, transport, sender=None):
        runtime = runtime_data(self.hass)
        discovery = runtime.phone_discovery if runtime is not None else None
        if discovery is not None and discovery.owned():
            return await discovery.handle(request, address, transport, sender)
        return None

    def dialog_target(self, target: str, username: str) -> str:
        from ..configuration.parking_config import parking_address

        directory = endpoint_directory(self.hass)
        endpoint = directory.resolve(target)
        parking = parking_address(self.hass, target)
        if parking is not None and parking[1]:
            return "parking:" + parking[1]
        from ..configuration.voicemail_config import mailbox_codes

        if (key := QueueAgentDestination.parse(target, mailbox_codes(self.hass))) is not None:
            owner = directory.by_username(username)
            address = queue_agent_address(get_queue_manager(self.hass), key, owner.endpoint_id) if owner else None
            return queue_agent_resource(address) if address is not None else ""
        if is_direct_number_key(target):
            return direct_number_resource(require_runtime_data(self.hass), directory.by_username(username))
        return endpoint.endpoint_id if endpoint is not None else ""

    def all_dialogs(self) -> DialogIndex:
        from ..presentation.dialog_info import snapshot_all
        return snapshot_all(require_runtime_data(self.hass))

    def dialog_states(self, target: str, *, dialogs: DialogIndex | None = None,
                      recipient: DialogRecipient | None = None,
                      presentations: DialogPresentations | None = None) -> tuple[DialogState, ...] | None:
        from ..presentation.dialog_info import snapshot
        from ..configuration.parking_config import parking_address

        runtime = require_runtime_data(self.hass)
        options = frozenset()
        if recipient is not None and runtime.physical_phones is not None:
            handset = recipient.username, recipient.address, recipient.transport
            phones = runtime.physical_phones
            if presentations is None:
                options = phones.dialog_presentation(*handset)
            else:
                if presentations.resolve is None:
                    presentations.resolve = phones.dialog_presentation_batch()
                if handset not in presentations.options:
                    presentations.options[handset] = presentations.resolve(*handset)
                options = presentations.options[handset]
        if (address := parse_queue_agent_resource(target)) is not None:
            return queue_agent_snapshot(runtime.queues, address, login_available="login_available" in options)
        if is_direct_number_resource(target):
            return direct_number_snapshot(runtime, target)
        if target.startswith("parking:"):
            if parking_address(self.hass, target.removeprefix("parking:")) is None:
                return None
        elif runtime.endpoints.get(target) is None:
            return None
        states = dialogs.get(target, ()) if dialogs is not None else snapshot(runtime, target)
        if (recipient is not None and "explicit_idle" in options and not target.startswith("parking:")
                and not any(state.state != "terminated" for state in states)):
            identity = recipient.previous_id or (states[0].identity if states else target)
            return (IndicatorState(identity, "terminated", "recipient"),)
        if "hold_as_busy" in options:
            # Omit the optional rendering indication only for this subscriber.
            # Project before comparing snapshots, including on a fresh SUBSCRIBE.
            return tuple(replace(state, held=False, rendering="") if state.held or state.rendering else state
                         for state in states)
        return states

    def observe_dialogs(self, changed: Callable[[DialogIndex], None]) -> Unsubscribe:
        from ..presentation.phone_state import phone_state_observer
        return phone_state_observer(self.hass).subscribe(changed, kind="dialog")

    def observe_keys(self, changed: Callable[..., None]) -> Unsubscribe:
        """Follow the settings behind lamps that do not represent a call."""
        manager = get_queue_manager(self.hass)
        queues = manager.subscribe(changed) if manager is not None else None
        direct = observe_direct_number(self.hass, changed)

        def release() -> None:
            direct()
            if queues is not None:
                queues()

        return release

    def observe_presence(self, changed: Callable[[str, bool], None]) -> Unsubscribe:
        from ..presentation.phone_state import phone_state_observer

        @callback
        def observed(change, _context=None):
            before, after = change.get("previous"), change.get("phone")
            if before is None or after is None or before["availability"] != after["availability"]:
                changed(change["endpoint_id"], after is None)

        return phone_state_observer(self.hass).subscribe(observed)

    def own_mailbox_alias(self, target: str) -> bool:
        """The personal address or its current keypad code can stand for the subscriber."""
        from ...pbx.plan.feature_address import Feature
        from ..configuration.voicemail_config import mailbox_codes, mailbox_routes_available

        codes = mailbox_codes(self.hass)
        if target != codes.own and target.casefold() != Feature.MAILBOX:
            return False
        directory = self.endpoints
        try:
            codes.validate()
            return directory is not None and directory.resolve(target) is None and mailbox_routes_available(self.hass)
        except ValueError:
            # Invalid saved codes and ambiguous runtime routes fail closed.
            return False

    async def mailbox(self, endpoint_id: str) -> MailboxCounts | None:
        from ..media.mailbox import get_archive
        from ..configuration.mailbox_config import mailbox_settings

        if not mailbox_settings(self.hass, endpoint_id).get("enabled"):
            return None
        archive = await get_archive(self.hass)
        return archive if mailbox_settings(self.hass, endpoint_id).get("enabled") else None

    def observe_mailbox(self, changed: Callable[[str, bool], None]) -> Unsubscribe:
        from ..configuration.const import EVENT_VOICEMAIL_CHANGED

        @callback
        def observed(event):
            changed(event.data.get("endpoint_id", ""), bool(event.data.get("removed")))

        return self.hass.bus.async_listen(EVENT_VOICEMAIL_CHANGED, observed)

    async def set_dnd(self, endpoint_id: str, enabled: bool) -> None:
        from ..services.account_policy import async_set_endpoint_dnd
        await async_set_endpoint_dnd(self.hass, endpoint_id, enabled)

    def message_received(self, sender: str, recipient: str, content_type: str, message: str) -> None:
        from ..media.messages import record_incoming

        self.hass.bus.async_fire(EVENT_SIP_MESSAGE, {
            "sender": sender, "recipient": recipient, "content_type": content_type, "message": message,
        })

        record_incoming(self.hass, sender, recipient, message)

    def presence_published(self, account: str, expires: int) -> None:
        self.hass.bus.async_fire(EVENT_SIP_PRESENCE, {
            "account": account, "published": bool(expires), "expires": expires,
        })


def compose_sip_application(hass: HomeAssistant, registrar: SipRegistrar) -> SipApplicationMethods:
    """Install one event server for this registrar, including its observers and timers."""
    return SipApplicationMethods(HAEventServices(hass), registrar)
