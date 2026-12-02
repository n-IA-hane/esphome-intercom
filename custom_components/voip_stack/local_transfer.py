"""Local audio transfer for a remaining peer which cannot execute REFER."""
from .fsm import TerminalReason


import asyncio
import logging

from .call_activity import CallActivityKind
from .bridge_manager import async_watch_sip_bridge_destination
from .call_projection import publish_media_route
from .core.sip_transfer import SipTransferResult
from .endpoint_session import CleanupStage, LegPhase, TerminationIntent
from .media_connections import prepare_retained_connection
from .session_cleanup import async_wait_for_cleanup
from .sip_leg_control import prepare_leg_retirement
from .softphone_termination import async_terminate_sip_bridge_session

_LOGGER = logging.getLogger(__name__)


async def try_local_audio_transfer(hass, runtime, grant, referrer):
    calls = runtime.sip
    original, consultation = grant.original, grant.consultation
    if (original is consultation or not original.live or not consultation.live
            or original.absorbed_into_call_id or consultation.absorbed_into_call_id
            or not grant.current() or grant.pending_call_id):
        return SipTransferResult(False, 481, "call_not_found")
    _root, old_destination = calls.bridge_for(original.call_id)
    _root, new_destination = calls.bridge_for(consultation.call_id)
    old_leg = original.legs.get(old_destination)
    client = calls.sip_client_for(new_destination)
    source_relay = calls.resource_for(original.call_id, "relay")
    destination_relay = calls.resource_for(consultation.call_id, "relay")
    if (old_leg is None or old_leg.dialog is None or old_leg.dialog.dialog is None
            or client is None or client.dialog is None
            or source_relay is None or destination_relay is None):
        return None
    destination_leg = consultation.legs.get(new_destination)
    if destination_leg is None:
        return SipTransferResult(False, 500, "media_ownership_changed")
    destination_trunk_id = destination_leg.trunk_id if destination_leg is not None else ""
    from_callee = old_leg.dialog is referrer
    source_leg = (next((leg for leg in original.legs.values()
                        if leg.role == "caller" and leg is not old_leg
                        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}), None)
                  if from_callee else old_leg)
    if source_leg is None:
        return SipTransferResult(False, 500, "media_ownership_changed")
    retiring_leg = (old_leg if from_callee else next((leg for leg in original.legs.values()
        if leg.role == "caller" and leg is not old_leg
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}), None))
    if retiring_leg is None:
        return SipTransferResult(False, 500, "media_ownership_changed")
    source_client = source_leg.dialog
    transferrer = str(original.metadata.get("dest_endpoint_id" if from_callee else "source_endpoint_id") or "")
    target = str(consultation.metadata.get("dest_endpoint_id") or "")
    if target and (target not in consultation.endpoint_claims
                   or runtime.endpoints.require(target).active_call_id != consultation.call_id):
        return SipTransferResult(False, 486, "busy")
    if not from_callee and grant.endpoint_id and (
        grant.endpoint_id not in original.endpoint_claims
        or runtime.endpoints.require(grant.endpoint_id).active_call_id != original.call_id
    ):
        return SipTransferResult(False, 486, "busy")
    goal = original
    retirement = prepare_leg_retirement(hass, original, retiring_leg,
        transaction=(getattr(referrer, "_incoming_refer_task", None)
                     if referrer is not None else asyncio.current_task()))
    ready = asyncio.Event()
    watchers = []
    prepared = None
    def commit_owner(relay):
        goal.inherit_routing(original, consultation)
        retirement.commit()
        calls.remove_leg(consultation.call_id, new_destination)
        goal.add_leg(destination_leg)
        calls.forget_bridge_link(consultation.call_id)
        for session, retired in ((original, source_relay), (consultation, destination_relay)):
            session.release_resource(f"relay:{session.call_id}", value=retired)
            goal.add_resource(f"retired_relay:{session.call_id}", retired,
                              lambda _reason, value=retired: value.stop(), stage=CleanupStage.MEDIA)
        calls.attach_relay(goal.call_id, relay)

        def watch_client(value):
            async def watch():
                await ready.wait()
                await async_watch_sip_bridge_destination(
                    hass, client=value, source_call_id=goal.call_id,
                    terminate_sip_bridge=async_terminate_sip_bridge_session,
                )
            task = asyncio.create_task(watch(), name=f"voip-bridge-destination-{value.dialog_ids.call_id}")
            watchers.append(task)
            return task

        if not from_callee:
            calls.forget_bridge_link(goal.call_id)
            calls.add_leg(goal.call_id, old_destination, role="caller", state="in_call", endpoint_id=grant.endpoint_id)
            goal.caller = str(goal.metadata.get("connected_party") or goal.callee)
            goal.update_metadata(source_endpoint_id=grant.endpoint_id)
        if transferrer:
            calls.release_endpoint_claim(goal.call_id, transferrer)
            if goal.metadata.get("endpoint_id") == transferrer:
                goal.update_metadata(endpoint_id=grant.endpoint_id)
        goal.update_metadata(dest_endpoint_id=target, target_endpoint_id=target,
                             connected_party=consultation.callee,
                             outbound_trunk_id=consultation.metadata.get("outbound_trunk_id", ""))
        client.on_refer = None
        calls.register_bridge(source_call_id=goal.call_id, dest_call_id=new_destination,
                              client=client, lifecycle_task=watch_client(client), state="in_call",
                              caller=goal.caller, callee=consultation.callee, route_kind=consultation.route_kind,
                              source_leg_id=source_leg.leg_id,
                              expected_generation=goal.generation)
        goal.legs[new_destination].trunk_id = destination_trunk_id
        if target:
            calls.transfer_endpoint_claim(consultation.call_id, goal.call_id, target)
        goal.absorb_consultation(consultation)

    try:
        prepared = await prepare_retained_connection(hass, goal,
            source_session=original, source_leg_id=source_leg.leg_id,
            destination_session=consultation, destination_leg_id=destination_leg.leg_id)
        def preserve(handoff):
            if not grant.current():
                raise RuntimeError("The transfer authorization changed during preparation")
            retirement.preserve_handoff(handoff)
            for value in (client, source_client, referrer):
                if value is not None:
                    handoff.preserve(value, "on_refer")
        prepared.validate()
        relay = prepared.commit(commit_owner=commit_owner, ownership_sessions=(consultation,),
            preserve_handoff=preserve)

    except BaseException:
        async def rollback():
            try:
                if prepared is not None:
                    await prepared.rollback()
            finally:
                for task in watchers:
                    task.cancel()
                await asyncio.gather(*watchers, return_exceptions=True)

        await async_wait_for_cleanup(asyncio.create_task(rollback(),
            name=f"voip-transfer-rollback-{goal.call_id}"))
        raise
    new_watcher = calls.cancel_task(consultation.call_id, f"client_watcher:{new_destination}")
    ready.set()
    grant.release()
    calls.request_termination(consultation.call_id, TerminationIntent(TerminalReason.FORWARDED))
    retirement.after_refer()
    goal.record_activity(CallActivityKind.TRANSFERRED, source='REFER')
    publish_media_route(hass, goal.call_id, relay.media_route)
    results = await async_wait_for_cleanup(asyncio.gather(
        source_relay.stop(), destination_relay.stop(),
        *(task for task in (new_watcher,) if task is not None),
        return_exceptions=True,
    ))
    if goal.live:
        for session, retired, result in ((original, source_relay, results[0]), (consultation, destination_relay, results[1])):
            if isinstance(result, BaseException):
                _LOGGER.error("Retired transfer media cleanup failed call_id=%s", session.call_id)
            else:
                goal.release_resource(f"retired_relay:{session.call_id}", value=retired)
    return SipTransferResult(True, 200, "completed", retained_call=True)
