# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose a retained participant and the configured destination resolver for forwarding."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...pbx.call.control import CallControl
    from ...pbx.call.session import CallSession
    from ...pbx.call.leg_driver import LegDriver
    from ...pbx.call.media_capabilities import SourceMediaCapabilities
    from ...pbx.bridge.membership import MembershipChange
    from ...pbx.call.operations import CallOperation
    from ...pbx.plan.plan import Plan
    from ...drivers.ws.browser_application_source import BrowserApplicationSource
    from .routing.endpoint_routing import EndpointRouteResolver
    from ..media.local_application import LocalCallApplication
    from ..media.media_connections import LocalMediaEndpoint
    from ...drivers.ws.dial import BrowserLeg
    from ...drivers.sip.outbound_attempts import OutboundLeg


@dataclass(frozen=True, slots=True)
class ForwardRuntime:
    """Explicit endpoint-owned operations used by call forwarding."""

    hass: HomeAssistant
    config: dict[str, object]
    local_ip: str
    route_resolver: EndpointRouteResolver
    browser_legs_for_member: Callable[..., tuple[BrowserLeg, ...]]
    prepare_outbound_leg: Callable[..., OutboundLeg | None]
    plan: Plan | None = None


@dataclass(frozen=True, slots=True)
class ForwardSource:
    """The selected permanent participation and its unchanged old membership."""

    session: CallSession
    driver: LegDriver
    media_source: BrowserApplicationSource | LocalMediaEndpoint
    control: CallControl
    application: LocalCallApplication | None = None
    receiver_endpoint_id: str = ""
    membership_change: MembershipChange | None = None
    route_token: CallOperation | None = None

    @property
    def call_id(self) -> str:
        return self.session.call_id

    @property
    def invite(self):
        invite = self.media_source.invite
        return (replace(invite, caller=self.membership_change.caller)
            if self.membership_change is not None else invite)

    @property
    def media_capabilities(self) -> SourceMediaCapabilities:
        return self.driver.media_capabilities

    def validate(self) -> None:
        self.control.require_current()
        self.driver.require_current()
        if self.driver.session is not self.session:
            raise RuntimeError("The retained participation moved to another call")
        if self.membership_change is not None:
            self.membership_change.validate()
        if self.application is not None:
            receipt = self.application.commit_receipt
            if receipt is None:
                raise RuntimeError("The retained application has no committed ownership")
            if self.route_token is None:
                receipt.require_current()
            else:
                receipt.require_retained_for(self.route_token)
