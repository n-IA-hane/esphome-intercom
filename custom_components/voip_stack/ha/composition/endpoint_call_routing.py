# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose SIP call routing from the existing dialer, feature handlers and active PBX."""

from __future__ import annotations

from ...drivers.sip.admission import (
    ambiguous_trunk_source,
    delayed_offer_accepted,
    refuse_invite,
)

from ...core.media import negotiator as media_negotiator

from ...drivers.sip import calls as sip_calls


from dataclasses import dataclass, replace
from functools import partial
import logging
from typing import TYPE_CHECKING

from ..runtime.local_identity import home_phone_name
from .forward_runtime import ForwardRuntime
from .routing.call_forwarder import bind_forward_admission
from .conference_ringing import ConferenceRingRuntime, ring_configured_conference_members
from ..configuration.config import trunk_config
from ...drivers.sip.peer_capabilities import sip_target_rtp_audio_profile
from ..runtime.entry import call_runtime_artifacts as call_registry
from .routing.endpoint_routing import EndpointRouteResolver, is_ha_target, logical_endpoint_for_member
from ...pbx.call.phases import LegKind, LegPhase
from ...pbx.call.termination import TerminationInitiator
from ..sip.endpoint_termination import EndpointTerminationHandler
from ...pbx.call.observations import CallState
from ...pbx.call.causes import TerminalReason
from ..sip.invite_router import InviteRuntime, route_invite
from ..media.media_ports import reserve_delayed_offer_ports
from ...drivers.sip.delayed_offer import take_delayed_offer_ports
from ...core.media.update import MediaUpdateRefusal
from ...drivers.sip.media_update import incoming_media_result
from ..media.media_renegotiation import prepare_incoming_media_update
from ..runtime.entry import sip_endpoint_manager
from ...drivers.sip.sip_listener import SipInitialInvite, SipInvite, SipInviteResult, UasDelayedOfferPlan

if TYPE_CHECKING:
    from ...pbx.bridge.membership import MembershipChange
    from ...pbx.dial.forward_plan import ForwardAdmission
    from .routing.endpoint_dialing import EndpointDialer
    from ...pbx.runtime.registry import CallRegistry
    from ...pbx.plan.peer import Peer
    from ...pbx.plan.roster import RosterEntry
    from ..runtime.entry import VoipStackRuntime
    from ..sip.ingress import SipIngressPolicy

_LOGGER = logging.getLogger(__name__)


def inbound_route_decision(
    dialer: EndpointDialer, invite: SipInvite, peers: list[Peer], entries: list[RosterEntry],
    *, lookup_target: str | None = None,
):
    # At this point HA owns routing. Resolve the stable HA alias to the user's
    # current peer name before consulting the canonical dial plan.
    route_target = invite.routing_target if lookup_target is None else lookup_target
    target = (
        home_phone_name(dialer.hass) if is_ha_target(dialer.route_resolver.hass, route_target) else route_target
    )
    return EndpointRouteResolver(
        dialer.hass,
        dialer.local_ip,
        int(dialer.config["sip_port"]),
        source_endpoint_id=invite.identified_source_endpoint_id,
        trunk_id=invite.outbound_trunk_id,
        incoming_trunk=invite.received_via_trunk,
    ).route(target, entries)


@dataclass(frozen=True, slots=True, kw_only=True)
class EndpointCallRouting:
    """Listener callbacks borrow the active endpoint's feature dependencies."""

    ingress: SipIngressPolicy
    invite_runtime: InviteRuntime
    forwarding: ForwardAdmission[MembershipChange]
    calls: CallRegistry
    integration: VoipStackRuntime

    async def _admit_audio(self) -> None:
        from ...drivers.sip.sip_server_invite import AudioUnavailable
        engine = self.integration.media_streams.engine
        if engine is not None and not await engine.admit():
            raise AudioUnavailable

    async def on_invite(self, invite: SipInvite) -> SipInviteResult:
        await self._admit_audio()
        try:
            invite = self.ingress.classify(invite)
        except ValueError:
            return ambiguous_trunk_source()
        return await route_invite(self.invite_runtime, invite)

    async def on_offerless_invite(
        self,
        initial: SipInitialInvite,
    ) -> UasDelayedOfferPlan | None:
        """Prepare one offer, then continue through the canonical router."""

        await self._admit_audio()
        hass = self.invite_runtime.hass
        try:
            initial = self.ingress.classify(initial)
        except ValueError:
            return None
        registry = call_registry(hass)
        session = registry.upsert(
            initial.call_id,
            state=CallState.CONNECTING.value,
            owner="router",
            caller=initial.caller,
            callee=initial.target,
            ingress="trunk" if initial.received_via_trunk else "extension",
            origin="trunk" if initial.received_via_trunk else "extension",
        )
        sip_calls.remember_invite_identity(registry, initial.call_id, initial)
        # Signaling is admitted before a delayed offer acquires media. Keep
        # this exact participation for failure responses and the later ACK;
        # the negotiated route updates it through the ordinary SIP ingress.
        trunk = bool(initial.received_via_trunk or initial.trunk_id)
        registry.observe_leg(
            session.call_id,
            initial.call_id,
            kind=LegKind.TRUNK if trunk else LegKind.SIP,
            role="trunk" if trunk else "caller",
            endpoint_id=initial.identified_source_endpoint_id,
            sip_call_id=initial.call_id,
            state=CallState.CONNECTING,
            generation=session.generation,
        )
        try:
            ports = reserve_delayed_offer_ports(hass, registry, initial.call_id)
            if initial.inbound_media is not None:
                port = ports.ports[0]
                await initial.inbound_media.prepare("audio", ports.audio_socket(port),
                    ports.audio_socket(port + 1) if initial.audio_rtcp_min_interval > 0 else None)
        except (OSError, RuntimeError):
            await EndpointTerminationHandler(hass).terminate_reason(
                initial.call_id,
                TerminalReason.TRANSPORT_UNREACHABLE,
                TerminationInitiator.MEDIA,
            )
            return None
        try:
            profile = sip_target_rtp_audio_profile(
                initial.offer_contact, codec_policy=initial.codec_policy, trunk=trunk,
                compatibility=initial.audio_compatibility,
            )
            offer_sdp = media_negotiator.render_offer(
                profile.plan,
                self.invite_runtime.local_ip,
                self.invite_runtime.local_ip,
                ports.ports[0],
                audio_direction="sendrecv",
                audio_rtcp=initial.audio_rtcp_min_interval > 0,
                video_port=0,
                video_formats=(),
                video_direction="inactive",
                codec_policy=initial.codec_policy,
            )
        except ValueError:
            await EndpointTerminationHandler(hass).terminate_reason(
                initial.call_id,
                TerminalReason.MEDIA_INCOMPATIBLE,
                TerminationInitiator.MEDIA,
            )
            return None

        async def rollback() -> None:
            if not registry.is_generation_current(initial.call_id, session.generation):
                return
            await EndpointTerminationHandler(hass).terminate_reason(
                initial.call_id,
                TerminalReason.MEDIA_INCOMPATIBLE,
                TerminationInitiator.MEDIA,
            )

        async def accept_answer(invite: SipInvite) -> SipInviteResult:
            if not registry.is_generation_current(initial.call_id, session.generation):
                return refuse_invite(TerminalReason.CANCELLED)
            result = await self.on_invite(invite)
            if not result.defer_final:
                return result

            reservation = take_delayed_offer_ports(registry, invite.call_id)
            if reservation is None:
                # A deferred bridge or fork already transferred the advertised
                # pair into its asynchronous route owner. Its final answer is
                # now signaling-only on the source dialog.
                return delayed_offer_accepted(invite)
            registry.attach_media(
                invite.call_id,
                {
                    "invite": invite,
                    "final_response_sent": True,
                    "local_rtp_port": reservation.ports[0],
                    "local_video_rtp_port": 0,
                    "video_direction": "inactive",
                    "rtp_reservation": reservation,
                },
                provisional=True,
            )
            return delayed_offer_accepted(invite)

        return UasDelayedOfferPlan(offer_sdp, accept_answer, rollback, audio_plan=profile.plan)

    async def local_offer_admission(self, call_id):
        from ...drivers.sip.sip_local_media import admit_local_offer
        return await admit_local_offer(self.calls.get_session(self.calls.resolve_session_id(call_id)))

    async def on_media_update(
        self,
        previous: SipInvite,
        updated: SipInvite,
        method: str,
    ) -> SipInviteResult:
        hass = self.invite_runtime.hass
        registry = self.calls
        session = registry.get_session(registry.resolve_session_id(updated.call_id))
        token = session.token if session is not None else None
        wire_id = updated.call_id
        leg = session.legs.get(wire_id) if session is not None else None
        manager = sip_endpoint_manager(hass)
        key = manager.dialog_key(wire_id) if manager is not None else None
        result = await prepare_incoming_media_update(
            hass, self.invite_runtime.local_ip, previous, updated, method
        )
        if session is None or isinstance(result, MediaUpdateRefusal):
            return await incoming_media_result(result)
        prior_commit = result.commit_accepted

        def obsolete():
            if (manager is None or key is None or not session.live
                    or registry.get_session(token.call_id, generation=token.generation) is not session):
                return False
            if sip_endpoint_manager(hass) is not manager or manager.dialog_key(wire_id) != key:
                return True
            if leg is None:
                return False
            owner = registry.get_session(registry.resolve_session_id(wire_id))
            current = owner.legs.get(wire_id) if owner is not None and owner.live else None
            closing = {LegPhase.CLOSING, LegPhase.CLOSED}
            # A retained wire leg still owes the SDP it accepted, even after
            # a relay replacement or transfer to another logical owner.
            if current is not None and current is not leg and current.phase not in closing:
                return False
            return leg.phase in closing or (session.legs.get(wire_id) is not leg and current is None)

        def commit_accepted(actual):
            from ...core.sip_dialog import AcceptedMediaSuperseded
            from ...pbx.call.session import SessionHandoff

            current_manager = sip_endpoint_manager(hass)
            if (registry.get_session(session.call_id, generation=session.generation) is not session
                    or not session.live or manager is None or current_manager is not manager
                    or registry.resolve_session_id(actual.call_id) != session.call_id
                    or manager.invite_for_call(actual.call_id) is not actual):
                raise AcceptedMediaSuperseded("The accepted incoming dialog owner changed")
            with SessionHandoff(registry, session):
                prior_commit(actual)

        return await incoming_media_result(replace(result, commit_accepted=commit_accepted), obsolete=obsolete)

    async def on_refer(self, call_id, target, *, source_client=None) -> int:
        from ..sip.transfer import async_transfer_target

        result = await async_transfer_target(
            self.integration, call_id, target, source_client=source_client
        )
        if result.status:
            return result.status
        return 503 if result.state == "call_not_found" else 500


def compose_call_routing(
    *,
    dialer: EndpointDialer,
    ingress: SipIngressPolicy,
    calls: CallRegistry,
    integration: VoipStackRuntime,
) -> EndpointCallRouting:
    """Wire stable handler dependencies once before publishing the listeners."""
    from ..automation.automation_routing import has_native_route_window
    from ..automation.inbound import request_route_override
    from .parking import get_parking_lot
    from ..runtime.participants import application_driver
    from ..directory.peer_snapshot import async_build_peer_snapshot

    hass = dialer.hass
    config = dialer.config
    local_ip = dialer.local_ip
    resolver = dialer.route_resolver
    from .application_composition import compose_plan
    async def launch_dial(execution, request):
        from ..directory.directory_runtime import roster_from_peers
        from ..directory.entries import registered_roster_entries
        from ...pbx.plan.plan import RouteLaunch
        from .routing.forward_operation import execute_resolved_route

        session = request.session
        driver = request.source_driver or application_driver(hass, session, request.source,
            local_source=request.participant)
        operation = session.executor.admit("plan-dial", scope="plan", replace=True)

        async def run():
            try:
                peers = await async_build_peer_snapshot(hass)
                operation.require_current()
                entries = roster_from_peers(hass, peers, registered_roster_entries(hass))
                return await execute_resolved_route(route_runtime, session,
                    execution.step.decision, peers, entries, source_driver=driver,
                    selection=execution.selection)
            except BaseException:
                if operation.current:
                    from ...pbx.call.termination import TerminationIntent
                    session.state_runtime.request_termination(session.call_id,
                        TerminationIntent(TerminalReason.ROUTE_FAILED), generation=session.generation)
                raise
            finally:
                operation.finish()

        task = operation.spawn(run(), name="dial")
        return RouteLaunch(session, task)

    ring_members = partial(
        ring_configured_conference_members,
        ConferenceRingRuntime(
            hass=hass,
            config=config,
            local_ip=local_ip,
            browser_legs_for_member=dialer.browser_legs_for_member,
            prepare_outbound_leg=dialer.prepare_outbound_leg,
            logical_endpoint_for_member=partial(logical_endpoint_for_member, resolver.hass),
        ),
        build_peer_snapshot=async_build_peer_snapshot,
    )
    plan = compose_plan(hass, resolver, local_ip, dial=launch_dial, ring_members=ring_members)
    integration.plan = plan
    route_runtime = ForwardRuntime(
            hass=hass,
            config=config,
            local_ip=local_ip,
            route_resolver=resolver,
            plan=plan,
            browser_legs_for_member=dialer.browser_legs_for_member,
            prepare_outbound_leg=dialer.prepare_outbound_leg,
        )
    admission = bind_forward_admission(route_runtime, calls)
    from .phone_callback import AccountCallback

    integration.phone_callback = AccountCallback(integration, dialer, admission).originate
    from custom_components.voip_stack.ha.composition.pickup import PickupRoute

    integration.pickup_route = PickupRoute(admission)
    from custom_components.voip_stack.ha.composition.parking import ParkingReturnRoute

    integration.parking_route = ParkingReturnRoute(admission, integration.endpoints.resolve)
    from .queue.route import QueueRoute

    integration.queue_route = QueueRoute(admission)
    from .application_route import ApplicationRoute

    from .automation_application import AutomationRouting
    integration.automation_commands = AutomationRouting(integration, resolver, dialer)

    integration.application_route = ApplicationRoute(admission)
    from .transfer import BlindTransferRoute

    integration.blind_transfer_route = BlindTransferRoute(admission)
    invite = InviteRuntime(
        plan=plan,
        hass=hass,
        config=config,
        local_ip=local_ip,
        registrar=ingress.registrar,
        get_trunk_config=trunk_config,
        is_trunk_invite=ingress.is_trunk,
        is_ha_target=partial(is_ha_target, resolver.hass),
        ha_router_decision=resolver.route,
        inbound_route_decision=partial(inbound_route_decision, dialer),
        native_route_window=has_native_route_window,
        request_route_override=request_route_override,
        trunk_router=lambda endpoint_id, trunk_id: replace(resolver, source_endpoint_id=endpoint_id,
            trunk_id=trunk_id, incoming_trunk=False).route,
        parking_lot=partial(get_parking_lot, hass),
        application_source=lambda session, source: application_driver(hass, session, source,
            selected_leg_id=source.call_id),
        build_peer_snapshot=async_build_peer_snapshot,
    )
    return EndpointCallRouting(
        ingress=ingress,
        invite_runtime=invite,
        forwarding=admission,
        calls=calls,
        integration=integration,
    )
