"""Adapt a retained browser to the existing forward and session handoff owners."""



import asyncio

from .session_cleanup import async_wait_for_cleanup
from .forward_plan import await_forward_result




async def transfer_browser_target(hass, runtime, session, referrer, target, *, server=None, wire_id="", selection=None):
    """Use normal forwarding for a REFER whose opposite participant is a browser."""
    from .core.sip_transfer import SipTransferResult
    from .call_replaces import ReplacementRejected
    from .sip_leg_control import TransferAdmissionError

    try:
        source = session.control.browser_transfer_source(hass, referrer, wire_id=wire_id)
        destination = source.admit_target(target)
    except TransferAdmissionError as error:
        return SipTransferResult(False, error.status, error.reason)
    except RuntimeError:
        return SipTransferResult(False, 481, "call_not_found")
    previous = runtime.sip.resource_for(session.call_id, "browser_source")
    if previous is not None and not previous.committed:
        return SipTransferResult(False, 491, "transfer_in_progress")
    if previous is not None:
        runtime.sip.release_resource(session.call_id, f"browser_source:{session.call_id}", value=previous)
    runtime.sip.own_resource(session.call_id, f"browser_source:{session.call_id}", source, None)
    task, grant = None, None
    try:
        if target.replaces is not None:
            try:
                grant = source.replacement_grant(runtime, target)
            except ReplacementRejected as error:
                return SipTransferResult(False, error.status, "replacement_rejected")
            if grant is None:
                return SipTransferResult(False, 481, "replacement_not_found")
            from .browser_transfer_handoff import adopt_consultation
            return await adopt_consultation(hass, runtime, source, grant)
        runtime.sip.set_pending_invite(session.call_id, source.invite)
        task = await runtime.sip.forward_call(call_id=session.call_id,
            destination=destination, on_failure="resume", expected_state=session.state, selection=selection)
        if task is None:
            task = runtime.sip.task_for(session.call_id, "forward")
        outcome = await await_forward_result(task) if task is not None else None
        success = outcome is not None and outcome.committed_for(session)
        return SipTransferResult(success, 200 if success else 480,
                                 "completed" if success else "transfer_failed", retained_call=success and session.live)
    except BaseException:
        if task is not None and not task.done() and not source.committed:
            task.cancel()
            await async_wait_for_cleanup(asyncio.gather(task, return_exceptions=True))
        raise
    finally:
        if grant is not None:
            grant.release()
        if not source.committed:
            source.resume()
