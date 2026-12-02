"""One forward transaction for a selected retained participant.

Source drivers stage or restore only their own membership. Admission, waiting
for the destination, failure status and cancellation draining happen once for
browser and SIP sources alike.
"""

from __future__ import annotations

import asyncio

from .core.sip_transfer import SipTransferResult
from .forward_plan import await_forward_result
from .session_cleanup import async_wait_for_cleanup


class RetainedTransfer:
    def __init__(self, runtime, session, *, endpoint_id="", source=None):
        self.runtime, self.session, self.endpoint_id, self.source = runtime, session, endpoint_id, source

    async def restore(self):
        if self.source is not None:
            await self.source.restore(self.runtime)

    def finish(self, success):
        if self.source is not None:
            self.source.finish(success=success)

    async def run(self, destination, *, selection=None):
        from .fsm import sip_failure_response

        registry, session = self.runtime.sip, self.session
        task, success = None, False
        try:
            task = await registry.forward_call(call_id=session.call_id,
                destination=destination, on_failure="resume", expected_state=session.state,
                control_endpoint_id=self.endpoint_id, selection=selection)
            if task is None:
                task = registry.task_for(session.call_id, "forward")
            outcome = await await_forward_result(task) if task is not None else None
            success = outcome is not None and outcome.committed_for(session)
            reason = str(getattr(outcome, "reason", "") or "transfer_failed")
            if not success:
                await self.restore()
            status = (200 if success else outcome.sip_status
                if outcome is not None and outcome.sip_status else sip_failure_response(reason)[0])
            return SipTransferResult(success, status, "completed" if success else reason,
                retained_call=success and session.live)
        except BaseException:
            if task is not None and not task.done():
                task.cancel()
                await async_wait_for_cleanup(asyncio.gather(task, return_exceptions=True))
            await self.restore()
            raise
        finally:
            self.finish(success)


class BrowserSourceTransfer(RetainedTransfer):
    async def restore(self):
        source, registry, session = self.source, self.runtime.sip, self.session
        if not source.committed and session.live:
            source.resume()
            registry.release_resource(session.call_id, f"browser_source:{session.call_id}", value=source)

    def finish(self, success):
        # The browser frame source belongs to the committed successor or was
        # restored above. It has no separate REFER dialog to retire here.
        pass


async def prepare_retained_transfer(hass, control, referrer, wire_id, *, endpoint_id="", transaction=None):
    from .pending_sip_destination import EstablishedSipDestination
    from .runtime_data import require_runtime_data

    control.require_current()
    runtime, session = require_runtime_data(hass), control.session
    if runtime.sip.forward_call is None or control.application is not None:
        return None
    # A browser issuing the command retains its SIP peer. Its forward-source
    # driver captures that exact permanent leg and its live media descriptor.
    selected = session.browser_participant(endpoint_id)
    if selected is not None:
        return RetainedTransfer(runtime, session, endpoint_id=endpoint_id)
    operation = await EstablishedSipDestination.prepare(hass, runtime, session,
        referrer, wire_id, refer_operation=transaction)
    if operation is None:
        return None
    return RetainedTransfer(runtime, operation.session, source=operation)


async def transfer_frame_conversation(hass, control, request, *, runtime=None, selection=None):
    from .account_dialing import account_uses_ha_only
    from .local_softphone_runtime import PendingLocalSource
    from .pbx_routing import browser_endpoint_can_ring
    from .runtime_data import require_runtime_data, sip_endpoint_manager

    control.require_current()
    runtime, session = runtime or require_runtime_data(hass), control.session
    registry = runtime.sip
    connection = registry.resource_for(session.call_id, "browser_connection")
    if connection is None or connection.closed.is_set():
        return None
    bridge = runtime.local_bridge
    current = bridge.get_call(session.call_id)
    if current is None or request.endpoint_id not in {current.caller_endpoint_id, current.callee_endpoint_id}:
        return SipTransferResult(False, 403, "call_not_owned")
    if request.replaces_call_id:
        return SipTransferResult(False, 488, "local_transfer_unavailable")
    target = runtime.endpoints.resolve(request.destination)
    if target is not None and (target.dnd or target.active_call_id):
        return SipTransferResult(False, 486, "busy")
    retained = current.callee_endpoint_id if request.endpoint_id == current.caller_endpoint_id else current.caller_endpoint_id
    if account_uses_ha_only(hass, target):
        if not browser_endpoint_can_ring(target):
            return SipTransferResult(False, 480, "unavailable")
        bridge.redirect_ringing(session.call_id, target.endpoint_id,
            retained_endpoint_id=retained, selection=selection)
        return SipTransferResult(True, 200, "completed", retained_call=True)
    manager = sip_endpoint_manager(hass)
    if manager is None or registry.forward_call is None:
        return SipTransferResult(False, 488, "local_transfer_unavailable")
    previous = registry.resource_for(session.call_id, "browser_source")
    if previous is not None and not previous.committed:
        return SipTransferResult(False, 491, "transfer_in_progress")
    source = PendingLocalSource(hass, current, manager.local_ip,
        int(runtime.transport_config["sip_port"]), retained_endpoint_id=retained)
    if previous is not None:
        registry.release_resource(session.call_id, f"browser_source:{session.call_id}", value=previous)
    registry.own_resource(session.call_id, f"browser_source:{session.call_id}", source, None)
    registry.set_pending_invite(session.call_id, source.invite)
    return await BrowserSourceTransfer(runtime, session, source=source).run(request.destination, selection=selection)


async def transfer_browser_referral(hass, control, target, *, referrer=None, wire_id="", selection=None):
    """Handle REFER only when its opposite participant is an existing browser."""
    from .endpoint_session import LegKind, LegPhase
    from .runtime_data import require_runtime_data
    from .browser_transfer import transfer_browser_target

    control.require_current()
    runtime, session = require_runtime_data(hass), control.session
    if session.state not in {"in_call", "held"}:
        return None
    browsers = [leg for leg in session.legs.values()
        if leg.kind is LegKind.BROWSER and leg.dialog is None
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
        and leg.endpoint_id in session.endpoint_claims]
    if len(browsers) != 1:
        return None
    referring = (runtime.sip.client_leg_for(referrer, call_id=session.call_id)
        if referrer is not None else next((leg for leg in session.legs.values()
            if leg.kind in {LegKind.SIP, LegKind.TRUNK, LegKind.ESPHOME}
            and (leg.sip_call_id or leg.leg_id) == (wire_id or session.call_id)), None))
    if referring is None:
        return None
    return await transfer_browser_target(hass, runtime, session, referrer, target,
        wire_id=wire_id, selection=selection)
