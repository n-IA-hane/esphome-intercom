# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Entry services consumed by one SIP event server."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from ...core.sip import SipMessage
    from ...pbx.account.endpoint_registry import EndpointRegistry
    from ...pbx.runtime.registry import CallRegistry
    from .event_methods import SipFollowUpSender
    from .dialog_info import DialogRecipient, DialogState
    from .sip_endpoint import SipEndpointManager
    from .sip_listener_request import SipRequestResult
    from .sip_trunk import SipTrunkClient
    from .sip_listener import SipUdpEndpoint

type DialogIndex = Mapping[str, tuple[DialogState, ...]]
type Unsubscribe = Callable[[], None]


@dataclass(slots=True)
class DialogPresentations:
    """Handset lookups scoped to one synchronous dialog update."""

    resolve: Callable[[str, tuple[str, int], str], frozenset[str]] | None = None
    options: dict[tuple[str, tuple[str, int], str], frozenset[str]] = field(default_factory=dict)


class MailboxCounts(Protocol):
    def counts(self, endpoint_id: str, /) -> tuple[int, int]: ...


class SipEventServices(Protocol):
    @property
    def calls(self) -> CallRegistry | None: ...
    @property
    def endpoints(self) -> EndpointRegistry | None: ...
    @property
    def trunks(self) -> Mapping[str, SipTrunkClient]: ...
    @property
    def max_dialog_expiry(self) -> int: ...

    def inbound_server(self, call_id: str) -> SipEndpointManager | SipUdpEndpoint | None: ...
    async def discover_profile(self, request: SipMessage, address: tuple[str, int],
                               transport: str, sender: SipFollowUpSender | None) -> SipRequestResult | None: ...
    def dialog_target(self, target: str, username: str) -> str: ...
    def all_dialogs(self) -> DialogIndex: ...
    def dialog_states(self, target: str, *, dialogs: DialogIndex | None = None,
                      recipient: DialogRecipient | None = None,
                      presentations: DialogPresentations | None = None) -> tuple[DialogState, ...] | None: ...
    def observe_dialogs(self, changed: Callable[[DialogIndex], None]) -> Unsubscribe: ...
    def observe_queues(self, changed: Callable[..., None]) -> Unsubscribe | None: ...
    def observe_presence(self, changed: Callable[[str, bool], None]) -> Unsubscribe: ...
    def own_mailbox_alias(self, target: str) -> bool: ...
    async def mailbox(self, endpoint_id: str) -> MailboxCounts | None: ...
    def observe_mailbox(self, changed: Callable[[str, bool], None]) -> Unsubscribe: ...
    async def set_dnd(self, endpoint_id: str, enabled: bool) -> None: ...
    def message_received(self, sender: str, recipient: str, content_type: str, message: str) -> None: ...
    def presence_published(self, account: str, expires: int) -> None: ...
