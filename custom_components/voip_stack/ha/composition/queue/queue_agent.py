# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authenticated self-service queue keys and their existing BLF projection."""
from ....pbx.call.causes import TerminalReason
from ....apps.queue.agent import QueueAgent, queue_agent_address
from ...runtime.entry import get_queue_manager
from ..application_host import attach_application_policy
from ....pbx.plan.roster import RosterEntry


async def enter_queue_agent_application(hass, request, local_ip):
    """Use the admitted caller identity, never an operator supplied as digits."""
    from ....pbx.plan.plan import ApplicationResult
    from ...runtime.entry import call_runtime_artifacts as call_registry

    if not request.source_endpoint_id:
        return ApplicationResult.refused(TerminalReason.FORBIDDEN)
    manager = get_queue_manager(hass)
    address = queue_agent_address(manager, request.decision.queue_agent, request.source_endpoint_id)
    if address is None:
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    registry, session = call_registry(hass), request.session
    registry.transition(session.call_id, owner="queue_agent", route_kind="queue_agent",
        state="in_call" if request.already_answered else "ringing", callee="Queue membership")
    queue_id, endpoint_id, control = address
    class States:
        def read(self):
            return manager.agent_states[queue_id][endpoint_id]
        def write(self, state):
            manager.set_agent_state(queue_id, endpoint_id, state)
    def agent(call):
        async def confirm(event):
            from .prompts import announce
            queue = manager.resolve(queue_id)
            if queue is not None:
                await announce(call, hass, manager.policy(queue_id), event, queue.name)
        return QueueAgent(call, States(), control, confirm)

    application = attach_application_policy("queue_agent",
        agent, hass, session, request.source,
        RosterEntry("queue_agent", name="Queue membership"), local_ip,
        local_source=request.participant, previous=request.previous,
        source_driver=request.source_driver, membership_change=request.membership_change)
    application.start("queue-agent-control")
    return ApplicationResult.deferred(application)
