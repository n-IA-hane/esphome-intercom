"""Translate a selected phone surface into the common pickup route request."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.exceptions import ServiceValidationError

from .phone_endpoint import ha_client_endpoint
from .roster import RosterEntry
from .router import RouteAction, RouteDecision


@dataclass(slots=True)
class PickupDestination:
    call: object
    endpoint: object

    def claim_parking(self, lot, slot):
        return lot.claim(slot, f"pickup:{self.call.context.id}:{self.endpoint.endpoint_id}")

    def route_arguments(self):
        return {}

    def authorize_claim(self, claim):
        """A SIP offer confers no browser-answer authority."""

    async def accept_forward(self, session, claim, outcome):
        return outcome

    async def pickup_fork(self, session, *, selection=None):
        from .fork_pickup import ForkPickup, SipForkCandidate
        return await ForkPickup(self.call, self.endpoint, session, SipForkCandidate(), selection=selection).run()


    def ensure_available(self):
        if (self.endpoint.active_call_id or self.endpoint.availability.value != "available"
                or self.endpoint.dnd):
            raise ServiceValidationError("Choose an available phone for pickup")


class BrowserPickupDestination(PickupDestination):
    async def pickup_fork(self, session, *, selection=None):
        from .fork_pickup import ForkPickup, BrowserForkCandidate
        return await ForkPickup(self.call, self.endpoint, session, BrowserForkCandidate(), selection=selection).run()

    def authorize_claim(self, claim):
        claim.browser_endpoint_id = self.endpoint.endpoint_id

    def claim_parking(self, lot, slot):
        return lot.claim(slot, f"pickup:{self.call.context.id}:{self.endpoint.endpoint_id}",
            browser_endpoint_id=self.endpoint.endpoint_id)

    def route_arguments(self):
        endpoint, data = self.endpoint, self.call.data
        return {"_resolved_decision": RouteDecision(RouteAction.ANSWER_HA,
            target=endpoint.username, entry=RosterEntry(endpoint.username,
                metadata={"local_ha": True, "endpoint_id": endpoint.endpoint_id,
                    "accepted_browser_answer": {"action": "answer_ha",
                        "endpoint_id": endpoint.endpoint_id,
                        "media_client_id": str(data.get("media_client_id") or ""),
                        **{key: data[key] for key in ("send_video", "accept_video") if key in data}}}))}

    async def accept_forward(self, session, claim, outcome):
        """Complete a frame-only offer through the existing browser answer driver."""
        from homeassistant.core import ServiceCall
        from .forward_plan import TransferResult
        from .runtime_data import require_runtime_data
        from .softphone_answer import async_answer_browser_call
        from .softphone_commands import async_resolve_browser_call_command

        if outcome is not None and outcome.committed_for(session):
            return outcome
        registry = require_runtime_data(self.call.hass).sip
        if (outcome is None or outcome.status != "ringing"
                or not claim.authorizes_browser_answer(session, self.endpoint.endpoint_id)
                or registry.resource_for(session.call_id, "pickup") is not claim
                or session.browser_participant(self.endpoint.endpoint_id) is None):
            return outcome
        claim.claimed = True
        data = {"device_id": self.endpoint.device_id, "call_id": session.call_id,
            "expected_generation": claim.token.generation,
            "media_client_id": str(self.call.data.get("media_client_id") or ""),
            **{key: self.call.data[key] for key in ("send_video", "accept_video") if key in self.call.data}}
        answer = ServiceCall(self.call.hass, "voip_stack", "answer", data, context=self.call.context)
        command = await async_resolve_browser_call_command(self.call.hass, answer,
            endpoint_id=self.endpoint.endpoint_id, endpoint=self.endpoint)
        await async_answer_browser_call(self.call.hass, answer, command)
        if not session.owns(claim.token) or session.state != "in_call":
            raise ServiceValidationError("The original conversation changed during pickup")
        return TransferResult("connected", self.endpoint.username, committed=True,
            owner=session.owner, generation=session.generation, call_id=session.call_id)

    def ensure_available(self):
        if self.endpoint.active_call_id or self.endpoint.dnd:
            raise ServiceValidationError("Choose an idle phone for pickup")


def pickup_destination(call, endpoint):
    """The transport choice is made once at the service-to-driver boundary."""
    if str(call.data.get("media_client_id") or "").strip():
        endpoint = ha_client_endpoint(endpoint)
        if endpoint is None:
            raise ServiceValidationError("The selected account cannot receive this call in Home Assistant")
    driver = BrowserPickupDestination if endpoint.kind.is_softphone else PickupDestination
    return driver(call, endpoint)
