# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP MESSAGE, PUBLISH, SUBSCRIBE, NOTIFY and REFER owned by one event server."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace, field
import secrets
import logging
import re
import time
from weakref import WeakValueDictionary
from .presence_document import endpoint_pidf, valid_pidf, merged_pidf

from ...core import sip, sip_transfer
from ...core.sip_dialog import SubscriptionDialog
from ...core.sip_auth import SipDigestCredentials
from ...core.task_runtime import create_deferred_task
from ...core.task_cleanup import async_wait_for_cleanup
from . import calls as sip_calls
from .dialog_info import DialogRecipient, document, filter_dialogs, subscription_filter
from .dialog_lease import DialogLease, RESTART_EVENTS
from .event_services import DialogPresentations, MailboxCounts, SipEventServices
from .sip_listener_request import SipFollowUpRequest, SipRequestResult
from .sip_registrar import AuthenticatedOutboundFlow, SipRegistrar, SipRegistration
from .trunk_identity import identify_inbound_trunk

_LOGGER = logging.getLogger(__name__)

# Sixty-four dialog/presence pairs plus four account MWI usages.
# Retiring notifiers retain their slot until their transaction is released.
MAX_EVENT_USAGES_PER_SUBSCRIBER = 132
MAX_EVENT_USAGES = 2048
_PERSONAL_EVENTS = frozenset({"as-feature-event", "message-summary"})


@dataclass(slots=True)
class SipApplicationMethods:
    """Handle non-call requests without adding another SIP state machine."""

    host: SipEventServices
    registrar: SipRegistrar
    publications: dict[str, "SipPresencePublication"] = field(default_factory=dict, init=False)
    subscriptions: dict[str, "SipEventSubscription"] = field(default_factory=dict, init=False)
    tasks: set[asyncio.Task[object]] = field(default_factory=set, init=False)
    publication_timers: dict[str, asyncio.TimerHandle] = field(default_factory=dict, init=False)
    subscription_timers: dict[str, asyncio.TimerHandle] = field(default_factory=dict, init=False)
    mailbox_archive: MailboxCounts | None = None
    mailbox_unsubscribe: Callable[[], None] | None = None
    account_unsubscribe: Callable[[], None] | None = None
    dialog_unsubscribe: Callable[[], None] | None = None
    presence_unsubscribe: Callable[[], None] | None = None
    queue_unsubscribe: Callable[[], None] | None = None
    feature_unsubscribe: Callable[[], None] | None = None
    notifiers: dict[int, "SipEventSubscription"] = field(default_factory=dict)
    coalesced_notifications: int = 0
    rejected_subscriptions: int = 0
    subscription_rejections: dict[str, tuple[float, int]] = field(default_factory=dict)
    task_failures: int = 0
    peak_notifiers: int = 0
    _next_blf_cseq: int = field(default=1, init=False)
    signaling_leases: dict[int, asyncio.Task] = field(default_factory=dict)
    event_clients: WeakValueDictionary = field(default_factory=WeakValueDictionary)
    response_cache: dict[tuple, tuple[float, object]] = field(default_factory=dict)
    response_cache_timer: asyncio.TimerHandle | None = None
    stopping: bool = False
    gruu_id: str = ""

    _stop_task: asyncio.Task[None] | None = field(default=None, init=False)

    def __post_init__(self) -> None:
        self.account_unsubscribe = self.registrar.subscribe_account_changes(self._accounts_changed)

    async def handle(
        self,
        request: sip.SipMessage,
        addr: tuple[str, int],
        transport: str,
        follow_up_sender: "SipFollowUpSender | None" = None,
        *, flow_trunk_id: str = "", request_flow: object | None = None,
    ) -> SipRequestResult:
        if self.stopping:
            return SipRequestResult(503, "Service Unavailable")
        if (request.method == "SUBSCRIBE"
                and request.header("Event").partition(";")[0].strip().casefold() == "ua-profile"):
            result = await self.host.discover_profile(request, addr, transport, follow_up_sender)
            if result is not None:
                return result
        try:
            subscriber = sip.parse_sip_uri(_uri_from_header(request.header("From"))).user
        except (ValueError, sip.SipError):
            subscriber = ""
        account = self.registrar.account_for_source(addr, transport, username=subscriber)
        if account is None and request.method == "MESSAGE":
            # A single authenticated identity can supply an untrusted display
            # From; a shared flow must identify one of its registered accounts.
            account = self.registrar.account_for_source(addr, transport)
        if request.method == "REFER":
            return self._refer(request, addr, transport, account, follow_up_sender, flow_trunk_id,
                request_flow=request_flow)
        if request.method == "SUBSCRIBE" and request.header("Event").partition(";")[0].strip().casefold() == "refer":
            for subscription in self.subscriptions.values():
                notifier = subscription.refer_notifier
                if notifier is not None and notifier.dialog.key.call_id == request.header("Call-ID"):
                    status, reason, headers = notifier.refresh(request)
                    return SipRequestResult(status, reason, headers=headers, to_tag=subscription.to_tag)
            return SipRequestResult(481, "Subscription Does Not Exist")
        if account is None:
            current = self._owned_unsubscribe(request, addr, transport, follow_up_sender)
            if current is not None:
                return self._subscribe(request, addr, current.subscriber, follow_up_sender,
                    mailbox_id=current.mailbox_id, dialog_endpoint_id=current.dialog_endpoint_id,
                    transport=transport)
            return SipRequestResult(403, "Forbidden")
        if not account.enabled:
            return SipRequestResult(403, "Forbidden")
        if request.method == "MESSAGE":
            return self._message(request, account.username)
        if request.method == "PUBLISH":
            return self._publish(request, account.username)
        if request.method == "SUBSCRIBE":
            return await self._subscribe_event(request, addr, transport, account, follow_up_sender)
        return SipRequestResult(405, "Method Not Allowed")

    async def _subscribe_event(self, request, addr, transport, account, follow_up_sender, *, resumed=None):
        """Apply the same resource permissions and observers to live and restored watches."""
        event = request.header("Event").partition(";")[0].strip().lower()
        if event == "as-feature-event":
            return await self._feature_subscribe(request, addr, transport, account, follow_up_sender, resumed=resumed)
        mailbox_id = ""
        dialog_endpoint_id = ""
        if event == "dialog":
            try:
                target = sip.parse_sip_uri(request.uri).user
                dialog_endpoint_id = self.host.dialog_target(target, account.username)
            except (ValueError, sip.SipError):
                return SipRequestResult(400, "Bad Request")
            if not dialog_endpoint_id:
                return SipRequestResult(404, "Not Found")
            if request.body:
                return SipRequestResult(415, "Unsupported Media Type")
        if event == "message-summary":
            try:
                target = sip.parse_sip_uri(request.uri).user
            except (ValueError, sip.SipError):
                return SipRequestResult(400, "Bad Request")
            if not self._own_mailbox_target(target, account.username):
                return SipRequestResult(403, "Forbidden")
            directory = self.host.endpoints
            endpoint = directory.by_username(account.username) if directory is not None else None
            if endpoint is None:
                return SipRequestResult(404, "Not Found")
            generation = self.registrar.authentication_generation(account.username)
            archive = await self.host.mailbox(endpoint.endpoint_id)
            if self.stopping:
                return SipRequestResult(503, "Service Unavailable")
            # The first archive load can outlive a credential, route or mailbox change.
            if (self.registrar.authentication_generation(account.username) != generation
                    or self.registrar.account_for_source(addr, transport, username=account.username) is None
                    or not self._own_mailbox_target(target, account.username)):
                return SipRequestResult(403, "Forbidden")
            directory = self.host.endpoints
            owner = directory.by_username(account.username) if directory is not None else None
            if archive is None or owner is None or owner.endpoint_id != endpoint.endpoint_id:
                return SipRequestResult(404, "Not Found")
            self.mailbox_archive = archive
            mailbox_id = endpoint.endpoint_id
        result = self._subscribe(
            request,
            addr,
            account.username,
            follow_up_sender,
            mailbox_id=mailbox_id,
            dialog_endpoint_id=dialog_endpoint_id,
            resumed=resumed,
            transport=transport,
        )
        if (event == "message-summary" and result.status == 200 and self.mailbox_unsubscribe is None
                and _subscription_key(request) in self.subscriptions):
            self.mailbox_unsubscribe = self.host.observe_mailbox(self._mailbox_changed)
        if event == "dialog" and result.status == 200 and _subscription_key(request) in self.subscriptions:
            self._observe_dialogs()
        if (event == "presence" and result.status == 200 and self.presence_unsubscribe is None
                and any(item.presence_endpoint_id for item in self.subscriptions.values())):
            self.presence_unsubscribe = self.host.observe_presence(self._presence_changed)
        return result

    def _observe_dialogs(self):
        if self.dialog_unsubscribe is None:
            self.dialog_unsubscribe = self.host.observe_dialogs(
                lambda dialogs: self._notify_dialog_changes(dialogs=dialogs))
        if self.queue_unsubscribe is None:
            self.queue_unsubscribe = self.host.observe_queues(self._notify_dialog_changes)

    def suspend_dialogs(self) -> dict[str, list[DialogLease]]:
        """Freeze NOTIFY sequence allocation before the orderly registrar flush."""
        if self.stopping:
            return {}
        self.stopping = True
        now, wall = asyncio.get_running_loop().time(), time.time()
        bindings = {r.capability_generation: r for r in self.registrar.registrations.values()
                    if r.transport.upper() == "UDP" and r.expires_at > wall}
        saved: dict[str, list[DialogLease]] = {}
        for item in tuple(self.subscriptions.values()):
            if item.event not in RESTART_EVENTS or item.notify_terminated or item.refer_notifier is not None:
                continue
            if item.notify_task is not None:
                item.notify_task.cancel()
            binding = bindings.get(item.registration_generation)
            if (binding is None or item.expires_at <= now or not item.authentication_generation
                    or item.authentication_generation != self.registrar.authentication_generation(item.subscriber)):
                continue
            try:
                lease = DialogLease.capture(item, binding, wall + (item.expires_at - now), self.gruu_id)
            except (TypeError, ValueError, sip.SipError):
                continue
            if lease is not None:
                saved.setdefault(binding.capability_generation, []).append(lease)
        return saved

    async def restore_dialogs(self, rows, sender: "SipFollowUpSender") -> None:
        """Reissue full current state only after the actual UDP listener is ready."""
        # A first archive load may yield. Install all BLF and DND dialogs
        # first so an immediate button press on the old dialog can succeed.
        for binding, lease in sorted(rows, key=lambda row: row[1].package == "message-summary"):
            if self.stopping or not self.registrar.enabled:
                return
            try:
                lease.validate(binding, self.gruu_id)
                # RFC 6665 §4.2.1.4: if the BLF expired while offline, finish
                # the original usage. Do not revive it or send current calls.
                expires = max(0, int(lease.expires_at - time.time()))
                if expires > sip.DEFAULT_EVENT_SUBSCRIPTION_EXPIRES or (not expires and lease.package != "dialog"):
                    continue
                addr = (binding.source_host, binding.source_port)
                request = lease.request(expires)
                account = self.registrar.account_for_source(addr, "UDP", username=binding.username)
                if account is None or _subscription_key(request) in self.subscriptions:
                    continue
                result = await self._subscribe_event(request, addr, "UDP", account, sender, resumed=(binding, lease))
            except (TypeError, ValueError, OverflowError, sip.SipError):
                continue
            except Exception as error:
                # An unavailable mailbox must not take down the listener.
                _LOGGER.warning("Skipping SIP %s recovery (%s)", lease.package, type(error).__name__)
                continue
            if result.status == 200 and result.follow_up_scheduler is not None:
                result.follow_up_scheduler()

    def _own_mailbox_target(self, target: str, username: str) -> bool:
        identity = target.casefold()
        return (identity == username.casefold()
                or (identity not in self.registrar.accounts and self.host.own_mailbox_alias(target)))

    async def _feature_subscribe(self, request, addr, transport, account, sender, *, resumed=None):
        from .sip_feature_sync import CONTENT_TYPE, requested_dnd

        directory = self.host.endpoints
        if directory is None:
            return SipRequestResult(404, "Not Found")
        endpoint = directory.by_username(account.username)
        try:
            target = sip.parse_sip_uri(request.uri).user
            addressed = directory.resolve(target)
        except (ValueError, sip.SipError):
            return SipRequestResult(400, "Bad Request")
        if endpoint is None:
            return SipRequestResult(404, "Not Found")
        if target.casefold() != account.username.casefold() and (addressed is None or addressed.endpoint_id != endpoint.endpoint_id):
            return SipRequestResult(403, "Forbidden")
        enabled = None
        if request.body:
            if request.header("Content-Type").partition(";")[0].strip().casefold() != CONTENT_TYPE:
                return SipRequestResult(415, "Unsupported Media Type")
            try:
                if _publication_expires(request.header("Expires")) == 0:
                    raise ValueError("unsubscribe cannot set a feature")
                enabled = requested_dnd(request.body, account.username)
            except PermissionError:
                return SipRequestResult(403, "Forbidden")
            except (TypeError, ValueError):
                return SipRequestResult(400, "Bad Request")
        result = self._subscribe(request, addr, account.username, sender,
            transport=transport, feature_endpoint_id=endpoint.endpoint_id, resumed=resumed)
        if result.status != 200:
            return result
        if enabled is not None:
            subscription = self.subscriptions[_subscription_key(request)]
            await self.host.set_dnd(endpoint.endpoint_id, enabled)
            if self.stopping or self.subscriptions.get(subscription.key) is not subscription:
                return SipRequestResult(481, "Subscription Does Not Exist")
            result = self._notification_result(subscription, expires=max(0, int(subscription.expires_at - asyncio.get_running_loop().time())))
            result = replace(result, follow_up_scheduler=lambda: self._schedule_notification(subscription, result))
        if self.feature_unsubscribe is None and any(item.event == "as-feature-event" for item in self.subscriptions.values()):
            self.feature_unsubscribe = directory.subscribe(self._feature_changed)
        return result

    def _feature_changed(self, event):
        if event.previous is not None and event.previous.dnd == event.endpoint.dnd:
            return
        self._notify_subscribers(event.endpoint.endpoint_id, event="as-feature-event")

    def _owned_unsubscribe(self, request, addr, transport, sender):
        """Contact removal does not revoke an established event dialog's cleanup."""
        if request.method != "SUBSCRIBE":
            return None
        try:
            if _publication_expires(request.header("Expires")) != 0:
                return None
            sequence = sip.parse_cseq(request.header("CSeq"))
        except (TypeError, ValueError, sip.SipError):
            return None
        current = self.subscriptions.get(_subscription_key(request))
        if (current is None or current.refer_notifier is not None
                or sip.extract_tag(request.header("To")) != current.to_tag
                or sequence.method != "SUBSCRIBE" or sequence.number <= current.dialog.remote_cseq
                or addr != current.addr or transport.upper() != current.transport
                or sender != current.sender or current.authentication_generation is None
                or self.registrar.authentication_generation(current.subscriber) != current.authentication_generation):
            return None
        return current

    def _accounts_changed(self, usernames):
        """Revoke event owners on credential changes, independently of Contacts."""
        for username in usernames:
            self.subscription_rejections.pop(username.casefold(), None)
        owned = {id(item): item for item in self.subscriptions.values()}
        owned.update(self.notifiers)
        for subscription in owned.values():
            if subscription.refer_notifier is not None:
                continue
            if subscription.subscriber.casefold() not in usernames:
                if subscription.event == "presence" and self._presence_publisher(subscription).casefold() in usernames:
                    target = self.registrar.accounts.get(self._presence_publisher(subscription).casefold())
                    if target is None or not target.enabled:
                        self._end_subscription(subscription, reason="noresource")
                continue
            self._end_subscription(subscription, notify=False)
            subscription.pending_notification = None
            subscription.notify_terminated = True
            if subscription.notify_task is not None:
                subscription.notify_task.cancel()

    def _refer(self, request, addr, transport, account, sender, flow_trunk_id, *, request_flow=None):
        """Authorize Target-Dialog against the existing leg's stable principal."""

        try:
            target_dialog = sip_transfer.request_target_dialog(request)
            target = sip_transfer.request_refer_to(request)
            sequence = sip.parse_cseq(request.header("CSeq"))
            if target_dialog is None or sender is None or sip.extract_tag(request.header("To")):
                return SipRequestResult(403, "Forbidden")
            calls = self.host.calls
            if calls is None:
                return SipRequestResult(481, "Call/Transaction Does Not Exist")
            session = calls.get_session(calls.resolve_session_id(target_dialog.call_id))
            if session is None or not session.live:
                return SipRequestResult(481, "Call/Transaction Does Not Exist")
            server = None
            client = sip_calls.sip_client_for(calls, target_dialog.call_id)
            if client is not None:
                ids = client.dialog_ids
                matches = (client.dialog is not None and ids.local_tag == target_dialog.local_tag
                           and ids.remote_tag == target_dialog.remote_tag)
                leg = sip_calls.client_leg_for(calls, client, call_id=session.call_id)
                endpoint_id = (leg.endpoint_id if leg is not None else "") or session.participants.dest_endpoint_id
                trunk_id = (leg.trunk_id if leg is not None else "") or session.policy.outbound_trunk_id
            else:
                server = self.host.inbound_server(target_dialog.call_id)
                key = server.dialog_key(target_dialog.call_id) if server is not None else None
                matches = key is not None and key.local_tag == target_dialog.local_tag and key.remote_tag == target_dialog.remote_tag
                endpoint_id = session.participants.source_endpoint_id
                trunk_id = session.routing_origin.inbound_trunk_id
            if not matches:
                return SipRequestResult(481, "Call/Transaction Does Not Exist")
            if account is None and transport == "TCP" and server is not None and request_flow is not None:
                username = server.authenticated_refer_principal(target_dialog.call_id, request_flow)
                current = self.registrar.accounts.get(username.casefold())
                if current is not None and current.enabled:
                    account = current
            directory = self.host.endpoints
            principal = directory.by_username(account.username) if account is not None and directory is not None else None
            try:
                trusted_trunk = identify_inbound_trunk(self.host.trunks, addr[0], addr[1], transport,
                                                      flow_trunk_id=flow_trunk_id) if trunk_id else ""
            except ValueError:
                return SipRequestResult(403, "Forbidden")
            if not ((principal is not None and principal.endpoint_id == endpoint_id)
                    or (trunk_id and trusted_trunk == trunk_id)):
                return SipRequestResult(403, "Forbidden")
            if ((client is not None and client.incoming_refer_dialog is not None)
                    or (server is not None and server.refer_operation_for(target_dialog.call_id) is not None)):
                return SipRequestResult(491, "Request Pending")
            subscriber = account.username if account is not None else f"trunk:{trusted_trunk}"
            owned = {id(item): item for item in self.subscriptions.values()}
            owned.update(self.notifiers)
            if (len(owned) >= MAX_EVENT_USAGES
                    or sum(item.subscriber == subscriber for item in owned.values()) >= MAX_EVENT_USAGES_PER_SUBSCRIBER):
                return self._subscription_capacity_rejection(subscriber)
            tag = secrets.token_hex(8)
            state = SubscriptionDialog.from_request(request, tag)
            key = f"{state.key.call_id}:{state.key.remote_tag}:refer:{sequence.number}"
            if key in self.subscriptions:
                return SipRequestResult(491, "Request Pending")
            subscription = SipEventSubscription(key=key, dialog=state, event="refer", target=target.uri,
                subscriber=subscriber, to_tag=tag, request=request, addr=addr, _expires_at=None,
                sender=sender, notify_lock=asyncio.Lock())
        except (ValueError, sip.SipError):
            return SipRequestResult(400, "Bad Request")
        self.subscriptions[key] = subscription
        self.subscription_rejections.pop(subscriber.casefold(), None)

        async def action():
            return await calls.refer_call(target_dialog.call_id, target, source_client=client)

        async def send(headers, body):
            result = SipRequestResult(to_tag=tag, follow_up_dialog=state,
                follow_up_credentials=self._subscriber_credentials(subscriber),
                follow_up=SipFollowUpRequest(method="NOTIFY", cseq=state.next_cseq(),
                    headers=headers, body=body, content_type="message/sipfrag"))
            return await sender(request, addr, result)

        def observation_ended():
            if self.subscriptions.get(key) is subscription:
                self.subscriptions.pop(key, None)
        notifier = sip_transfer.ReferNotifier(state, sequence.number, send,
                                            on_end=observation_ended)
        subscription.refer_notifier = notifier

        async def run():
            await sip_transfer.run_refer_action(action, notifier)

        def start():
            if self.stopping or self.subscriptions.get(key) is not subscription:
                return
            subscription.notify_task = self._track(run(), f"voip-refer-operation-{state.key.call_id}")
            if client is not None:
                client.observe_refer_operation(subscription.notify_task)
            elif server is not None:
                server.observe_refer_operation(target_dialog.call_id, subscription.notify_task)

        return SipRequestResult(to_tag=tag, follow_up_scheduler=start)

    def _message(self, request: sip.SipMessage, sender: str) -> SipRequestResult:
        """Publish one authenticated text message to Home Assistant."""

        content_type = request.header("Content-Type").split(";", 1)[0].lower()
        if content_type != "text/plain":
            return SipRequestResult(415, "Unsupported Media Type")
        try:
            message = request.body.decode("utf-8")
            recipient = sip.parse_sip_uri(request.uri).user
        except (UnicodeDecodeError, ValueError, sip.SipError):
            return SipRequestResult(400, "Bad Request")
        self.host.message_received(sender, recipient, content_type, message)
        return SipRequestResult()

    def _publish(self, request: sip.SipMessage, sender: str) -> SipRequestResult:
        """Apply one RFC 3903 presence publication atomically."""

        if request.header("Event").strip().lower() != "presence":
            return SipRequestResult(489, "Bad Event")
        try:
            target = sip.parse_sip_uri(request.uri).user
            expires = _publication_expires(request.header("Expires"))
        except (TypeError, ValueError, sip.SipError):
            return SipRequestResult(400, "Bad Request")
        if target.lower() != sender.lower():
            return SipRequestResult(403, "Forbidden")

        publications = self.publications
        assert publications is not None
        match = request.header("SIP-If-Match").strip()
        current = publications.get(match) if match else None
        if current is not None and current.expires_at <= time.time():
            publications.pop(match, None)
            self._cancel_timer(self.publication_timers, match)
            current = None
        if match and (current is None or current.target.casefold() != target.casefold()):
            return SipRequestResult(412, "Conditional Request Failed")
        if not match and (len(publications) >= 256 or
                          sum(item.target.casefold() == target.casefold() for item in publications.values()) >= 64):
            return SipRequestResult(503, "Service Unavailable", headers=(("Retry-After", "1"),))

        body = request.body
        if body:
            if request.header("Content-Type").split(";", 1)[0].lower() != "application/pidf+xml":
                return SipRequestResult(415, "Unsupported Media Type")
            if not valid_pidf(body, target):
                return SipRequestResult(400, "Bad Request")
        elif not match:
            return SipRequestResult(400, "Bad Request")

        entity_tag = secrets.token_hex(16)
        if current is not None:
            publications.pop(match, None)
            self._cancel_timer(self.publication_timers, match)
        if expires:
            publications[entity_tag] = SipPresencePublication(
                entity_tag=entity_tag,
                body=body or current.body,
                expires_at=time.time() + expires,
                target=target,
                publication_id=current.publication_id if current else secrets.token_hex(8),
            )
            self.publication_timers[entity_tag] = asyncio.get_running_loop().call_later(
                expires, self._expire_publication, target, entity_tag,
            )
        self.host.presence_published(sender, expires)
        self._notify_subscribers(target)
        return SipRequestResult(
            headers=(("SIP-ETag", entity_tag), ("Expires", str(expires)))
        )

    def _subscribe(
        self,
        request: sip.SipMessage,
        addr: tuple[str, int],
        subscriber: str,
        follow_up_sender: "SipFollowUpSender | None",
        *, mailbox_id: str = "", dialog_endpoint_id: str = "", transport: str = "", feature_endpoint_id: str = "",
        resumed: tuple[SipRegistration, DialogLease] | None = None,
    ) -> SipRequestResult:
        """Create, refresh or terminate one RFC 6665 presence subscription."""

        event = request.header("Event").partition(";")[0].strip().lower()
        if event not in {"presence", "message-summary", "dialog", "as-feature-event"}:
            return SipRequestResult(489, "Bad Event")
        content_type = {"presence": "application/pidf+xml", "message-summary": "application/simple-message-summary",
                        "dialog": "application/dialog-info+xml", "as-feature-event": "application/x-as-feature-event+xml"}[event]
        accepted = request.header("Accept")
        if accepted and not any(item.split(";", 1)[0].strip().lower() in {content_type, "application/*", "*/*"}
                                for item in accepted.split(",")):
            return SipRequestResult(406, "Not Acceptable", headers=(("Accept", content_type),))
        if follow_up_sender is None or not request.header("Contact"):
            return SipRequestResult(400, "Bad Request")
        try:
            target = sip.parse_sip_uri(request.uri).user
            from_user = sip.parse_sip_uri(
                _uri_from_header(request.header("From"))
            ).user
            expires = _publication_expires(request.header("Expires"))
            if event == "dialog":
                expires = min(expires, self.host.max_dialog_expiry)
            dialog_filter = subscription_filter(request.header("Event")) if event == "dialog" else ("", "", "")
        except (TypeError, ValueError, sip.SipError):
            return SipRequestResult(400, "Bad Request")
        if from_user.lower() != subscriber.lower():
            return SipRequestResult(403, "Forbidden")
        try:
            presence_endpoint = self._presence_endpoint(target=target) if event == "presence" else None
        except ValueError:
            return SipRequestResult(404, "Not Found")
        publisher = presence_endpoint.username if presence_endpoint is not None and presence_endpoint.username else target
        if event == "message-summary":
            # Keep the original request target for refresh and unsubscribe checks.
            publisher = subscriber
        target_account = self.registrar.accounts.get(publisher.casefold())
        if event not in {"dialog", "as-feature-event"} and ((target_account is None and presence_endpoint is None)
                                  or (target_account is not None and not target_account.enabled)):
            return SipRequestResult(404, "Not Found")

        key = _subscription_key(request)
        subscriptions = self.subscriptions
        assert subscriptions is not None
        current = subscriptions.get(key)
        if current is not None and current.expires_at <= asyncio.get_running_loop().time():
            self._end_subscription(current)
            current = None
        if (current is not None and current.presence_endpoint_id
                and (presence_endpoint is None or presence_endpoint.endpoint_id != current.presence_endpoint_id)):
            return SipRequestResult(481, "Subscription Does Not Exist")
        request_to_tag = sip.extract_tag(request.header("To"))
        if (current is not None and request_to_tag != current.to_tag) or (current is None and request_to_tag):
            return SipRequestResult(481, "Call/Transaction Does Not Exist")
        if current is None:
            # Refresh/unsubscribe cannot allocate another usage. Avoid walking
            # the whole installation for every existing phone's renewal.
            owned = {id(item): item for item in subscriptions.values()}
            owned.update(self.notifiers)
            if (len(owned) >= MAX_EVENT_USAGES or
                    sum(item.subscriber == subscriber for item in owned.values()) >= MAX_EVENT_USAGES_PER_SUBSCRIBER):
                return self._subscription_capacity_rejection(subscriber)
        try:
            flow, generation = self._subscription_flow(request, subscriber, addr, transport)
            version = current.dialog_version if current is not None else 0
            if resumed is not None:
                binding, lease = resumed
                # A mailbox read can outlive a binding, lease or target.
                expires = max(0, min(expires, int(lease.expires_at - time.time())))
                if (current is not None or (not expires and event != "dialog") or generation != binding.capability_generation
                        or lease.resource != (dialog_endpoint_id or feature_endpoint_id or mailbox_id)):
                    return SipRequestResult(481, "Subscription Does Not Exist")
                to_tag, version = lease.local_tag, lease.next_version
            else:
                to_tag = current.to_tag if current is not None else secrets.token_hex(8)
            if current is not None:
                # The same address may acquire a new registration after a
                # logout. It cannot inherit a personal watch or write DND.
                # An exact unsubscribe still has its ordinary cleanup rights.
                if (expires and event in _PERSONAL_EVENTS
                        and current.registration_generation and generation != current.registration_generation):
                    return SipRequestResult(481, "Subscription Does Not Exist")
                if current.target != target or current.subscriber != subscriber or current.mailbox_id != mailbox_id:
                    return SipRequestResult(403, "Forbidden")
                if expires and current.feature_endpoint_id != feature_endpoint_id:
                    return SipRequestResult(481, "Subscription Does Not Exist")
                current.dialog.refresh(request)
                dialog_state = current.dialog
            else:
                dialog_state = SubscriptionDialog.from_request(request, to_tag)
                if resumed is not None:
                    dialog_state.local_cseq = resumed[1].next_cseq
                elif event == "dialog":
                    # RFC 3261 12.2.1.1 permits a time-based initial CSeq. Some
                    # line keys retain the previous number across a new Call-ID.
                    dialog_state.local_cseq = max(self._next_blf_cseq, int(time.time()) >> 1)
        except sip.SipError:
            return SipRequestResult(400, "Bad Request")
        except ValueError:
            return SipRequestResult(500, "Server Internal Error", headers=(("Retry-After", "1"),))
        subscription = SipEventSubscription(
            key=key,
            dialog=dialog_state,
            event=event,
            mailbox_id=mailbox_id,
            dialog_endpoint_id=dialog_endpoint_id,
            presence_endpoint_id=presence_endpoint.endpoint_id if presence_endpoint is not None else "",
            feature_endpoint_id=feature_endpoint_id,
            dialog_filter=dialog_filter,
            dialog_version=version,
            target=target,
            subscriber=subscriber,
            to_tag=to_tag,
            request=request,
            addr=addr,
            _expires_at=asyncio.get_running_loop().time() + expires,
            sender=follow_up_sender,
            transport=transport.upper(),
            authentication_generation=self.registrar.authentication_generation(subscriber),
            outbound_flow=flow,
            registration_generation=generation,
            notify_lock=current.notify_lock if current is not None else asyncio.Lock(),
        )
        if current is not None:
            current.request = request
            current.addr = addr
            current.expires_at = subscription.expires_at
            current.sender = follow_up_sender
            current.transport = transport.upper()
            current.outbound_flow = subscription.outbound_flow
            subscription = current
        if expires:
            subscriptions[key] = subscription
            if current is None:
                self.subscription_rejections.pop(subscriber.casefold(), None)
            self._cancel_timer(self.subscription_timers, key)
            self.subscription_timers[key] = asyncio.get_running_loop().call_at(
                subscription.expires_at, self._expire_subscription, key, to_tag, subscription.expires_at)
        else:
            subscriptions.pop(key, None)
            self._cancel_timer(self.subscription_timers, key)
            self._release_dialog_observers_if_unused()
        result = self._notification_result(subscription, expires=expires, terminated=not expires,
            dialog_states=() if resumed is not None and not expires else None)
        return replace(result, follow_up_scheduler=lambda: self._schedule_notification(subscription, result))

    def _subscription_capacity_rejection(self, subscriber: str) -> SipRequestResult:
        """Back off one authenticated principal without allocating timers/tasks."""
        self.rejected_subscriptions += 1
        identity = subscriber.casefold()
        now = asyncio.get_running_loop().time()
        previous = self.subscription_rejections.pop(identity, None)
        # An idle refusal history expires lazily. Keep the same bounded owner
        # even when many authenticated principals encounter a full system.
        delay = min(60, previous[1] * 2) if previous and now - previous[0] < 300 else 5
        if len(self.subscription_rejections) >= MAX_EVENT_USAGES:
            self.subscription_rejections.pop(next(iter(self.subscription_rejections)))
        self.subscription_rejections[identity] = (now, delay)
        return SipRequestResult(503, "Service Unavailable", headers=(("Retry-After", str(delay)),))

    def _notification_result(
        self,
        subscription: "SipEventSubscription",
        *,
        expires: int,
        terminated: bool = False,
        termination_reason: str = "timeout",
        dialog_states: tuple | None = None,
    ) -> SipRequestResult:
        if subscription.event == "dialog":
            states = (filter_dialogs(self.host.dialog_states(subscription.dialog_endpoint_id,
                      recipient=subscription.dialog_recipient()) or (), subscription.dialog_filter)
                      if dialog_states is None else dialog_states)
            body = document(subscription.request.uri, subscription.dialog_version, states)
            subscription.dialog_snapshot = states
            content_type = "application/dialog-info+xml"
        elif subscription.event == "as-feature-event":
            from .sip_feature_sync import CONTENT_TYPE, dnd_document
            directory = self.host.endpoints
            endpoint = directory.get(subscription.feature_endpoint_id) if directory is not None else None
            body = dnd_document(subscription.request.uri, bool(endpoint and endpoint.dnd))
            content_type = CONTENT_TYPE
        elif subscription.event == "message-summary":
            from dataclasses import replace

            new, old = self.mailbox_archive.counts(subscription.mailbox_id)
            account_uri = replace(sip.parse_sip_uri(subscription.request.uri), user=f"mailbox.{subscription.subscriber}")
            body = (f"Messages-Waiting: {'yes' if new else 'no'}\r\n"
                    f"Message-Account: {account_uri}\r\n"
                    f"Voice-Message: {min(new, 4294967295)}/{min(old, 4294967295)} (0/0)\r\n").encode()
            content_type = "application/simple-message-summary"
        else:
            body = (endpoint_pidf(_uri_from_header(subscription.request.header("To")), False)
                    if terminated and termination_reason == "noresource"
                    else self._presence_body(subscription))
            content_type = "application/pidf+xml"
        state = f"terminated;reason={termination_reason}" if terminated else f"active;expires={expires}"
        cseq = subscription.dialog.local_cseq
        return SipRequestResult(
            headers=(("Expires", str(expires)),),
            to_tag=subscription.to_tag,
            follow_up=SipFollowUpRequest(
                method="NOTIFY",
                headers=(("Event", subscription.request.header("Event")), ("Subscription-State", state)),
                body=body,
                content_type=content_type,
                cseq=cseq,
            ),
            follow_up_lock=subscription.notify_lock,
            follow_up_dialog=subscription.dialog,
            follow_up_credentials=self._subscriber_credentials(subscription.subscriber),
        )

    def dialog_credentials(self, call_id, address, transport):
        return self.bind_dialog_credentials(call_id, address, transport)()

    def last_peer_media(self, call_id: str) -> float:
        """Only admitted traffic on this incoming dialog can postpone its probe."""
        calls = self.host.calls
        media = calls.get_leg_media(call_id, call_id) if calls is not None else None
        return getattr(media.audio, "last_peer_media", 0.0) if media is not None else 0.0

    def registration_changed(self, username: str) -> None:
        """A new Contact can prompt a probe only on the current SIP participation."""
        directory, calls = self.host.endpoints, self.host.calls
        endpoint = directory.by_username(username) if directory is not None else None
        if endpoint is None or not endpoint.active_call_id or calls is None:
            return
        session = calls.get_session(endpoint.active_call_id)
        if session is None or not session.live:
            return
        for leg in session.legs.values():
            if leg.endpoint_id != endpoint.endpoint_id or not leg.sip_call_id or leg.closed or leg.trunk_id:
                continue
            owner = leg.dialog or self.host.inbound_server(leg.sip_call_id)
            if owner is not None:
                owner.recheck_contact(leg.sip_call_id)

    def bind_dialog_credentials(self, call_id, address, transport):
        """Retain the verified principal for an event usage, rechecking revocation."""

        def denied():
            return None
        calls = self.host.calls
        session = calls.get_session(calls.resolve_session_id(call_id)) if calls is not None else None
        if session is None or not session.live:
            return denied
        legs = [leg for leg in session.legs.values()
                if (leg.sip_call_id or leg.leg_id) == call_id]
        if len(legs) != 1 or legs[0].closed:
            return denied
        leg = legs[0]
        # ingress is set by the routing owner after identifying the trunk.
        # endpoint_id may instead be a caller-name directory match.
        incoming_trunk = (session.routing_origin.inbound_trunk_id
                          if leg.role in {"caller", "trunk"} else "")
        identity = leg.trunk_id or (incoming_trunk if session.routing_origin.ingress == "trunk" else "")
        if not identity and leg.endpoint_id:
            endpoint_id = leg.endpoint_id
            directory = self.host.endpoints
            endpoint = directory.get(endpoint_id) if directory is not None else None
            if endpoint is None or not endpoint.username:
                return denied
            username = endpoint.username
            account = self.registrar.account_for_source(address, transport, username=username)
            if account is None:
                return denied
            generation = self.registrar.authentication_generation(username)
            bindings = frozenset((item.flow_key, item.capability_generation)
                for item in self.registrar.registered_contacts(username)
                if (item.source_host, item.source_port, item.transport.upper()) ==
                   (*address, transport.upper()))

            def account_credentials():
                directory = self.host.endpoints
                endpoint = directory.get(endpoint_id) if directory is not None else None
                if (self.stopping or endpoint is None
                        or endpoint.username.casefold() != username.casefold()
                        or self.registrar.authentication_generation(username) != generation):
                    return None
                account = self.registrar.account_for_source(address, transport, username=username)
                current = {(item.flow_key, item.capability_generation)
                    for item in self.registrar.registered_contacts(username)
                    if (item.source_host, item.source_port, item.transport.upper()) ==
                       (*address, transport.upper())}
                return (SipDigestCredentials(account.username, account.password)
                        if account is not None and bindings.intersection(current) else None)

            return account_credentials

        identity = identity or incoming_trunk
        if not identity:
            return denied
        owned_trunk = self.host.trunks.get(identity)
        if owned_trunk is None:
            return denied

        def trunk_credentials():
            if self.stopping or self.host.trunks.get(identity) is not owned_trunk:
                return None
            try:
                trusted = identify_inbound_trunk(self.host.trunks, *address, transport,
                                                 flow_trunk_id=identity)
            except ValueError:
                return None
            return self._subscriber_credentials("trunk:" + identity) if trusted == identity else None

        return trunk_credentials

    def _subscriber_credentials(self, subscriber):
        if subscriber.startswith("trunk:"):
            trunk = self.host.trunks.get(subscriber.removeprefix("trunk:"))
            config = trunk.config if trunk is not None else None
            return (SipDigestCredentials(config.username, config.password, config.auth_username)
                    if config is not None and config.username else None)
        account = self.registrar.accounts.get(subscriber.casefold())
        return SipDigestCredentials(account.username, account.password) if account is not None and account.enabled else None

    def _end_subscription(self, subscription, *, reason="timeout", notify=True):
        """Remove an event usage once, retaining its terminal sender until done."""
        if self.subscriptions.get(subscription.key) is not subscription:
            return
        self.subscriptions.pop(subscription.key)
        self._cancel_timer(self.subscription_timers, subscription.key)
        if subscription.refer_notifier is not None:
            if notify:
                subscription.refer_notifier.terminate(reason)
            else:
                subscription.refer_notifier.cancel()
            self._release_dialog_observers_if_unused()
            return
        if notify:
            self._schedule_notification(subscription, self._notification_result(
                subscription, expires=0, terminated=True, termination_reason=reason))
        self._release_dialog_observers_if_unused()

    def _publication(self, target: str) -> "SipPresencePublication | None":
        publications = self.publications
        assert publications is not None
        active = []
        for tag, publication in tuple(publications.items()):
            if publication.expires_at <= time.time():
                publications.pop(tag, None)
                self._cancel_timer(self.publication_timers, tag)
            elif publication.target.casefold() == target.casefold():
                active.append(publication)
        if not active:
            return None
        body = merged_pidf([(item.publication_id, item.body) for item in active])
        return SipPresencePublication("", body, min(item.expires_at for item in active), target)

    def refresh_handset_dialogs(self, contact: SipRegistration) -> None:
        """Re-evaluate early BLF subscriptions when the desk's profile becomes known."""
        self._notify_dialog_changes(handset=contact)

    def _notify_dialog_changes(self, endpoint_id="", *, dialogs=None, handset=None):
        if self.dialog_unsubscribe is None or not self.subscriptions:
            return
        presentations = DialogPresentations()
        for subscription in tuple((self.subscriptions or {}).values()):
            if subscription.event != "dialog" or (endpoint_id and endpoint_id != subscription.dialog_endpoint_id):
                continue
            if handset is not None and (subscription.subscriber != handset.username
                    or not handset.matches_source(*subscription.addr, subscription.transport)):
                continue
            if dialogs is None:
                dialogs = self.host.all_dialogs()
            current = self.host.dialog_states(subscription.dialog_endpoint_id, dialogs=dialogs,
                                              recipient=subscription.dialog_recipient(), presentations=presentations)
            removed = current is None
            states = filter_dialogs(current or (), subscription.dialog_filter)
            if not removed and states == subscription.dialog_snapshot:
                continue
            if removed:
                self.subscriptions.pop(subscription.key, None)
                self._cancel_timer(self.subscription_timers, subscription.key)
            result = self._notification_result(
                subscription, expires=0 if removed else max(0, int(subscription.expires_at - asyncio.get_running_loop().time())),
                terminated=removed, termination_reason="noresource", dialog_states=states,
            )
            self._schedule_notification(subscription, result)
        self._release_dialog_observers_if_unused()

    def _release_dialog_observers_if_unused(self):
        if self.mailbox_unsubscribe is not None and not any(item.mailbox_id for item in self.subscriptions.values()):
            self.mailbox_unsubscribe()
            self.mailbox_unsubscribe = None
        if self.feature_unsubscribe is not None and not any(item.event == "as-feature-event" for item in self.subscriptions.values()):
            self.feature_unsubscribe()
            self.feature_unsubscribe = None
        if (self.presence_unsubscribe is not None
                and not any(item.presence_endpoint_id for item in (self.subscriptions or {}).values())):
            self.presence_unsubscribe()
            self.presence_unsubscribe = None
        if any(item.event == "dialog" for item in (self.subscriptions or {}).values()):
            return
        for name in ("dialog_unsubscribe", "queue_unsubscribe"):
            if (unsubscribe := getattr(self, name)) is not None:
                unsubscribe()
                setattr(self, name, None)

    def _presence_endpoint(self, *, target="", endpoint_id=""):
        directory = self.host.endpoints
        if directory is None:
            return None
        return directory.get(endpoint_id) if endpoint_id else directory.resolve(target)

    def _presence_body(self, subscription):
        endpoint = self._presence_endpoint(endpoint_id=subscription.presence_endpoint_id) if subscription.presence_endpoint_id else None
        resource_uri = _uri_from_header(subscription.request.header("To"))
        if subscription.presence_endpoint_id and endpoint is None:
            return endpoint_pidf(resource_uri, False)
        publisher = endpoint.username if endpoint is not None and endpoint.username else subscription.target
        account = self.registrar.accounts.get(publisher.casefold())
        if account is not None and not account.enabled:
            return endpoint_pidf(resource_uri, False)
        publication = self._publication(publisher)
        if endpoint is not None:
            return endpoint_pidf(resource_uri, endpoint.availability.value == "available",
                                  publication.body if publication is not None else None)
        if publication is not None:
            return publication.body
        return endpoint_pidf(resource_uri, False)

    def _presence_publisher(self, subscription):
        endpoint = self._presence_endpoint(endpoint_id=subscription.presence_endpoint_id) if subscription.presence_endpoint_id else None
        return endpoint.username if endpoint is not None and endpoint.username else subscription.target

    def _presence_changed(self, endpoint_id: str, removed: bool):
        for subscription in tuple((self.subscriptions or {}).values()):
            if subscription.event != "presence" or subscription.presence_endpoint_id != endpoint_id:
                continue
            if removed:
                self._end_subscription(subscription, reason="noresource")
            else:
                self._schedule_notification(subscription, self._notification_result(
                    subscription, expires=max(0, int(subscription.expires_at - asyncio.get_running_loop().time()))))

    def _mailbox_changed(self, endpoint_id: str, removed: bool) -> None:
        if self.mailbox_archive is None:
            return
        if not removed:
            self._notify_subscribers(endpoint_id, event="message-summary")
            return
        for subscription in tuple((self.subscriptions or {}).values()):
            if subscription.event == "message-summary" and subscription.mailbox_id == endpoint_id:
                self._end_subscription(subscription, reason="noresource")

    def _notify_subscribers(self, target: str, *, event="presence") -> None:
        subscriptions = self.subscriptions
        assert subscriptions is not None
        now = asyncio.get_running_loop().time()
        for key, subscription in tuple(subscriptions.items()):
            # REFER has its own notifier/lease and never enters generic
            # presence/dialog expiry or notification generation.
            if subscription.event != event or subscription.refer_notifier is not None:
                continue
            if subscription.expires_at <= now:
                self._end_subscription(subscription)
                continue
            # The accepted feature dialog owns an account, independently of
            # which of its public SIP aliases addressed the subscription.
            if event == "as-feature-event":
                matches = subscription.feature_endpoint_id == target
            elif event == "message-summary":
                matches = subscription.mailbox_id == target
            else:
                watched = self._presence_publisher(subscription) if event == "presence" else subscription.target
                matches = watched.casefold() == target.casefold()
            if not matches:
                continue
            result = self._notification_result(
                subscription,
                expires=max(0, int(subscription.expires_at - now)),
            )
            self._schedule_notification(subscription, result)

    def _expire_publication(self, target: str, entity_tag: str) -> None:
        self.publication_timers.pop(entity_tag, None)
        current = self.publications.get(entity_tag)
        if self.stopping or current is None or current.entity_tag != entity_tag:
            return
        remaining = current.expires_at - time.time()
        if remaining > 0:
            self.publication_timers[entity_tag] = asyncio.get_running_loop().call_later(
                remaining, self._expire_publication, target, entity_tag,
            )
            return
        self.publications.pop(entity_tag)
        self._notify_subscribers(target)

    def _expire_subscription(self, key: str, to_tag: str, deadline: float) -> None:
        """Expire one lease with a timer handle, without one sleeping task per watch."""
        subscriptions = self.subscriptions
        if self.stopping or subscriptions is None:
            return
        current = subscriptions.get(key)
        if current is None or current.to_tag != to_tag or current.expires_at != deadline:
            return
        loop = asyncio.get_running_loop()
        if deadline > loop.time():
            # call_at may run one clock-resolution tick early. Preserve the
            # lease instead of losing its expiry callback on that boundary.
            self.subscription_timers[key] = loop.call_at(deadline, self._expire_subscription, key, to_tag, deadline)
            return
        self._end_subscription(current)
        # The existing notifier owner sends and retires the final NOTIFY.
        # Its task remains in self.tasks and is awaited/cancelled by stop().

    def _schedule_notification(self, subscription, result):
        """Keep one sender and one latest state; terminal updates cannot be lost."""
        terminal = dict(result.follow_up.headers).get("Subscription-State", "").startswith("terminated")
        if self.stopping or subscription.notify_terminated:
            return
        subscription.notify_terminated = terminal
        if subscription.pending_notification is not None:
            self.coalesced_notifications += 1
        subscription.pending_notification = result
        if subscription.notify_task is not None:
            return

        self.notifiers[id(subscription)] = subscription
        self.peak_notifiers = max(self.peak_notifiers, len(self.notifiers))

        async def send():
            try:
                while subscription.pending_notification is not None:
                    pending = subscription.pending_notification
                    subscription.pending_notification = None
                    if self._personal_address_reassigned(subscription):
                        self._end_subscription(subscription, notify=False)
                        subscription.notify_terminated = True
                        return
                    follow_up = replace(pending.follow_up, cseq=subscription.dialog.next_cseq())
                    if subscription.event == "dialog":
                        # Reopening a watch can be faster than the clock tick.
                        self._next_blf_cseq = max(self._next_blf_cseq, subscription.dialog.local_cseq)
                        body = re.sub(rb'version="[0-9]+"',
                                      f'version="{subscription.dialog_version}"'.encode(), follow_up.body, count=1)
                        subscription.dialog_version = (subscription.dialog_version + 1) & 0xFFFFFFFF
                        follow_up = replace(follow_up, body=body)
                    pending = replace(pending, follow_up=follow_up, follow_up_scheduler=None)
                    response = await subscription.sender(subscription.request, subscription.addr, pending)
                    if response is None or int(response.status_code or 0) in {401, 403, 404, 405, 407, 410, 416, 480, 481, 482, 483, 484, 485, 489, 501, 604}:
                        self._end_subscription(subscription, notify=False)
                        subscription.pending_notification = None
                        subscription.notify_terminated = True
            except (ConnectionError, OSError, TimeoutError) as error:
                self._end_subscription(subscription, notify=False)
                subscription.pending_notification = None
                subscription.notify_terminated = True
                _LOGGER.warning(
                    "SIP subscription ended after transport failure (%s): %s; "
                    "subscriber=%s subscription_call_id=%s event=%s target=%s",
                    type(error).__name__, error, subscription.subscriber, subscription.dialog.key.call_id,
                    subscription.event, subscription.target,
                )
            except Exception:
                self._end_subscription(subscription, notify=False)
                subscription.pending_notification = None
                subscription.notify_terminated = True
                raise
            finally:
                subscription.notify_task = None
                self.notifiers.pop(id(subscription), None)
                self._release_dialog_observers_if_unused()

        subscription.notify_task = self._track(send(), f"voip-sip-notify-{subscription.key}")

    def _personal_address_reassigned(self, subscription):
        """REGISTER zero leaves the dialog alive until another binding takes the UDP address."""
        if subscription.event not in _PERSONAL_EVENTS or not subscription.registration_generation:
            return False
        occupied = False
        now = time.time()
        for binding in self.registrar.registrations.values():
            if binding.expires_at > now and binding.matches_source(*subscription.addr, "UDP"):
                if binding.capability_generation == subscription.registration_generation:
                    return False
                occupied = True
        return occupied

    def _subscription_flow(self, request, subscriber, addr, transport):
        """Bind outbound routing or a unique ordinary UDP registration lifetime."""
        if request.header_values("Record-Route"):
            return None, ""
        contact = sip.contact_target_uri(request)
        direct = []
        for binding in self.registrar.registered_contacts(subscriber):
            if not binding.matches_source(*addr, transport):
                continue
            if binding.outbound and contact in {binding.contact_uri, binding.advertised_contact_uri}:
                return AuthenticatedOutboundFlow(self.registrar, binding.username, binding.contact_uri,
                    binding.capability_generation, binding.flow_key), ""
            if not binding.outbound and transport.upper() == "UDP":
                direct.append(binding.capability_generation)
        return None, direct[0] if len(direct) == 1 else ""

    def application_follow_up_flow(self, request, dialog):
        """Resolve a retained binding through the registrar without an IP heuristic."""
        owned = next((item for item in (*self.subscriptions.values(), *self.notifiers.values())
                      if item.dialog is dialog and item.request is request), None)
        if owned is None or owned.outbound_flow is None or dialog.route_set:
            return None
        selected = owned.outbound_flow
        account = self.registrar.accounts.get(selected.username.casefold())
        if (account is None or not account.enabled or
                self.registrar.authentication_generation(selected.username) != owned.authentication_generation):
            raise ConnectionError("SIP subscription outbound credentials are unavailable")
        binding = next((item for item in self.registrar.registered_contacts(selected.username)
                        if item.outbound and item.capability_generation == selected.generation
                        and item.flow_key == selected.flow_key), None)
        if binding is None:
            raise ConnectionError("SIP subscription outbound binding is unavailable")
        return binding.transport.upper(), (binding.source_host, binding.source_port)

    def resolve_local_target(self, uri: sip.SipUri) -> sip.SipUri:
        """Use the authoritative registration binding for a locally issued GRUU."""
        return self.registrar.local_gruu_target(uri) or uri

    def local_contact_uri(self, request, host, port, transport, *, flow_trunk_id=""):
        calls = self.host.calls
        session_id = request.header("Call-ID")
        try:
            target = sip_transfer.request_target_dialog(request)
            if target is not None:
                session_id = target.call_id
        except sip.SipError:
            pass
        session = calls.get_session(calls.resolve_session_id(session_id)) if calls is not None else None
        trunk_id = flow_trunk_id or ((session.routing_origin.inbound_trunk_id or "") if session is not None else "")
        if trunk_id:
            trunk = self.host.trunks.get(trunk_id)
            # An authenticated peer may reach the main listener while its
            # crossed registration belongs to another socket. Its PRACK/ACK
            # must return to the listener that owns this dialog, not that flow.
            main_listener_peer = (not flow_trunk_id and trunk is not None
                                  and getattr(trunk.config, "inbound_account", ""))
            if trunk is not None and trunk.registered and trunk.public_gruu and not main_listener_peer:
                return trunk.public_gruu
        user = sip.parse_sip_uri(request.uri).user or "voip"
        params = (("transport", transport.lower()),)
        if self.gruu_id and not trunk_id:
            params += (("gr", self.gruu_id),)
        return str(sip.SipUri(user, host, int(port or 5060), params=params))

    def observe_event_owner(self, owner):
        self.event_clients[id(owner)] = owner

    def release_event_owner(self, owner):
        self.archive_responses(owner.completed_responses())
        self.event_clients.pop(id(owner), None)

    @staticmethod
    def _response_key(request):
        from ...core.sip_transaction import transaction_key
        return (request.header("Call-ID"), sip.extract_tag(request.header("From")),
                sip.extract_tag(request.header("To")), transaction_key(request))

    def archive_responses(self, responses):
        if self.stopping:
            return
        from ...core.sip_transaction import SIP_TIMER_F
        expiry = asyncio.get_running_loop().time() + SIP_TIMER_F
        for response in responses:
            if response.request.method not in {"REFER", "NOTIFY", "SUBSCRIBE", "BYE"}:
                continue
            key = self._response_key(response.request)
            self.response_cache.pop(key, None)
            self.response_cache[key] = expiry, response
            while len(self.response_cache) > 512:
                self.response_cache.pop(next(iter(self.response_cache)))
        self._expire_responses()

    def _expire_responses(self):
        if self.response_cache_timer is not None:
            self.response_cache_timer.cancel()
            self.response_cache_timer = None
        loop = asyncio.get_running_loop()
        for key, (expiry, _response) in tuple(self.response_cache.items()):
            if expiry <= loop.time():
                self.response_cache.pop(key, None)
        if self.response_cache:
            self.response_cache_timer = loop.call_at(min(item[0] for item in self.response_cache.values()), self._expire_responses)

    def known_control(self, request, addr, transport):
        if request.method not in {"ACK", "BYE", "CANCEL", "UPDATE", "NOTIFY", "PRACK", "SUBSCRIBE"}:
            return False
        calls = self.host.calls
        call_id = request.header("Call-ID")
        # A retired PBX participant still owns its protocol drain. The exact
        # client validates the dialog; its presence grants no new call control.
        if calls is not None and any(identity == call_id
                and client.knows_control_request(request, addr)
                for identity, client in sip_calls.sip_client_items(calls)):
            return True
        if any(client.knows_control_request(request, addr) for client in self.event_clients.values()):
            return True
        if request.method == "SUBSCRIBE":
            return any(item.dialog.key.call_id == request.header("Call-ID")
                       and item.dialog.key.local_tag == sip.extract_tag(request.header("To"))
                       and item.dialog.key.remote_tag == sip.extract_tag(request.header("From"))
                       for item in self.subscriptions.values())
        return False

    async def route_owned_request(self, request, addr, transport, reply):
        """Select the canonical client even when a new flow receives its request."""
        cached = self.response_cache.get(self._response_key(request))
        if cached is not None and cached[0] > asyncio.get_running_loop().time():
            result = cached[1]
            reply(sip.build_uas_response(request, result.status, result.reason, to_tag=result.to_tag,
                contact_uri=result.contact_uri, extra_headers=result.extra_headers, body=result.body))
            return True
        calls = self.host.calls
        call_id = request.header("Call-ID")
        owners = tuple(client for identity, client in sip_calls.sip_client_items(calls)
            if identity == call_id) if calls is not None else ()
        for owner in owners:
            if await owner.accept_owned_request(request, addr, reply):
                return True
        for client in tuple(self.event_clients.values()):
            if all(client is not owner for owner in owners) and await client.accept_owned_request(request, addr, reply):
                return True
        return False

    def retain_signaling(self, owner, awaitable):
        if self.stopping:
            awaitable.close()
            return None
        key = id(owner)
        if key in self.signaling_leases:
            awaitable.close()
            raise RuntimeError("signaling flow already has an event owner")
        started = False
        async def drain():
            nonlocal started
            started = True
            try:
                return await awaitable
            finally:
                self.signaling_leases.pop(key, None)
        def finished(task):
            if not started:
                awaitable.close()
                self.signaling_leases.pop(key, None)
        task = self._track(drain(), "voip-event-signaling-lease")
        task.add_done_callback(finished)
        self.signaling_leases[key] = task
        return task

    def snapshot(self):
        """Expose bounded ownership counts without subscriber identities."""
        return {
            "subscriptions": len(self.subscriptions or {}),
            "signaling_leases": len(self.signaling_leases),
            "routed_clients": len(self.event_clients),
            "cached_responses": len(self.response_cache),
            "publications": len(self.publications or {}),
            "notifiers": len(self.notifiers),
            "pending_notifications": sum(item.pending_notification is not None for item in self.notifiers.values()),
            "peak_notifiers": self.peak_notifiers,
            "coalesced_notifications": self.coalesced_notifications,
            "rejected_subscriptions": self.rejected_subscriptions,
            "task_failures": self.task_failures,
        }

    def _task_done(self, task):
        self.tasks.discard(task)
        if not task.cancelled() and (error := task.exception()) is not None:
            self.task_failures += 1
            _LOGGER.error("SIP application task failed task=%s", task.get_name(), exc_info=(type(error), error, error.__traceback__))

    def _track(self, awaitable: Coroutine[object, object, object], name: str):
        if self.stopping:
            awaitable.close()
            raise RuntimeError("The SIP event server has stopped")
        tasks = self.tasks
        task = create_deferred_task(awaitable, name=name)
        tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    @staticmethod
    def _cancel_timer(store: dict[str, asyncio.TimerHandle], key: str) -> None:
        handle = store.pop(key, None)
        if handle is not None:
            handle.cancel()

    async def async_revoke_account(self, username: str) -> None:
        """Retire a removed principal through the existing subscription owners."""
        tasks = []
        for subscription in tuple(self.subscriptions.values()):
            if subscription.subscriber.casefold() != username.casefold():
                continue
            self._end_subscription(subscription, notify=False)
            if subscription.notify_task is not None:
                subscription.notify_task.cancel()
                tasks.append(subscription.notify_task)
            if subscription.refer_notifier is not None:
                await subscription.refer_notifier.close()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for key, publication in tuple(self.publications.items()):
            if publication.target.casefold() == username.casefold():
                self.publications.pop(key, None)
                self._cancel_timer(self.publication_timers, key)

    async def stop(self) -> None:
        """Cancel application transactions and discard expiring state."""
        if self._stop_task is None:
            self.stopping = True
            self._stop_task = create_deferred_task(self._stop(), name="voip-sip-event-stop")
        if asyncio.current_task() not in self.tasks:
            await async_wait_for_cleanup(self._stop_task)

    async def _stop(self) -> None:
        errors: list[BaseException] = []
        for timers in (self.subscription_timers, self.publication_timers):
            for timer in timers.values():
                timer.cancel()
            timers.clear()
        if self.response_cache_timer is not None:
            self.response_cache_timer.cancel()
            self.response_cache_timer = None
        self.response_cache.clear()
        self.subscription_rejections.clear()
        for name in (
            "account_unsubscribe", "mailbox_unsubscribe", "dialog_unsubscribe",
            "presence_unsubscribe", "queue_unsubscribe", "feature_unsubscribe",
        ):
            unsubscribe = getattr(self, name)
            if unsubscribe is not None:
                setattr(self, name, None)
                try:
                    unsubscribe()
                except BaseException as error:
                    errors.append(error)
        self.mailbox_archive = None

        retained = tuple(owner for key, owner in self.event_clients.items() if key in self.signaling_leases)
        tasks = tuple(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for owner in retained:
            try:
                await owner.close_event_signaling()
            except BaseException as error:
                errors.append(error)
        self.signaling_leases.clear()
        self.event_clients.clear()
        self.notifiers.clear()
        for subscription in tuple(self.subscriptions.values()):
            if subscription.refer_notifier is not None:
                try:
                    await subscription.refer_notifier.close()
                except BaseException as error:
                    errors.append(error)
        self.subscriptions.clear()
        self.publications.clear()
        if errors:
            raise BaseExceptionGroup("SIP event server cleanup failed", errors)


@dataclass(frozen=True, slots=True)
class SipPresencePublication:
    """One bounded presence publication owned by the application surface."""

    entity_tag: str
    body: bytes
    expires_at: float
    target: str = ""
    publication_id: str = ""


SipFollowUpSender = Callable[
    [sip.SipMessage, tuple[str, int], SipRequestResult],
    Awaitable[sip.SipMessage | None],
]


@dataclass(slots=True)
class SipEventSubscription:
    """One event package using a shared dialog and bounded notification owner."""

    key: str
    dialog: SubscriptionDialog
    target: str
    subscriber: str
    to_tag: str
    request: sip.SipMessage
    addr: tuple[str, int]
    _expires_at: float | None
    sender: SipFollowUpSender
    notify_lock: asyncio.Lock
    transport: str = ""
    authentication_generation: str | None = None
    registration_generation: str = ""
    outbound_flow: AuthenticatedOutboundFlow | None = None
    event: str = "presence"
    mailbox_id: str = ""
    dialog_endpoint_id: str = ""
    presence_endpoint_id: str = ""
    feature_endpoint_id: str = ""
    dialog_filter: tuple[str, str, str] = ("", "", "")
    dialog_version: int = 0
    dialog_snapshot: tuple = ()
    notify_task: asyncio.Task | None = None
    pending_notification: SipRequestResult | None = None
    notify_terminated: bool = False
    refer_notifier: sip_transfer.ReferNotifier | None = None

    def dialog_recipient(self) -> DialogRecipient | None:
        # A specific dialog filter must never match a synthetic indicator.
        if any(self.dialog_filter):
            return None
        previous_id = self.dialog_snapshot[0].identity if self.dialog_snapshot else ""
        return DialogRecipient(self.subscriber, self.addr, self.transport, previous_id)

    @property
    def expires_at(self):
        if self.refer_notifier is not None:
            return self.refer_notifier.expires_at
        return self._expires_at

    @expires_at.setter
    def expires_at(self, value):
        if self.refer_notifier is not None:
            raise RuntimeError("REFER expiry belongs to its notifier")
        self._expires_at = value


def _subscription_key(request: sip.SipMessage) -> str:
    package, parameters = sip._split_semicolon_params(request.header("Event"))
    event_id = dict(parameters).get("id") or ""
    return f"{request.header('Call-ID')}:{sip.extract_tag(request.header('From'))}:{package.strip().lower()}:{event_id}"


def _publication_expires(value: str) -> int:
    expires = sip.DEFAULT_EVENT_SUBSCRIPTION_EXPIRES if not value.strip() else int(value)
    if expires < 0:
        raise ValueError("invalid presence expiry")
    return min(expires, sip.DEFAULT_EVENT_SUBSCRIPTION_EXPIRES)


def _uri_from_header(value: str) -> str:
    start = value.find("<")
    end = value.find(">", start + 1)
    if start >= 0 and end > start:
        return value[start + 1 : end].strip()
    return value.split(";", 1)[0].strip()
