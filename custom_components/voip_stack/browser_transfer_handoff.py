"""Adopt a consultation by connecting its existing legs to the retained browser."""
from .fsm import TerminalReason


import asyncio

from .call_activity import CallActivityKind
from .bridge_manager import async_watch_owned_sip_dialog
from .browser_media_connection import reserve_retained_browser_connection
from .core.sip_transfer import SipTransferResult
from .endpoint_session import LegKind, TerminationIntent


async def adopt_consultation(hass, runtime, source, grant):
    calls, consultation = runtime.sip, grant.consultation
    original = source.validate()
    target = str(consultation.metadata.get("dest_endpoint_id") or consultation.metadata.get("endpoint_id") or "")
    endpoint = runtime.endpoints.get(target)
    if (not grant.current() or not consultation.live or consultation.state not in {"in_call", "held"}
            or original is consultation or endpoint is None or target not in consultation.endpoint_claims
            or grant.endpoint_id != source.call.caller_endpoint_id):
        return SipTransferResult(False, 481, "replacement_not_found")
    existing = calls.resource_for(consultation.call_id, "softphone_media")
    if endpoint.supports_ha_client and existing is not None and existing.get("endpoint_id") == target:
        target_leg = next((leg for leg in consultation.legs.values()
            if leg.endpoint_id == target and leg.kind is LegKind.BROWSER and not leg.closed), None)
        if target_leg is None:
            return SipTransferResult(False, 481, "replacement_not_found")
        target_media = calls.get_leg_media(consultation.call_id, target_leg.leg_id)

        def move_participant():
            original.inherit_routing(original, consultation)
            calls.transfer_endpoint_claim(consultation.call_id, original.call_id, target)
            if calls.remove_leg(consultation.call_id, target_leg.leg_id) is not target_leg:
                raise RuntimeError("The answered browser participant changed")
            if target_leg.media is None:
                target_leg.media = target_media

        def publish_browser(_connection):
            # The answered participation carries both its document identity
            # and its HA user. A local media connection does not authorize an
            # administrator to claim a previously answered private leg.
            controllers = consultation.metadata.get("controller_user_ids")
            controller = str((controllers.get(target) if controllers is not None
                else consultation.metadata.get("controller_user_id")) or "").strip()
            if controller:
                calls.bind_controller(original.call_id, user_id=controller, endpoint_id=target)
            # This answered browser now belongs to the retained conversation.
            # Its predecessor must not publish a terminal state for this owner.
            if consultation.metadata.get("endpoint_id") == target:
                consultation.metadata.pop("endpoint_id")
            calls.update_media(original.call_id, media_handoffs={target: {
                "previous_call_id": consultation.call_id, "endpoint_id": target,
                "media_client_id": str(existing.get("media_client_id") or ""),
            }})
            original.absorb_consultation(consultation)
        source.connect_answered_browser(target, str(existing.get("media_client_id") or ""),
            callee_leg=target_leg, ownership_sessions=(consultation,),
            commit_owner=move_participant, publish=publish_browser)
        owner = runtime.media.owners_for("audio").get(f"{target}|{consultation.call_id}")
        if owner is not None:
            owner.revoke()
    else:
        destination_id = calls.bridge_link_for(consultation.call_id)
        client = calls.sip_client_for(destination_id)
        destination_leg = consultation.legs.get(destination_id)
        if client is None or client.dialog is None or destination_leg is None:
            return SipTransferResult(False, 488, "local_transfer_unavailable")
        connection = await reserve_retained_browser_connection(hass, original, consultation,
            destination_id, endpoint_id=source.call.caller_endpoint_id,
            media_client_id=source.call.caller_media_owner_id,
            camera_send=source.caller_video_send, receive_video=source.caller_video_receive)
        ready = asyncio.Event()
        async def watch():
            await ready.wait()
            await async_watch_owned_sip_dialog(calls, original.call_id, client, original.generation)
        watcher = asyncio.create_task(watch(), name=f"voip-consultation-destination-{destination_id}")
        previous_connection = calls.resource_for(consultation.call_id, "relay")
        previous_source_connection = calls.resource_for(original.call_id, "relay")
        committed = False
        try:
            await connection.prepare(allow_detached=True)
            source.validate()
            if (not grant.current() or not consultation.live
                    or consultation.legs.get(destination_id) is not destination_leg
                    or calls.resource_for(original.call_id, "relay") is not previous_source_connection
                    or calls.resource_for(consultation.call_id, "relay") is not previous_connection):
                raise RuntimeError("The consultation changed before transfer")
            def preserve(handoff):
                source.preserve_handoff(handoff)
                handoff.preserve(client, "on_refer")

            def publish(_connection):
                original.inherit_routing(original, consultation)
                source.commit()
                if calls.remove_leg(consultation.call_id, destination_id) is not destination_leg:
                    raise RuntimeError("The consultation signaling leg changed")
                original.add_leg(destination_leg)
                calls.leg_index[destination_id] = original.call_id
                calls.forget_bridge_link(consultation.call_id)
                if previous_connection is not None:
                    calls.release_resource(consultation.call_id, f"relay:{consultation.call_id}", value=previous_connection)
                client.on_refer = None
                calls.attach_sip_client(original.call_id, destination_id, client, state="in_call")
                calls.set_bridge_link(original.call_id, destination_id)
                calls.attach_client_watcher(destination_id, watcher)
                calls.transfer_endpoint_claim(consultation.call_id, original.call_id, target)
                original.update_metadata(dest_endpoint_id=target, target_endpoint_id=target,
                    connected_party=consultation.callee,
                    outbound_trunk_id=consultation.metadata.get("outbound_trunk_id", ""))
                original.absorb_consultation(consultation)
                calls.transition(original.call_id, owner="ha_softphone", state="in_call",
                    callee=consultation.callee, route_kind=consultation.route_kind)
            connection.commit(publish=publish, ownership_sessions=(consultation,),
                preserve_handoff=preserve)
            committed = True
            if previous_connection is not None:
                await previous_connection.stop()
            await connection.finalize()
        except BaseException:
            if not committed:
                await connection.rollback()
            elif original.live:
                calls.request_termination(original.call_id, TerminationIntent(TerminalReason.MEDIA_ERROR, detail='media_handoff_failed'),
                    generation=original.generation)
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            raise
        calls.cancel_task(consultation.call_id, f"client_watcher:{destination_id}")
        ready.set()
        source.connected(consultation.callee, consultation.route_kind)
        original.record_activity(CallActivityKind.TRANSFERRED, source='REFER')

    async def retire():
        try:
            await source.close_referrer()
        finally:
            barrier = calls.request_termination(consultation.call_id, TerminationIntent(TerminalReason.FORWARDED),
                                                generation=consultation.generation)
            if barrier is not None:
                await barrier
    source.after_refer(retire)
    return SipTransferResult(True, 200, "completed", retained_call=True)
