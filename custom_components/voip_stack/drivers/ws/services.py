# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Host capabilities required by an admitted document participation."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from ...pbx.call.application import ApplicationMedia, PreparedApplication
    from ...pbx.call.termination import TerminationIntent
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from .runtime import MediaWebSocketOwner
    from .browser_application_source import BrowserApplicationSource


class DocumentServices(Protocol):
    def endpoint(self, endpoint_id: str) -> PhoneEndpoint | None: ...

    def owners_for(self, channel: str) -> dict[str, MediaWebSocketOwner]: ...

    def video_permissions(self, endpoint_id: str) -> tuple[bool, bool]:
        """Return the account's video permission and local camera permission."""
        ...

    async def prepare_application(
        self, source: BrowserApplicationSource, on_complete: Callable[[TerminationIntent], Awaitable[None]],
        *, caller: str | None,
    ) -> PreparedApplication[ApplicationMedia]: ...
