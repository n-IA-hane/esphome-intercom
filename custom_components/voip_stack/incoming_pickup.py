"""One incoming pickup transaction for a ringing or reserved conversation.

The SIP ingress contributes an offer; the retained participant and application
are resolved by the current call control. Parking contributes only a reservation
whose validation, commit and rollback follow the same connection transaction.
"""

import asyncio
from dataclasses import dataclass
from homeassistant.exceptions import ServiceValidationError
from .call_activity import CallActivityKind
from .fsm import TerminalReason
from .endpoint_session import CleanupStage, LegPhase, SessionHandoff
from .runtime_data import require_runtime_data, sip_endpoint_manager
from .sip_listener import SipInviteResult


@dataclass(slots=True)
class RetiredForward:
    endpoint_id: str
    task: object


async def prepare_incoming_pickup(hass, session, incoming, local_ip, *, target_endpoint=None, reservation=None, route_kind="pickup"):
    from .session_cleanup import async_wait_for_cleanup
    from .call_projection import publish_media_route
    from .inbound_answer import AnswerTransaction, bind_final_response, confirm_existing_caller_leg
    from .media_connections import prepare_pickup_connection
    from .call_pickup import PickupClaim, pickup_selection
    from .sip_runtime import send_final_response
    from .participant_control import release_browser_participant

    picker = incoming.identified_source_endpoint_id
    if not picker:
        return SipInviteResult(403, "Forbidden")
    runtime = require_runtime_data(hass)
    registry = runtime.sip
    application = session.control.application
    if (
        picker in session.endpoint_claims
        or registry.resource_for(session.call_id, "pickup") is not None
        or registry.get_session(incoming.call_id) is not None
        or (reservation is not None and (not reservation.current or application is None
            or application.media is None or not application.answered))
    ):
        if reservation is not None:
            reservation.rollback()
        return SipInviteResult(486, "Busy Here")
    try:
        selection = pickup_selection(session, target_endpoint=target_endpoint, reservation=reservation)
        source, local_source, native, application = session.control.pickup_source(hass, incoming, local_ip)
    except (ServiceValidationError, RuntimeError):
        if reservation is not None:
            reservation.rollback()
        return SipInviteResult(480, "Temporarily Unavailable")
    if source is None:
        if reservation is not None:
            reservation.rollback()
        return SipInviteResult(488, "Not Acceptable Here")
    fork_gate = registry.resource_for(session.call_id, "fork_answer")
    fork_answer = None
    claim = PickupClaim(picker, token=session.token, reservation=reservation,
        selection=selection)
    relay = None
    media_handoff = None
    local_media_descriptor = None
    local_media_adopted = False
    local_descriptor_before = None
    local_descriptor_staged = None
    previous_relay = registry.resource_for(session.call_id, "relay")
    acquired = False
    endpoint_claim_resource = None
    committed = False
    rollback_task = None
    retirement = None
    source_answered = False
    expected_control = session.control
    expected_state = session.state
    previous_forward = (
        session.control.routing_task(registry)
        if fork_gate is None
        else None
    )
    previous_destination = registry.bridge_link_for(session.call_id)

    def validate():
        claim.require_current(registry, session)
        if (
            (reservation is not None and not reservation.current)
            or not session.live
            or session.control is not expected_control
            or session.state != expected_state
        ):
            raise ServiceValidationError("The call was answered or its route changed")
        if fork_answer is not None and (
            fork_gate.closed or fork_gate.current is not fork_answer
            or (fork_answer.committed.done() and not fork_answer.accepted)
        ):
            raise ServiceValidationError("The group withdrew this pickup attempt")
        if native is not None:
            native.validate()
        previous_client = (
            registry.sip_client_for(previous_destination)
            if previous_destination
            else None
        )
        if previous_client is not None and previous_client.dialog is not None:
            raise ServiceValidationError("The original phone already answered")
        if (
            local_source is not None
            and local_source.outgoing
            and not local_source.retired
            and local_source.previous_client.dialog is not None
        ):
            raise ServiceValidationError("The original phone already answered")

    async def cleanup():
        if fork_answer is not None:
            fork_answer.finish(False)
        try:
            if media_handoff is not None:
                await media_handoff.rollback()
            elif relay is not None:
                await relay.stop()
        finally:
            if (local_source is not None and not local_media_adopted
                    and local_descriptor_before is not None
                    and local_source.media == local_descriptor_staged):
                local_source.media.clear()
                local_source.media.update(local_descriptor_before)
            if session.live:
                if local_source is not None:
                    local_source.preserve_answered_local_claims()
                # The media rollback may yield while another route admits this
                # account. A pickup preparation has no admitted picker leg yet;
                # a live one therefore belongs to its successor, even when the
                # CallControl and the account claim were reused unchanged.
                owns_picker_claim = (
                    acquired and session.owns(claim.token)
                    and session.control is expected_control
                    and registry.resource_for(session.call_id, "pickup") is claim
                    and any(resource is endpoint_claim_resource for resource in session.resources)
                    and not any(leg.endpoint_id == picker
                        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                        for leg in session.legs.values())
                )
                claim.release(registry, session)
                if owns_picker_claim:
                    registry.release_endpoint_claim(session.call_id, picker)
            if reservation is not None:
                reservation.rollback()

    async def rollback():
        nonlocal rollback_task
        if committed:
            return
        if rollback_task is None:
            rollback_task = asyncio.create_task(cleanup(), name=f"voip-pickup-rollback-{incoming.call_id}")
        await async_wait_for_cleanup(rollback_task)

    try:
        claim.install(registry, session, close=lambda _reason: rollback(), stage=CleanupStage.MEDIA)
        registry.claim_endpoint(
            session.call_id, picker, role="destination", adopt_transport=True
        )
        acquired = True
        endpoint_claim_resource = next((resource for resource in session.resources
            if resource.name == f"endpoint_claim:{picker}"), None)
        if local_source is not None:
            local_descriptor_before = dict(local_source.media)
        media_handoff, source_answered = await prepare_pickup_connection(
            hass, session, source, incoming, local_source=local_source, application=application)
        if local_source is not None:
            source = local_source.invite
            local_media_descriptor = media_handoff.source_media_descriptor
            local_descriptor_staged = dict(local_source.media)
        else:
            source = media_handoff.invite
            if native is not None:
                retirement = native.prepare_retirement()
        relay = media_handoff.relay
        validate()
        answer = media_handoff.answer_sdp(local_ip)
        if fork_gate is not None:
            fork_answer = fork_gate.submit(picker)
            if not await asyncio.shield(fork_answer.selected):
                raise ServiceValidationError("Another group member answered before pickup")
            validate()
    except asyncio.CancelledError:
        await rollback()
        if not session.live:
            return SipInviteResult(480, "Temporarily Unavailable")
        raise
    except (ServiceValidationError, ValueError, RuntimeError, OSError) as error:
        await rollback()
        return SipInviteResult(
            503 if isinstance(error, OSError) else 480, "Temporarily Unavailable"
        )
    except BaseException:
        await rollback()
        raise

    def preflight():
        validate()
        media_handoff.validate()
        if retirement is not None:
            retirement.validate()
        if registry.resource_for(session.call_id, "relay") is not previous_relay:
            raise ServiceValidationError("The original conversation changed before pickup")

    def publish_connection(connection):
        if retirement is not None:
            retirement.commit()
            native.retired = True
        if local_source is not None:
            current = registry.resource_for(session.call_id, "browser_source")
            if current is None:
                registry.own_resource(session.call_id,
                    f"browser_source:{session.call_id}", local_source, None)
            elif current is not local_source:
                raise ServiceValidationError("The browser source capability changed")
        incoming_leg = registry.attach_inbound_dialog(session.call_id, incoming.call_id,
            sip_endpoint_manager(hass), endpoint_id=picker,
            expected_generation=session.generation)
        if claim.selection is not None:
            incoming_leg.selection = claim.selection.redirected(picker)
        claimed = registry.transition(session.call_id, owner="bridge", state="in_call",
            caller=session.caller, callee=incoming.caller, route_kind=route_kind,
            source_endpoint_id=str(session.metadata.get("source_endpoint_id") or ""),
            dest_endpoint_id=picker, expected_generation=session.generation)
        if claimed is None:
            raise ServiceValidationError("The caller ended before pickup could complete")
        confirm_existing_caller_leg(registry, claimed, source.call_id)
        if previous_relay is not None:
            if not registry.release_resource(session.call_id,
                    f"relay:{session.call_id}", value=previous_relay):
                raise ServiceValidationError("The preceding connection changed")
            session.add_resource(f"pickup_retired_relay:{incoming.call_id}", previous_relay,
                lambda _reason: previous_relay.stop(), stage=CleanupStage.MEDIA)
        registry.attach_relay(session.call_id, connection)
        registry.take_media(session.call_id, provisional=True)
        registry.take_pending_invite(session.call_id)
        if local_source is not None:
            existing = registry.resource_for(session.call_id, "softphone_media")
            if existing is not None:
                registry.take_media(session.call_id)
            registry.attach_media(session.call_id, local_media_descriptor)
        registry.set_bridge_link(session.call_id, incoming.call_id)
        session.update_metadata(target_endpoint_id=picker, connected_party=incoming.caller)
        claim.claimed = True

    async def commit():
        nonlocal committed, local_media_adopted
        preflight()

        def claim_answer():
            with SessionHandoff(registry, session) as handoff:
                handoff.preserve(claim, "claimed")
                if retirement is not None:
                    handoff.preserve(retirement, "committed")
                    handoff.preserve(native, "retired")
                media_handoff.commit(commit_owner=publish_connection)
            return True

        answer_owner = AnswerTransaction(session,
            bind_final_response(send_final_response, hass, session.token, source))
        result = await answer_owner.commit(
            media_handoff.source_answer_sdp(local_ip)
            if local_source is None and not source_answered else "",
            claim=claim_answer, response_already_sent=source_answered)
        if not result.committed:
            raise ServiceValidationError("The caller ended before pickup could complete")
        committed = True
        claim.complete(registry, session)
        local_media_adopted = local_source is not None
        if fork_answer is not None:
            fork_answer.finish(True)
        claim.release(registry, session)
        if local_source is not None:
            local_source.connected(incoming.caller, route_kind)
        elif native is None and fork_gate is None and target_endpoint is not None and target_endpoint.supports_ha_client:
            release_browser_participant(hass, session, cause=TerminalReason.FORWARDED,
                endpoint_id=target_endpoint.endpoint_id, destination=incoming.caller)
        publish_media_route(hass, session.call_id, relay.media_route)
        session.record_activity(CallActivityKind.PICKED_UP)

    async def finalize():
        if not committed:
            return
        if retirement is not None:
            retirement.finalize()
        if previous_forward is not None:
            if registry.task_for(session.call_id, "forward") is previous_forward:
                registry.cancel_task(session.call_id, "forward")
            elif not previous_forward.done():
                previous_forward.cancel()
            retired = RetiredForward(target_endpoint.endpoint_id if target_endpoint is not None else "", previous_forward)
            name = f"retired_destination:forward:{incoming.call_id}"

            async def drain(_reason):
                await asyncio.gather(previous_forward, return_exceptions=True)

            resource = session.add_resource(
                name, retired, drain, stage=CleanupStage.LEG
            )

            async def finish_old_route():
                await resource.close("picked_up")
                if session.live:
                    registry.release_resource(session.call_id, name, value=retired)

            session.create_task(finish_old_route(), name="pickup-retired-forward")
        if previous_relay is not None:
            await previous_relay.stop()
            registry.release_resource(session.call_id,
                f"pickup_retired_relay:{incoming.call_id}", value=previous_relay)
        if application is not None:
            await application.release_media_for_forward()
            await application.close("picked_up")
            registry.release_resource(
                session.call_id,
                application.resource_name,
                value=application,
            )

    return SipInviteResult(
        200,
        "OK",
        answer_sdp=answer,
        media_contract=incoming,
        commit=commit,
        rollback=rollback,
        finalize=finalize,
        validate=preflight,
        connected_identity_name=session.caller,
        connected_identity_user=source.routing_caller,
    )
