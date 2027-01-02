# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Answer the direct number key, change the caller's own switch and hang up."""

from dataclasses import dataclass

from homeassistant.core import HomeAssistant

from ...pbx.application import ApplicationCall
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent
from ...pbx.plan.roster import RosterEntry
from ..runtime.entry import call_runtime_artifacts, require_runtime_data
from ..sip.direct_number import direct_selected, direct_switchable, set_direct_number
from .application_host import attach_application_policy


@dataclass(slots=True)
class DirectNumberKey:
    call: ApplicationCall
    hass: HomeAssistant
    endpoint_id: str

    async def run(self) -> None:
        try:
            await self.call.answer()
            self.call.require_current()
            runtime = require_runtime_data(self.hass)
            endpoint = runtime.endpoints.require(self.endpoint_id)
            set_direct_number(self.hass, self.endpoint_id, not direct_selected(runtime, endpoint))
        finally:
            self.call.finish(TerminationIntent(TerminalReason.COMPLETED, detail="direct_number_complete"))

    def stopping(self, _reason: str) -> None:
        """Leave participation retirement to the common host."""

    async def close(self) -> None:
        """The key owns no additional resources."""


async def enter_direct_number_application(hass, request, local_ip):
    """Use the admitted caller, never an account supplied as digits."""
    from ...pbx.plan.plan import ApplicationResult

    runtime = require_runtime_data(hass)
    if not request.source_endpoint_id:
        return ApplicationResult.refused(TerminalReason.FORBIDDEN)
    if not direct_switchable(runtime, runtime.endpoints.get(request.source_endpoint_id)):
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    session = request.session
    call_runtime_artifacts(hass).transition(session.call_id, owner="direct_number", route_kind="direct_number",
        state="in_call" if request.already_answered else "ringing", callee="Direct number")
    application = attach_application_policy("direct_number",
        lambda call: DirectNumberKey(call, hass, request.source_endpoint_id), hass, session, request.source,
        RosterEntry("direct_number", name="Direct number"), local_ip,
        local_source=request.participant, previous=request.previous,
        source_driver=request.source_driver, membership_change=request.membership_change)
    application.start("direct-number-key")
    return ApplicationResult.deferred(application)
