"""The session-owned forward attempt and its staged destination and media resources."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace

from .call_projection import publish_bridge_projection
from .config import (
    trunk_config as _get_trunk_config,
)
from .const import (
    CONF_TRUNK_AUTH_USERNAME,
    CONF_TRUNK_OUTBOUND_PROXY,
    CONF_TRUNK_PASSWORD,
    CONF_TRUNK_USERNAME,
)
from .endpoint_dialing import OutboundLegPolicy
from .endpoint_session import TerminationIntent
from .forward_group import ForwardGroup
from .forward_plan import (
    ForwardPlan,
    ForwardRuntime,
    ForwardSource,
    TransferResult,
    source_dialog_is_answered,
)
from .fsm import (
    CallState,
    TerminalReason,
)
from .inbound_answer import (
    AnswerCommitResult,
    async_commit_runtime_answer,
)
from .media_reservation import release_video_media_reservation
from .outbound_dial import async_dial_outbound_leg
from .dial_fork import DialCandidate, DialForkController, terminal_reason
from .outbound_bridge_commit import (
    BridgeCommitData,
    BridgeCommitPolicy,
    async_commit_outbound_bridge,
)
from .pbx_trace import trace_call
from .phone_endpoint import EndpointAvailability
from .route_abort import (
    RouteAbortContext,
    RouteAbortIntent,
    async_abort_route,
)
from .router import RouteAction
from .runtime_data import (
    endpoint_directory,
)
from .session_cleanup import async_cleanup_sip_runtime, async_wait_for_cleanup
from .sip_client import SIP_TIMER_B
from .sip_runtime import (
    send_final_response as _sip_send_final_response,
)
from .call_events import home_phone_name as _ha_peer_name

_LOGGER = logging.getLogger(f"{__package__}.call_forwarder")


def validate_resolved_pickup(registry, call_id, endpoint_id, expected=None):
    """Resolve the same live directed or parked pickup claim at admission and handoff."""
    from .call_pickup import PickupClaim
    from .parking import ParkingCall

    parked = registry.resource_for(call_id, "parking")
    directed = registry.resource_for(call_id, "pickup")
    claim = (
        directed
        if isinstance(directed, PickupClaim)
        else parked.parked.claim
        if isinstance(parked, ParkingCall)
        else None
    )
    if (
        claim is None
        or (expected is not None and claim is not expected)
        or not claim.authorizes_browser_answer(
            registry.get_session(call_id), endpoint_id
        )
    ):
        raise ValueError(
            "A resolved HA pickup requires its current pickup claim and exact endpoint"
        )
    return claim


class ForwardOperation:
    """Perform the admitted handoff in the existing session's single forward task."""

    def __init__(
        self,
        runtime: ForwardRuntime,
        registry,
        source: ForwardSource,
        plan: ForwardPlan,
        artifacts,
        abort: RouteAbortContext,
        *,
        queue_offer=None,
        pickup_claim=None,
    ):
        self.runtime = runtime
        self.registry = registry
        self.source = source
        self.plan = plan
        self.artifacts = artifacts
        self.abort = abort
        self.queue_offer = queue_offer
        self.pickup_claim = pickup_claim
        self.invite = source.invite
        self.client = None
        self.reservation = None
        self.borrowed_reservation = False
        self.outbound_leg = None
        self.destination_call_id = ""
        self.claimed_endpoint_id = ""
        self.prepared_media = None
        self.parked_media = None
        self.retained_media = None
        self.preanswered = None
        self.failure_sip_status = 0
        self.failure_sip_reason = ""
        self.owned_sip_source = source.owned_sip_source

    async def commit_source_answer(
        self,
        answer_sdp: str,
        *,
        owner: str,
        callee: str,
        route_kind: str,
        response_already_sent: bool,
    ) -> AnswerCommitResult:
        local_source = self.source.local
        return await async_commit_runtime_answer(
            self.registry,
            self.source.call_id,
            answer_sdp,
            send_final_response=_sip_send_final_response,
            response_context=self.runtime.hass,
            owner=owner,
            caller=self.invite.caller,
            callee=callee,
            route_kind=route_kind,
            response_already_sent=response_already_sent or local_source is not None,
            **(
                {
                    "endpoint_id": local_source.call.caller_endpoint_id,
                    "source_endpoint_id": local_source.call.caller_endpoint_id,
                    "media_client_id": local_source.call.caller_media_owner_id,
                }
                if local_source is not None
                else {}
            ),
        )

    def local_answer_authorized(self, endpoint_id):
        from .call_pickup import PickupClaim
        from .parking import ParkingCall

        directed = self.registry.resource_for(self.source.call_id, "pickup")
        if isinstance(directed, PickupClaim) and directed.authorizes_browser_answer(
            self.source.session, endpoint_id
        ):
            return True
        parked = (
            self.source.application.parked.claim
            if isinstance(self.source.application, ParkingCall)
            else None
        )
        return parked is not None and parked.authorizes_browser_answer(
            self.source.session, endpoint_id
        )

    async def retire_application(self, *, pending_browser=False):
        application = self.source.application
        if application is None:
            return
        if application.owner == "parking":
            claim = application.parked.claim
            if pending_browser and claim is not None and claim.current:
                return
        await application.close("forwarded")
        self.registry.release_resource(
            self.source.call_id, application.resource_name, value=application
        )

    async def cleanup_failed_route(self, reason: str) -> None:
        # A terminal source can cancel this route while close_leg finishes.
        # Keep the remaining reservation and unpublished media cleanup in the
        # same barrier, even when the caller receives another cancellation.
        await async_wait_for_cleanup(asyncio.create_task(
            self._cleanup_failed_route(reason), name="voip-failed-route-cleanup"))

    async def _cleanup_failed_route(self, reason: str) -> None:
        registry = self.registry
        session = self.source.session
        call_id = self.source.call_id
        if self.prepared_media is not None:
            await self.prepared_media.rollback()
            if self.prepared_media.committed and self.parked_media is not None:
                await self.parked_media.stop()
        attached_client = False
        if self.destination_call_id:
            leg = session.legs.get(self.destination_call_id) if session is not None else None
            owns_client = bool(leg is not None and leg.dialog is self.client and leg.closer is not None)
            if registry.bridge_link_for(call_id) == self.destination_call_id:
                registry.forget_bridge_link(call_id)
            closed_leg = await registry.close_leg(
                call_id,
                self.destination_call_id,
                reason=reason,
            )
            # A projected fork leg may observe the client without owning it.
            attached_client = owns_client and closed_leg
        if self.claimed_endpoint_id and session is not None and session.live:
            registry.release_endpoint_claim(call_id, self.claimed_endpoint_id)
            if session.metadata.get("dest_endpoint_id") == self.claimed_endpoint_id:
                session.update_metadata(dest_endpoint_id="", target_endpoint_id="")
        if self.reservation is not None and not self.borrowed_reservation:
            self.reservation.release()
        if self.outbound_leg is not None:
            from .outbound_attempts import async_discard_outbound_media
            await async_discard_outbound_media(self.outbound_leg)
        if self.client is not None and not attached_client:
            await async_cleanup_sip_runtime(
                client=self.client,
                terminate_client=True,
            )

    async def _answer_browser(self):
        registry = self.registry
        session = self.source.session
        call_id = self.source.call_id
        destination = self.plan.destination
        application = self.source.application
        local_source = self.source.local
        if self.pickup_claim is not None:
            validate_resolved_pickup(
                self.registry,
                call_id,
                self.plan.browser_endpoint.endpoint_id,
                self.pickup_claim,
            )
        endpoint = self.plan.browser_endpoint
        if endpoint is None or not endpoint.supports_ha_client:
            raise RuntimeError("target Home Assistant phone disappeared")
        if endpoint.dnd:
            raise RuntimeError("target Home Assistant phone is in DND")
        if endpoint.active_call_id and endpoint.active_call_id != call_id:
            raise RuntimeError("target Home Assistant phone is busy")
        if endpoint.availability is EndpointAvailability.UNAVAILABLE:
            raise RuntimeError("target Home Assistant phone is disabled")
        if self.owned_sip_source is not None:
            from .browser_application_handoff import forward_application_to_browser

            await forward_application_to_browser(self.runtime, registry, session, self.invite,
                endpoint, None, timeout=self.plan.ring_timeout, owned_source=self.owned_sip_source)
            return TransferResult("connected", destination)
        if local_source is not None and local_source.outgoing and local_source.established:
            await local_source.forward_to_browser(self.runtime, endpoint, timeout=self.plan.ring_timeout)
            return TransferResult("connected", destination)
        if (
            application is not None
            and application.media is not None
        ):
            from .browser_application_handoff import forward_application_to_browser

            await forward_application_to_browser(
                self.runtime,
                registry,
                session,
                self.invite,
                endpoint,
                application,
                timeout=self.plan.ring_timeout,
                accepted_decision=(self.plan.decision.entry.metadata.get("accepted_browser_answer")
                    if self.local_answer_authorized(endpoint.endpoint_id)
                    and self.plan.decision.entry is not None else None),
            )
            return TransferResult("connected", destination)
        if local_source is not None and (
            local_source.outgoing or local_source.committed
        ):
            if application is not None:
                await application.release_media_for_forward()
            local_source.redirect_browser(endpoint.endpoint_id)
            await self.retire_application(pending_browser=True)
            return TransferResult("ringing", destination)
        session_id = registry.resolve_session_id(call_id)
        claims = registry.endpoint_claims_for(session_id)
        target_was_claimed = endpoint.endpoint_id in claims
        old_was_claimed = self.source.receiver_endpoint_id in claims
        target_claimed = False
        old_released = False
        try:
            registry.claim_endpoint(
                call_id,
                endpoint.endpoint_id,
                role="destination",
            )
            target_claimed = not target_was_claimed
            source_id = (
                str(session.metadata.get("source_endpoint_id") or "")
                if session is not None
                else ""
            )
            if self.source.receiver_endpoint_id != endpoint.endpoint_id and not (
                application is not None
                and self.source.receiver_endpoint_id == source_id
            ):
                old_released = (
                    registry.release_endpoint_claim(
                        call_id,
                        self.source.receiver_endpoint_id,
                    )
                    or old_was_claimed
                )
            # A parked receiver and its port lease remain owned until the
            # browser answer commits, including calls with audio only.
            if application is not None and self.parked_media is None:
                await application.release_media_for_forward()
            self.runtime.defer_invite_to_softphone(
                self.invite,
                route_kind=self.plan.decision.action.value,
                endpoint_id=endpoint.endpoint_id,
                endpoint_device_id=endpoint.device_id,
                callee=endpoint.name,
                sip_uri=self.plan.decision.sip_uri,
                last_sip_event="ROUTE_FORWARD",
            )
            await self.retire_application(pending_browser=True)
        except Exception:
            if target_claimed:
                registry.release_endpoint_claim(
                    call_id,
                    endpoint.endpoint_id,
                )
            if old_released and old_was_claimed:
                registry.claim_endpoint(
                    call_id,
                    self.source.receiver_endpoint_id,
                    role="destination",
                )
            raise
        return TransferResult("ringing", destination)

    async def _route_application(self):
        registry = self.registry
        hass = self.runtime.hass
        local_ip = self.runtime.local_ip
        session = self.source.session
        call_id = self.source.call_id
        decision = self.plan.decision
        application = self.source.application
        local_source = self.source.local
        invite = self.invite
        if decision.action is RouteAction.PARKING:
            from .parking import start_parking_application

            if decision.entry.metadata["parking_mode"] != "deposit":
                raise RuntimeError(
                    "Forward calls to a parking destination, not a pickup slot"
                )
            next_application = await start_parking_application(
                hass,
                session,
                invite,
                local_ip,
                slot=decision.entry.metadata["parking_slot"],
                parker=self.source.receiver_endpoint_id,
                previous=application,
            )
            if self.owned_sip_source is not None:
                await next_application.answer()
            return

        if decision.action is RouteAction.VOICEMAIL:
            from .voicemail import start_voicemail_application

            mailbox = endpoint_directory(hass).get(
                decision.entry.metadata["mailbox_endpoint_id"]
            )
            if mailbox is None:
                raise RuntimeError("The selected mailbox is no longer available")
            voicemail = await start_voicemail_application(
                hass,
                session,
                invite,
                mailbox,
                local_ip,
                previous=application,
                local_source=local_source,
            )
            await voicemail.answer()
            return TransferResult("connected", self.plan.destination)

        if decision.action is RouteAction.AUTOMATION:
            from .automation_call import (
                attach_automation_application,
                queue_automation_request,
            )

            current = registry.get_session(call_id)
            if current is None or decision.entry is None:
                raise RuntimeError("Automation route is no longer available")
            claimed = registry.transition(
                call_id,
                owner="automation",
                state=CallState.IN_CALL.value
                if source_dialog_is_answered(self.preanswered)
                else CallState.RINGING.value,
                callee=decision.entry.display_name,
                route_kind="automation",
                expected_owner=current.owner,
                expected_revision=current.revision,
            )
            if claimed is None:
                raise RuntimeError("Automation route ownership changed")
            if application is None or application.owner != "automation":
                next_application = attach_automation_application(
                    hass,
                    current,
                    invite,
                    decision.entry,
                    local_ip,
                    local_source=local_source,
                    previous=application,
                )
                if application is not None:
                    await application.close("forwarded")
                    name = (
                        "assist_application"
                        if application.owner == "assist"
                        else application.owner
                    )
                    registry.release_resource(
                        call_id, f"{name}:{call_id}", value=application
                    )
            else:
                # Transfer the existing media/application resource rather
                # than binding a second receiver to its RTP port.
                application.cancel_deadline()
                application.contact = decision.entry
                application.controller = ""
                next_application = application
            if self.owned_sip_source is not None:
                await next_application.answer()
            queue_automation_request(next_application)
            return

        if decision.action in {RouteAction.QUEUE, RouteAction.PAGING}:
            from .paging import start_paging_application
            from .queue_call import start_queue_application, transfer_queue_application

            if decision.entry is None:
                raise RuntimeError("The application destination disappeared")
            if (
                application is not None
                and application.owner == "queue"
                and decision.action is RouteAction.QUEUE
            ):
                await transfer_queue_application(
                    hass, session, invite, decision.entry, local_ip, application
                )
                await self.retire_application()
                return TransferResult("connected", self.plan.destination)
            if application is not None and application.owner == decision.action.value:
                raise RuntimeError("A call cannot re-enter the same application")
            factory = (
                start_queue_application
                if decision.action is RouteAction.QUEUE
                else start_paging_application
            )
            next_application = factory(
                hass,
                session,
                invite,
                decision.entry,
                local_ip,
                previous=application,
                local_source=local_source,
            )
            if self.owned_sip_source is not None:
                await next_application.answer()
            if application is not None:
                await application.close("forwarded")
                name = (
                    "assist_application"
                    if application.owner == "assist"
                    else application.owner
                )
                registry.release_resource(
                    call_id, f"{name}:{call_id}", value=application
                )
            return

    async def _route_assist(self):
        registry = self.registry
        call_id = self.source.call_id
        decision = self.plan.decision
        destination = self.plan.destination
        application = self.source.application
        local_source = self.source.local
        invite = self.invite
        if application is not None and application.owner == "parking":
            await application.stop_music()
        current = registry.sessions.get(registry.resolve_session_id(call_id))
        if current is not None:
            claimed_assist = registry.transition(
                call_id,
                state=CallState.IN_CALL.value
                if application and application.answered
                else CallState.CONNECTING.value,
                owner="assist",
                callee=destination,
                expected_revision=current.revision,
                expected_owner=current.owner,
            )
            if claimed_assist is None:
                raise RuntimeError("Assist route ownership changed")
        assist_invite = invite
        existing_media = None

        async def complete(reason):
            registry.request_termination(call_id, TerminationIntent(reason),
                generation=self.source.session.generation)

        from .media_connections import connect_existing_application, prepare_local_application
        prepared_connection = None
        if local_source is not None:
            prepared_connection = await prepare_local_application(local_source, complete)
            existing_media = prepared_connection.media
        else:
            existing_media = await connect_existing_application(self.runtime.hass,
                self.source.session, complete)
        if existing_media is not None:
            assist_invite = existing_media.invite
        try:
            media = await self.runtime.start_local_assist_bridge(
                assist_invite,
                reservation=self.reservation,
                roster_entries=self.plan.roster_entries,
                source="browser" if local_source is not None
                    else "trunk" if self.preanswered is not None else "sip",
                called_extension=str((decision.entry.extension if decision.entry is not None else "")
                    or destination),
                release_reservation_on_failure=self.preanswered is None,
                **({"existing_media": existing_media} if existing_media is not None else {}),
                **({"prepared_connection": prepared_connection}
                    if prepared_connection is not None else {}),
            )
        except BaseException:
            if prepared_connection is not None and not prepared_connection.prepared.committed:
                await prepared_connection.rollback()
            raise
        if prepared_connection is None:
            response_already_sent = source_dialog_is_answered(self.preanswered)
            answer = ""
            if not response_already_sent:
                from .media_connections import application_answer_sdp
                answer = application_answer_sdp(media, self.runtime.local_ip)
            registry.take_pending_invite(call_id)
            transferred_media = registry.take_media(call_id, provisional=True)
            release_video_media_reservation(transferred_media)
            answer_result = await self.commit_source_answer(answer, owner="assist",
                callee=destination, route_kind=decision.action.value,
                response_already_sent=response_already_sent)
            if not answer_result.committed:
                raise RuntimeError(answer_result.reason)
        if application is not None:
            await application.release_media_for_forward()
        await self.retire_application()
        if local_source is not None:
            local_source.connected(destination, decision.action.value)
        return

    def prepare_sip_target(self):
        registry = self.registry
        hass = self.runtime.hass
        session = self.source.session
        call_id = self.source.call_id
        decision = self.plan.decision
        invite = self.invite
        bridge_to_trunk = decision.action is RouteAction.TRUNK
        target = decision.target or self.plan.destination
        if bridge_to_trunk:
            selected_trunk_id = getattr(decision, "trunk_id", "")
            trunk_cfg = (
                _get_trunk_config(hass, trunk_id=selected_trunk_id)
                if selected_trunk_id
                else _get_trunk_config(hass)
            )
            from .trunk_selection import trunk_destination_uri
            uri_override = str(trunk_destination_uri(trunk_cfg, target))
        else:
            uri_override = str(decision.sip_uri or "")

        source_route_endpoint_id = str(
            ((session.metadata if session is not None else {}) or {}).get(
                "source_endpoint_id"
            )
            or ""
        ).strip()
        target_route_endpoint_id = str(
            ((decision.entry.metadata if decision.entry is not None else {}) or {}).get(
                "endpoint_id"
            )
            or ""
        ).strip()
        # Directory contacts/services have stable IDs too, but only a
        # real logical phone can own an EndpointRegistry claim.
        target_route_endpoint = endpoint_directory(hass).get(target_route_endpoint_id)
        target_route_endpoint_id = (
            target_route_endpoint.endpoint_id
            if target_route_endpoint is not None
            else ""
        )
        selected_trunk_id = getattr(decision, "trunk_id", "")
        trunk_cfg = (
            (
                _get_trunk_config(hass, trunk_id=selected_trunk_id)
                if selected_trunk_id
                else _get_trunk_config(hass)
            )
            if bridge_to_trunk
            else {}
        )
        direct_winner = self.runtime.prepare_outbound_leg(
            member=target,
            peers=self.plan.peers,
            roster_entries=self.plan.roster_entries,
            local_name=invite.caller or _ha_peer_name(hass),
            uri_override=uri_override,
            peer_user_agent_override=str(
                (
                    ((decision.entry.metadata or {}).get("user_agent"))
                    if decision.entry is not None
                    else ""
                )
                or ""
            ),
            invite=invite,
            port_reservation=self.reservation,
            roster_entry_override=decision.entry,
            policy=OutboundLegPolicy(
                local_uri_user=invite.routing_caller or _ha_peer_name(hass),
                auth_username=str(trunk_cfg.get(CONF_TRUNK_AUTH_USERNAME) or ""),
                username=str(trunk_cfg.get(CONF_TRUNK_USERNAME) or ""),
                password=str(trunk_cfg.get(CONF_TRUNK_PASSWORD) or ""),
                outbound_proxy=str(trunk_cfg.get(CONF_TRUNK_OUTBOUND_PROXY) or ""),
                reuse_registered_flow=not bridge_to_trunk,
                use_trunk_flow=bridge_to_trunk,
                trunk_id=selected_trunk_id if bridge_to_trunk else "",
                retained_source_media=self.retained_media,
            ),
        )
        if direct_winner is None:
            raise RuntimeError(
                f"destination {self.plan.destination} has no reachable SIP leg"
            )
        self.client = direct_winner.client
        self.destination_call_id = self.client.dialog_ids.call_id
        candidate_endpoint_id = direct_winner.endpoint_id or target_route_endpoint_id
        if candidate_endpoint_id and session is not None:
            if candidate_endpoint_id == source_route_endpoint_id:
                raise RuntimeError("A caller cannot be forwarded to its own phone")
            if any(
                resource.name.startswith("retired_destination:")
                and resource.value.endpoint_id == candidate_endpoint_id
                for resource in session.resources
            ):
                raise RuntimeError(
                    "The selected phone is still ending its previous call"
                )
            registry.claim_endpoint(call_id, candidate_endpoint_id, role="destination")
            self.claimed_endpoint_id = candidate_endpoint_id
            session.update_metadata(
                dest_endpoint_id=self.claimed_endpoint_id,
                target_endpoint_id=self.claimed_endpoint_id,
            )
        registry.add_leg(
            call_id,
            self.destination_call_id,
            role="callee",
            state=CallState.CALLING.value,
        )
        registry.attach_sip_client(
            call_id,
            self.destination_call_id,
            self.client,
            role="callee",
            state=CallState.CALLING.value,
            trunk_id=selected_trunk_id if bridge_to_trunk else "",
        )
        if self.claimed_endpoint_id:
            registry.observe_leg(
                call_id,
                self.destination_call_id,
                role="callee",
                endpoint_id=self.claimed_endpoint_id,
                generation=session.generation,
            )
        if session is not None and bridge_to_trunk:
            session.update_metadata(outbound_trunk_id=selected_trunk_id)
        self.outbound_leg = direct_winner
        return (
            direct_winner,
            source_route_endpoint_id,
        )

    async def _validate_source_for_destination(self, candidate):
        """Destination legs allocate their own media; routing checks the source."""
        if self.owned_sip_source is not None:
            self.owned_sip_source.validate()
        if self.retained_media is not None:
            self.retained_media.validate(self.registry)
        if self.parked_media is not None and (
                self.parked_media.closed.is_set()
                or self.registry.resource_for(self.source.call_id, "relay") is not self.parked_media):
            raise RuntimeError("The source application changed before dialing")
        return True

    async def _invite_sip_target(self, direct_winner):
        destination = self.plan.destination
        session = self.source.session
        attempt_outcome = None

        def state_changed(state):
            if state != "remote_ringing":
                return
            self.registry.observe_leg(
                self.source.call_id, self.destination_call_id, role="callee",
                state=CallState.REMOTE_RINGING.value, generation=session.generation)
            ringing_session = self.registry.transition(
                self.source.call_id, state=CallState.REMOTE_RINGING.value,
                caller=self.invite.caller, callee=destination)
            if ringing_session is not None:
                ringing_session.metadata["bridge_dest_call_id"] = self.destination_call_id
                publish_bridge_projection(self.runtime.hass, ringing_session,
                    peer_name=destination,
                    direction="outgoing" if self.source.local is not None else "incoming",
                    route_source="automation", last_sip_event="SIP_RESPONSE")

        async def dial():
            nonlocal attempt_outcome
            attempt_outcome = await async_dial_outbound_leg(direct_winner,
                display_name=(self.plan.decision.entry.display_name
                    if self.plan.decision.entry is not None else destination),
                invite_timeout=SIP_TIMER_B if self.plan.decision.action is RouteAction.TRUNK else 8.0,
                ringing_timeout=self.plan.ring_timeout, on_state=state_changed)
            return attempt_outcome

        async def close(_mode):
            # The registered CallLeg remains the transport/port owner. Failed
            # route cleanup later releases only this operation's attachments.
            await self.registry.close_leg(self.source.call_id, self.destination_call_id,
                                          reason="route_replaced")

        candidate = DialCandidate(self.destination_call_id, dial, close,
                                  endpoint_id=direct_winner.endpoint_id)
        result = await DialForkController(session, (candidate,)).run(
            lambda _candidate, _outcome: not self.artifacts.trunk_closed
                and self.registry.sip_client_for(self.destination_call_id) is self.client)
        if self.artifacts.trunk_closed:
            self.artifacts.trunk_closed = False
            raise RuntimeError(TerminalReason.CANCELLED.value)
        if not result.outcome.answered:
            # A single destination keeps its attempt reason (notably
            # no_answer, used by phone fallback). Fork cancellation after an
            # answer still owns the outcome and must never become in_call.
            outcome = attempt_outcome if attempt_outcome is not None and not attempt_outcome.answered else result.outcome
            raise RuntimeError(outcome.reason or terminal_reason(
                outcome.disposition, TerminalReason.TRANSPORT_UNREACHABLE.value))
        return "in_call"

    async def _prepare_destination_media(self, direct_winner):
        from .media_connections import PreparedMediaConnection

        if self.source.local is not None:
            # The browser connection prepares and publishes its retained
            # source together with the answered destination in the core.
            return
        application = self.source.application
        source = self.owned_sip_source or self.parked_media or self.retained_media
        if source is not None:
            self.prepared_media = await PreparedMediaConnection.prepare_outbound(source, direct_winner)
        elif application is not None:
            await application.release_media_for_forward()

    async def commit_sip(
        self,
        direct_winner,
        source_route_endpoint_id,
        result,
    ):
        session = self.source.session
        decision = self.plan.decision
        destination = self.plan.destination
        application = self.source.application
        local_source = self.source.local
        invite = self.invite
        bridge_uri = direct_winner.uri
        response_already_sent = source_dialog_is_answered(self.preanswered)
        committed = await async_commit_outbound_bridge(
            self.runtime.hass,
            self.registry,
            BridgeCommitData(
                invite=invite,
                winner=direct_winner,
                local_ip=self.runtime.local_ip,
                source_allocation=self.reservation,
                local_endpoint_id=local_source.call.caller_endpoint_id
                if local_source is not None
                else "",
                source_client=application.source_client if application is not None
                else self.owned_sip_source.client if self.owned_sip_source is not None
                else self.retained_media.source_client if self.retained_media is not None else None,
                prepared_media=self.prepared_media,
                retained_media=self.retained_media,
            ),
            BridgeCommitPolicy(
                route_kind=decision.action.value,
                caller=invite.caller,
                callee=destination,
                connected_party=destination,
                source_role="trunk" if invite.received_via_trunk else "caller",
                source_state=(
                    CallState.IN_CALL.value
                    if response_already_sent
                    else CallState.CONNECTING.value
                ),
                bridge_state=(
                    CallState.REMOTE_RINGING.value
                    if result == "ringing"
                    else CallState.CONNECTING.value
                ),
                dest_state=result,
                response_already_sent=response_already_sent,
                local_source=local_source is not None,
                endpoint_id=local_source.call.caller_endpoint_id
                if local_source is not None
                else "",
                source_endpoint_id=local_source.call.caller_endpoint_id
                if local_source is not None
                else self.owned_sip_source.peer_endpoint_id if self.owned_sip_source is not None
                else source_route_endpoint_id,
                dest_endpoint_id=self.claimed_endpoint_id,
                media_client_id=local_source.call.caller_media_owner_id
                if local_source is not None
                else "",
                expected_generation=session.generation if session is not None else None,
            ),
        )
        if committed is None:
            raise RuntimeError(TerminalReason.CANCELLED.value)
        if self.parked_media is not None:
            await application.release_media_for_forward()
        await self.retire_application()
        if local_source is not None:
            local_source.connected(destination, decision.action.value)
        if session is not None:
            publish_bridge_projection(
                self.runtime.hass,
                session,
                peer_name=destination,
                direction="outgoing" if local_source is not None else "incoming",
                route_source="automation",
                answered_by=destination,
                sip_status_code=200,
                last_sip_event="SIP_RESPONSE",
                route_kind=decision.action.value,
                sip_uri=str(bridge_uri),
                **committed.media_projection,
            )

    async def forward_sip(self):
        winner, source_id = self.prepare_sip_target()
        if await self._validate_source_for_destination(winner) is False:
            raise RuntimeError("The destination cannot retain the existing video")
        result = await self._invite_sip_target(winner)
        await self._prepare_destination_media(winner)
        await self.commit_sip(winner, source_id, result)
        return TransferResult(
            "connected"
            if self.source.session is not None and self.source.session.live
            else "ended",
            self.plan.destination,
        )

    async def _dispatch(self):
        _registry = self.registry
        decision = self.plan.decision
        application = self.source.application
        from .media_connections import CallMediaSource
        source = CallMediaSource.capture(self.runtime.hass, self.source.session, self.invite,
            application=application, owned=self.owned_sip_source)
        self.parked_media, self.retained_media = source.application, source.retained
        self.preanswered, self.invite = source.preanswered, source.invite
        if decision.action is RouteAction.ANSWER_HA:
            return await self._answer_browser()
        if decision.action in {
            RouteAction.PARKING,
            RouteAction.VOICEMAIL,
            RouteAction.AUTOMATION,
            RouteAction.QUEUE,
            RouteAction.PAGING,
        }:
            return await self._route_application()
        self.reservation, self.borrowed_reservation = source.reserve_destination(
            application=decision.action is RouteAction.ASSIST, local_source=self.source.local)
        if decision.action is RouteAction.GROUP:
            return await ForwardGroup(self).run()
        if decision.action is RouteAction.ASSIST:
            return await self._route_assist()
        return await self.forward_sip()

    async def run(self) -> TransferResult:
        session = self.source.session
        destination = self.plan.destination
        application = self.source.application
        try:
            result = await self._dispatch()
            if result is not None:
                if result.status == "connected" and session is not None and session.live:
                    return replace(result, committed=True, owner=session.owner,
                                   generation=session.generation, call_id=session.call_id)
                return result
            if session is None or not session.live:
                return TransferResult("ended", destination)
            if session.state in {"ringing", "remote_ringing", "connecting", "calling"}:
                return TransferResult("ringing", destination)
            return TransferResult("connected", destination, committed=True,
                                  owner=session.owner, generation=session.generation, call_id=session.call_id)
        except asyncio.CancelledError:
            await self.cleanup_failed_route(TerminalReason.CANCELLED.value)
            if self.source.local is not None and not self.source.local.committed and session.live:
                if await async_abort_route(self.abort, RouteAbortIntent(TerminalReason.CANCELLED.value, "resume")):
                    return TransferResult("failed_resumed", destination, "cancelled")
            if self.owned_sip_source is not None and not self.owned_sip_source.adopted and session.live:
                if await async_abort_route(self.abort, RouteAbortIntent(TerminalReason.CANCELLED.value, "resume")):
                    return TransferResult("failed_resumed", destination, "cancelled")
            resumable_media = self.parked_media or (
                application.media if application is not None else None
            )
            if (
                resumable_media is not None
                and session.live
                and self.registry.resource_for(self.source.call_id, "relay")
                is resumable_media
                and not resumable_media.closed.is_set()
            ):
                if await async_abort_route(
                    self.abort,
                    RouteAbortIntent(TerminalReason.CANCELLED.value, "resume"),
                ):
                    return TransferResult("failed_resumed", destination, "cancelled")
            raise
        except Exception as err:  # noqa: BLE001 - convert route failures to policy.
            _LOGGER.debug("Forward attempt failed call_id=%s destination=%s",
                          self.source.call_id, destination, exc_info=True)
            reason = (TerminalReason.NO_ANSWER.value if isinstance(err, TimeoutError) else
                      str(err).strip() or TerminalReason.TRANSPORT_UNREACHABLE.value)
            failure_sip_status = self.failure_sip_status or (
                self.client.last_sip_status_code
                if self.client is not None and 300 <= self.client.last_sip_status_code <= 699 else 0)
            sip_status = (
                failure_sip_status
                if self.plan.initial_selection
                and self.source.native_caller
                and not source_dialog_is_answered(self.preanswered)
                and failure_sip_status
                else 0
            )
            sip_reason = self.failure_sip_reason or (
                self.client.last_sip_reason
                if self.client is not None and sip_status else ""
            )
            failure_endpoint = failure_destination = None
            if self.plan.account is not None:
                from .phone_policy_runtime import phone_failure_destination
                from .fsm import sip_failure_response

                failure_endpoint = endpoint_directory(self.runtime.hass).get(self.plan.account.endpoint_id)
                if failure_endpoint is not None:
                    failure_destination = (failure_endpoint.policy.no_answer if reason in {TerminalReason.TIMEOUT.value, TerminalReason.NO_ANSWER.value}
                        else phone_failure_destination(failure_endpoint,
                            failure_sip_status or sip_failure_response(reason)[0]))
            if (
                self.plan.decision.action is RouteAction.FORWARD
                and self.client is not None
            ):
                from .phone_policy_runtime import phone_failure_destination

                metadata = self.plan.decision.entry.metadata if self.plan.decision.entry else {}
                failure_endpoint = endpoint_directory(self.runtime.hass).get(
                    str(metadata.get("endpoint_id") or "")
                )
                failure_destination = (failure_endpoint.policy.no_answer
                    if failure_endpoint is not None and reason == TerminalReason.NO_ANSWER.value
                    else phone_failure_destination(failure_endpoint, self.client.last_sip_status_code))
            await self.cleanup_failed_route(reason)
            if session is None or not session.live:
                return TransferResult("ended", destination, reason,
                    sip_status=failure_sip_status)
            if self.plan.decision.action is RouteAction.GROUP and self.plan.decision.entry is not None:
                fallback = str(self.plan.decision.entry.metadata.get("fallback_destination") or "")
                if fallback:
                    from .route_decisions import dispatch_route_fallback
                    continuation = dispatch_route_fallback(self.runtime.hass, session, fallback,
                        on_failure=self.plan.on_failure)
                    if continuation:
                        return TransferResult("rerouted", fallback, reason, continuation=continuation)
            if failure_destination is not None:
                from .phone_policy_runtime import dispatch_phone_failure

                restore_source = None
                if application is not None and application.media is not None:
                    retained_media = application.media
                    source_token = session.token

                    def source_owned():
                        return (session.owns(source_token)
                            and application.media is retained_media
                            and self.registry.resource_for(session.call_id, "relay") is retained_media
                            and any(resource.name == application.resource_name and resource.value is application
                                    for resource in session.resources))

                    async def restore_source():
                        if not source_owned() or session.owner != "router":
                            return False
                        try:
                            if retained_media.closed.is_set() or not await async_abort_route(
                                self.abort, RouteAbortIntent(reason, "resume")
                            ):
                                raise RuntimeError("The retained application could not be restored")
                            if not source_owned() or session.owner != application.owner:
                                return False
                            if retained_media.closed.is_set():
                                raise RuntimeError("The retained application media ended during restore")
                            return True
                        except BaseException:
                            if source_owned() and session.owner in {"router", application.owner}:
                                self.registry.request_termination(session.call_id,
                                    TerminationIntent("route_failed"), generation=source_token.generation)
                            raise

                continuation = dispatch_phone_failure(
                    self.runtime.hass, session, failure_endpoint, failure_destination,
                    on_failure=self.plan.on_failure, failed_forward=asyncio.current_task(),
                    restore_source=restore_source)
                if continuation:
                    # The same session owns the next route. Return without an
                    # await so finally releases this attempt's forward claim
                    # before the new route task starts.
                    return TransferResult("rerouted", destination, reason, continuation=continuation)
            resumed = await async_abort_route(
                self.abort,
                RouteAbortIntent(
                    reason,
                    "terminate"
                    if (self.owned_sip_source is not None and self.owned_sip_source.adopted)
                    or (self.source.local is not None
                    and self.source.local.committed
                    and application is None)
                    else self.plan.on_failure,
                    sip_status=sip_status,
                    sip_reason=sip_reason if sip_status else "",
                ),
            )
            trace_call(
                _LOGGER,
                self.source.call_id,
                "Forward to %s failed (%s); failure policy=%s, original call resumed=%s",
                destination,
                reason
                if reason in {value.value for value in TerminalReason}
                else type(err).__name__,
                self.plan.on_failure,
                resumed,
            )
            return TransferResult(
                "failed_resumed" if resumed else "ended", destination, reason,
                sip_status=failure_sip_status,
            )
        finally:
            self.artifacts.forward_claim = False
