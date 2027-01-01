# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Originate an audio call for a normal Home Assistant automation."""

from __future__ import annotations

from ...pbx.call.pending_route import PendingRoute
from ...pbx.call.route_selection import DestinationSelection, RouteChoice

from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.plan import PlanStep, StepKind
from ..sip.trunk_access import admit_selection, call_external_call_denied, is_any_trunk_uri
from ..automation.routing_automation import (
    admit_outgoing_route_choice, prepare_outgoing_route_request, request_route_window,
)

from ...drivers.sip import calls as sip_calls

from ...pbx.call.causes import TerminalReason
from ...pbx.plan.targets import route_rejection_cause
from ..runtime.errors import service_error


import asyncio
from dataclasses import replace

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.activity import CallActivityKind
from ..web.authorization import async_require_service_admin
from .automation_result import DestinationFailure, answered_result
from ..automation.automation_context import current_execution
from ..automation.phone_policy_runtime import dispatch_phone_failure
from ...pbx.dial.dial_fork import DialCandidate, DialDisposition, DialForkController, DialOutcome
from .routing.endpoint_dialing import OutboundLegPolicy
from .routing.endpoint_routing import logical_endpoint_for_member
from ...drivers.sip.listener_address import is_local_listener_uri
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.account.endpoint_registry import EndpointBusyError
from ...pbx.call.session import CleanupStage
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.observations import CallState
from ..media.media_connections import create_outbound_application_media
from ...drivers.sip.dialog_observations import confirmed_outgoing_dialog
from ...drivers.sip.outbound_attempts import async_close_outbound_leg
from ...drivers.sip.outbound_dial import async_dial_outbound_leg
from ...pbx.plan.pbx_routing import roster_entry_for_target
from ...pbx.plan.failure_policy import phone_failure_for_cause
from ..directory.application_targets import application_call_routes, async_prepare_application_calls
from ...pbx.plan.ringing_policy import resolve_ringing_timeout
from ...drivers.sip.trunk_identity import is_trunk_uri
from ..sip.trunk_selection import trunk_destination_uri
from ...pbx.dial.route_abort import RouteAbortContext, RouteAbortIntent, async_abort_route


async def _bind_outgoing_application_media(registry, session, application, client, media):
    """Install one admitted SIP output under the existing application owner."""
    call_id = session.call_id
    registry.attach_relay(call_id, media)
    application.media = media
    media.bind_application(application)
    from ...pbx.call.application_receipt import ApplicationCommitReceipt
    application.commit_receipt = ApplicationCommitReceipt.capture(session, application, media=media)
    participant = sip_calls.client_leg_for(registry, client, call_id=call_id)
    if participant is None or participant.driver is None:
        raise ServiceValidationError("The outgoing participation has ended")
    participant.driver.ensure_watcher()
    application.require_current()
    # Teardown must cancel preparation before closing its media/ports.
    # Otherwise a remote BYE can leave start() waiting outside the owner.
    await session.create_task(media.start(), name="automation-media-start")
    application.require_current()
    if confirmed_outgoing_dialog(registry, session, client, participant=participant) is None:
        raise ServiceValidationError("The destination ended before audio became ready")
    application.answered = True
    return participant


async def _failed_account_route(hass, runtime, session, account, cause):
    """Offer the account's rule once, after its last client has failed."""
    failure = phone_failure_for_cause(account, cause)
    if failure is None or not session.live or session.artifacts.pending_route is not None:
        return None
    # Claiming and releasing contacts replaces the immutable account snapshot.
    # Keep the ringing rule and verify the current account before using it.
    current = runtime.endpoints.get(account.endpoint_id)
    if current is None or current.policy != account.policy:
        return None
    registry = session.state_runtime
    decision = hass.loop.create_future()
    window = PendingRoute(future=decision, outgoing_automation=True)
    window.publish(registry, session.call_id)
    try:
        continuation = dispatch_phone_failure(hass, session, current, failure)
        if continuation is not None:
            registry.record_route(session.call_id, action="attempt", source="phone",
                                  destination=account.name, reason=cause)
            await asyncio.shield(continuation)
        if decision.done() and not decision.cancelled():
            choice = RouteChoice.from_payload(decision.result())
            if choice.action == "forward":
                return choice
        return None
    finally:
        window.withdraw()


async def _dial_attempt(hass, registry, session, attempt, destination, timeout, *,
                        answer_mode="", audio_direction="sendrecv"):
    """Arbitrate an outgoing leg and route decisions with the existing fork."""
    client = attempt.client
    control = session.control
    participant = sip_calls.client_leg_for(registry, client, call_id=session.call_id)
    if participant is None:
        raise ServiceValidationError("The outgoing participation has ended")
    decision = hass.loop.create_future()
    route_window = PendingRoute(future=decision, outgoing_automation=True)
    if not answer_mode:
        route_window.publish(registry, session.call_id)

    async def dial():
        try:
            def state_changed(state):
                if state != "remote_ringing" or decision.done():
                    return
                if session.control is control:
                    registry.transition(session.call_id, state=CallState.REMOTE_RINGING.value,
                                        expected_generation=session.generation)
                else:
                    registry.observe_leg(session.call_id, participant, role="callee",
                        state="remote_ringing", generation=session.generation)

            # EndpointDialer already bound the pair. STUN borrows it from the
            # reservation until the accepted dialog promotes those exact sockets.
            outcome = await async_dial_outbound_leg(attempt,
                display_name=destination, ringing_timeout=timeout,
                deadline_from_invite=bool(answer_mode), answer_mode=answer_mode,
                audio_direction=audio_direction, on_state=state_changed)
            if outcome.answered and session.control is control and not decision.done():
                registry.transition(session.call_id, state=CallState.IN_CALL.value,
                                    expected_generation=session.generation)
            if not outcome.answered and not decision.done():
                decision.set_result({"action": "failed"})
            return outcome
        except Exception:
            # A local setup/media failure ends this attempt before a SIP
            # result exists. Release its route-control waiter as well.
            if not decision.done():
                decision.set_result({"action": "failed"})
            raise

    async def reroute():
        route = RouteChoice.from_payload(await decision)
        return DialOutcome(DialDisposition.REROUTE if route.action == "forward"
                           else DialDisposition.UNAVAILABLE)

    async def close(_mode):
        await registry.close_leg(session.call_id, participant, reason="route_replaced")
        attempt.ports.release()

    async def close_control(_mode):
        return None

    # Auto-answer callers already own the admission deadline.
    if answer_mode:
        return await dial(), None
    fork = DialForkController(session, (
        DialCandidate(client.dialog_ids.call_id, dial, close, endpoint_id=attempt.endpoint_id),
        DialCandidate("route-control", reroute, close_control, control=True),
    ), overall_timeout=float("inf"))
    try:
        result = await fork.run(lambda _candidate, _outcome: session.live and session.control is control)
        route = (RouteChoice.from_payload(decision.result())
                 if result.outcome.disposition is DialDisposition.REROUTE else None)
        return result.outcome, route
    finally:
        if (registry.get_session(session.call_id, generation=session.generation) is session
                and session.artifacts.pending_route is route_window):
            route_window.withdraw()


def _attach_origin(hass, session, source, local_ip, controller, idle_timeout):
    from .automation_mailbox import OutgoingAnnouncement

    registry, call_id = session.state_runtime, session.call_id
    application = OutgoingAnnouncement(
        hass, session, None, source, local_ip,
        controller=controller, outgoing=True,
    )
    registry.own_resource(
        call_id, f'automation:{call_id}', application, application.close,
        stage=CleanupStage.MEDIA, generation=session.generation,
    )
    session.control.bind_application(application)
    from ...pbx.call.application_receipt import ApplicationCommitReceipt
    application.commit_receipt = ApplicationCommitReceipt.capture(session, application)
    from ..automation.automation_call import bind_automation_policy
    bind_automation_policy(application, idle_timeout)
    return application


async def _async_originate_application_call(
    call: ServiceCall, *, source=None, answer_mode="", audio_direction="sendrecv", on_preliminary, routes, preparation=None,
) -> dict:
    """Share the existing application originate owner with server-side paging."""
    await async_require_service_admin(call.hass, call)
    if call.data.get("device_id"):
        raise ServiceValidationError("Choose either a calling phone or an Automation contact")
    if call.data.get("send_video"):
        raise ServiceValidationError("Outgoing automation calls support audio only")
    if current_execution.get() is not None:
        raise ServiceValidationError("Start outgoing automation calls from a normal Home Assistant automation")
    hass = call.hass
    runtime = routes.require_current(hass)
    registry = call_registry(hass)
    preparation = preparation or await async_prepare_application_calls(hass)
    routes.require_current(hass)
    peers, entries = application_call_routes(hass, preparation)
    supplied_source = source is not None
    source = source or roster_entry_for_target(str(call.data['source_automation']), entries)
    if source is None or not source.enabled or (not supplied_source and (source.service is None or source.service.kind is not DirectoryService.AUTOMATION)):
        raise ServiceValidationError("Select an enabled Automation contact as the calling identity")
    idle_timeout = source.require_application_timeout()
    destination = str(call.data['destination']).strip()
    from ...pbx.plan.targets import resolve_phone_target
    from ...pbx.plan.routing import RouteAction, RouteReason
    from ..sip.linked_number import linked_number_resolver
    from ..sip.trunk_selection import select_call_trunk

    requested_trunk = str(call.data.get("trunk_id") or "")
    trunk_selection = select_call_trunk(hass, requested=requested_trunk)
    # Only an explicitly chosen line takes precedence over an account's own
    # mobile preference. The PBX default is the last fallback in both cases.
    inherited_trunk = trunk_selection.identity if requested_trunk else ""

    def resolve_route(target, roster):
        routes.require_current(hass)
        return replace(routes.resolver, source_endpoint_id="", trunk_id=trunk_selection.identity, incoming_trunk=False).route(target, roster)

    def resolve_target(decision, line, call_id, *, apply_policy):
        resolution = resolve_phone_target(
            linked_number_resolver=linked_number_resolver(hass, line), decision=decision,
            endpoint_registry=runtime.endpoints, roster_entries=entries,
            route_resolver=resolve_route, call_id=call_id, apply_policy=apply_policy,
        )
        if failure := resolution.failure:
            raise DestinationFailure(f"Phone routing failed: {failure.detail}", failure.cause)
        return resolution

    initial_route = resolve_route(destination, entries)
    routing_call_id = None
    explicit_route = False
    from ...pbx.plan.directory_aliases import directory_account_username
    identity = prepare_outgoing_route_request(hass, initial_route,
        destination=destination, caller_name=source.display_name,
        source_account_username=directory_account_username(source), source_extension=source.extension,
        fallback_number=source.id, trunk_id=trunk_selection.identity)
    if identity is not None:
        routing_session = registry.upsert(identity.call_id, state=CallState.CONNECTING.value, owner="router",
            caller=source.display_name, callee=initial_route.target or destination, route_kind=initial_route.action.value,
            caller_number=identity.caller_number, caller_name=identity.caller_name,
            source_automation=source.id, direction="outgoing", ingress="extension",
            outbound_trunk_id=trunk_selection.identity)
        on_preliminary(routing_session)
        registry.bind_controller(routing_session.call_id, context=call.context)
        override = await request_route_window(hass, routing_session, invite=identity, decision=initial_route)
        if override.action in {"decline", "busy", "cancel"}:
            cause = {"decline": TerminalReason.DECLINED, "busy": TerminalReason.BUSY,
                     "cancel": TerminalReason.CANCELLED}[override.action]
            raise DestinationFailure("The routing automation declined this call", cause)
        if override.trunk_id:
            trunk_selection = select_call_trunk(hass, requested=override.trunk_id)
            inherited_trunk = trunk_selection.identity
        if override.action in {"forward", "bridge"} and override.destination:
            destination = override.destination
            explicit_route = True
        peers, entries = application_call_routes(hass, preparation)
        initial_route = admit_outgoing_route_choice(hass, resolve_route(destination, entries), override)
        routing_call_id = routing_session.call_id
    resolved = resolve_target(initial_route, inherited_trunk, routing_call_id or "", apply_policy=not explicit_route)
    if resolved.decision != initial_route:
        destination = resolved.decision.target
    local_ip = preparation.local_ip
    resolver = replace(routes.resolver, local_ip=local_ip, sip_port=int(runtime.transport_config["sip_port"]),
        source_endpoint_id="", trunk_id="", incoming_trunk=False)
    dialer = replace(routes.dialer, local_ip=local_ip, config=runtime.transport_config, route_resolver=resolver)

    def application_destination(target, resolution):
        if answer_mode:
            return False
        decision = resolution.decision
        step = PlanStep.from_decision(decision)
        if step.kind is StepKind.APPLICATION and decision.action is not RouteAction.VOICEMAIL:
            raise ServiceValidationError("Choose a phone, ring group or voicemail deposit for an announcement")
        return bool(decision.action in {RouteAction.GROUP, RouteAction.VOICEMAIL}
                or (step.kind is StepKind.DIAL and decision.action is not RouteAction.TRUNK
                    and dialer.browser_legs_for_member(target, peers, entries)))

    def complete_announcement(application, participant=None):
        application.require_current()
        application.arm_deadline()
        if application.source_driver is not None:
            participant = application.source_driver.leg
        return answered_result(call, application.session, runtime, participant)

    def owns_ringing(attempt):
        return bool(answer_mode or attempt is None or not attempt.endpoint_id
                    or (attempt.selection is not None and not attempt.selection.follow_account_forwarding))

    def prepare(target, resolution, *, session=None):
        from ...pbx.dial.preflight import endpoint_preflight_disposition

        route = resolution.decision
        source_id = session.call_id if session is not None else routing_call_id or ""
        linked = route.selection is not None and route.selection.number_kind
        # A linked number already has a verified value and line. A matching
        # directory alias must not claim the call or receive its announcement.
        targets, roster = ([], []) if linked else (peers, entries)
        endpoint = resolution.endpoint or logical_endpoint_for_member(resolver.hass, target, targets, roster)
        disposition = endpoint_preflight_disposition(endpoint, call_id=source_id)
        if disposition is not None:
            purpose = "paging" if answer_mode else "automation"
            cause = DialOutcome(disposition).terminal_reason
            raise DestinationFailure(f"The {purpose} destination is {disposition.value}", cause)
        browser_legs = dialer.browser_legs_for_member(target, targets, roster)
        if browser_legs:
            browser_leg = browser_legs[0]
            from ..directory.account_dialing import account_uses_ha_only

            endpoint = runtime.endpoints.get(browser_leg.endpoint_id)
            if endpoint is None or account_uses_ha_only(hass, endpoint):
                raise ServiceValidationError("Outgoing automation calls currently require a SIP or ESPHome destination")
        use_trunk = route.action is RouteAction.TRUNK
        selected = select_call_trunk(hass, inherited=route.trunk_id) if use_trunk and route.trunk_id else trunk_selection
        if route.reason is RouteReason.TRUNK_UNAVAILABLE or (use_trunk and not selected.available):
            if call.data.get("return_result") and selected.identity:
                raise DestinationFailure("The selected SIP trunk is unavailable", TerminalReason.UNAVAILABLE)
            raise selected.unavailable_error()
        cfg = selected.config
        if use_trunk:
            uri = trunk_destination_uri(cfg, route.target or target)
        else:
            uri, _, _ = dialer.sip_uri_for_member(target, targets, roster)
        if uri is None and target.lower().startswith(('sip:', 'sips:')):
            from ...core.sip import parse_sip_uri
            uri = parse_sip_uri(target)
        if uri is None and route_rejection_cause(route) is TerminalReason.AMBIGUOUS_DESTINATION:
            raise service_error(f"{target} matches more than one number", "destination_ambiguous", destination=target)
        if uri is None or is_local_listener_uri(uri, local_ip=resolver.local_ip, sip_port=resolver.sip_port):
            raise ServiceValidationError("Select a reachable SIP account, ESPHome phone or direct SIP address")
        if not use_trunk and is_trunk_uri(uri, cfg):
            raise ServiceValidationError("Select an external phonebook number to use the configured trunk")
        if (call_external_call_denied(runtime, source_id, *resolution.forwarded_endpoint_ids, number=uri.user)
                and (use_trunk or is_any_trunk_uri(runtime, str(uri)))):
            raise DestinationFailure("External calls are disabled for this phone", TerminalReason.FORBIDDEN)
        candidate = dialer.prepare_outbound_leg(
            member=target, peers=targets, roster_entries=roster,
            local_name=source.display_name, local_rtp_port_index=0,
            uri_override=str(uri),
            policy=OutboundLegPolicy(
                call_id=source_id if session is None else "",
                local_uri_user=source.sip_address.from_user(trunk=use_trunk),
                username=cfg.get("trunk_username", "") if use_trunk else "",
                auth_username=cfg.get("trunk_auth_username", "") if use_trunk else "",
                password=cfg.get("trunk_password", "") if use_trunk else "",
                outbound_proxy=cfg.get("trunk_outbound_proxy", "") if use_trunk else "",
                use_trunk_flow=use_trunk,
                reuse_registered_flow=not use_trunk, allow_video=False,
                trunk_id=selected.identity if use_trunk else "",
            ),
        )
        if candidate is None:
            raise ServiceValidationError("The destination cannot receive an outgoing automation call")
        return candidate

    if application_destination(destination, resolved):
        from ...core.sip import make_call_id

        attempt = None
        call_id = routing_call_id or make_call_id("ha")
    else:
        try:
            attempt = prepare(destination, resolved)
            attempt.selection = resolved.decision.selection or initial_route.selection
        except OSError as error:
            raise ServiceValidationError("The destination RTP port is unavailable") from error
        call_id = attempt.client.dialog_ids.call_id

    def attach_leg(candidate):
        candidate_id = candidate.client.dialog_ids.call_id
        registry.own_resource(
            call_id, f'automation_ports:{candidate_id}', candidate.ports,
            lambda _reason, ports=candidate.ports: ports.release(), stage=CleanupStage.RESERVATION,
            generation=session.generation,
        )
        sip_calls.attach_sip_client(registry, call_id, candidate_id, candidate.client,
            role='callee', state=CallState.CALLING.value, endpoint_id=candidate.endpoint_id,
            trunk_id=candidate.trunk_id, selection=candidate.selection)

    session = None
    try:
        session = registry.upsert(
            call_id, state=CallState.CALLING.value if attempt else CallState.RINGING.value, owner='automation',
            caller=source.display_name, route_kind='automation',
            callee=DestinationSelection.shown_target(attempt.selection if attempt else None, destination),
            origin='automation', source_automation=source.id, direction="outgoing", ingress="extension",
            caller_name=source.display_name, caller_number=source.extension,
            dest_endpoint_id=attempt.endpoint_id if attempt else "",
            policy_endpoint_ids=resolved.forwarded_endpoint_ids,
            outbound_trunk_id=attempt.trunk_id if attempt and attempt.trunk_id else inherited_trunk,
            route_ringing_timeout=(initial_route.ringing_timeout
                if initial_route.ringing_timeout is not None else call.data.get("answer_timeout")),
            application_ringing_owned=owns_ringing(attempt),
        )
        on_preliminary(session)
        if attempt is not None:
            attach_leg(attempt)
            if attempt.endpoint_id:
                registry.claim_endpoint(call_id, attempt.endpoint_id, role='destination')
        application = _attach_origin(hass, session, source, local_ip, call.context.id, idle_timeout)

        async def install_attempt(target, line, destination_selection=None):
            nonlocal attempt, destination, resolved, trunk_selection, peers, entries
            application.require_current()
            control = session.control
            if registry.resource_for(call_id, "automation") is not application:
                raise ServiceValidationError("The outgoing call changed application")
            trunk_selection = select_call_trunk(hass, requested=line)
            peers, entries = application_call_routes(hass, preparation)
            if destination_selection is not None and destination_selection.number_kind:
                from ...pbx.plan.router import explicit_trunk_route
                decision = explicit_trunk_route(target, [], trunk_selection.identity, trunk_ready=trunk_selection.available)
            else:
                decision = resolve_route(target, entries)
            if destination_selection is not None:
                decision = admit_selection(hass, destination_selection.require_destination(target), decision)
            rerouted = resolve_target(decision, line, call_id,
                apply_policy=destination_selection is None or destination_selection.follow_account_forwarding)
            target = rerouted.decision.target or target
            session.set_routing(permissions=replace(session.routing_permissions,
                endpoint_ids=tuple(dict.fromkeys((
                    *session.routing_permissions.endpoint_ids, *rerouted.forwarded_endpoint_ids)))))
            if application_destination(target, rerouted):
                session.configure_policy(application_ringing_owned=True)
                registry.transition(call_id, state=CallState.RINGING, callee=target, dest_endpoint_id="",
                                    outbound_trunk_id=line, expected_generation=session.generation,
                                    expected_control=control)
                attempt = None
                destination, resolved = target, rerouted
                return
            candidate = prepare(target, rerouted, session=session)
            candidate.selection = rerouted.decision.selection
            try:
                if candidate.endpoint_id:
                    registry.claim_endpoint(call_id, candidate.endpoint_id, role='destination')
                attach_leg(candidate)
                session.configure_policy(application_ringing_owned=owns_ringing(candidate))
                registry.transition(call_id, state=CallState.CONNECTING.value,
                                    callee=DestinationSelection.shown_target(candidate.selection, target),
                                    dest_endpoint_id=candidate.endpoint_id,
                                    outbound_trunk_id=candidate.trunk_id or line,
                                    expected_generation=session.generation, expected_control=control)
            except BaseException:
                if candidate.endpoint_id:
                    registry.release_endpoint_claim(call_id, candidate.endpoint_id)
                await async_close_outbound_leg(candidate, bye_or_cancel=True)
                raise
            attempt, destination, resolved = candidate, target, rerouted

        def release_attempt_claim(account):
            if attempt is not None and attempt.endpoint_id:
                endpoint_id = attempt.endpoint_id
                registry.release_endpoint_claim(call_id, endpoint_id)
            elif account is not None:
                # The contact fork already released its own account receipts.
                endpoint_id = account.endpoint_id
            else:
                return
            session.set_routing(permissions=replace(session.routing_permissions,
                endpoint_ids=tuple(dict.fromkeys((
                    *session.routing_permissions.endpoint_ids, endpoint_id)))))

        fallback = None
        failure_policy = 'terminate'

        async def abort_forward(reason, detail=""):
            return await async_abort_route(fallback, RouteAbortIntent(
                TerminalReason.BUSY if failure_policy == 'busy' else reason, failure_policy,
                detail=detail,
            ))

        while True:
            previous_trunk = session.policy.outbound_trunk_id
            override = session.policy.ringing_timeout
            control = session.control
            if attempt is None:
                from .automation_contacts import dial_contacts

                if resolved.decision.action is RouteAction.VOICEMAIL:
                    await application.open_mailbox(resolved.decision)
                    return complete_announcement(application)
                selection = resolved.decision.selection
                route = None
                outcome = await dial_contacts(application, dialer, resolved, destination, peers, entries, timeout=override)
                if outcome.answered and application.answered:
                    return complete_announcement(application)
                account = resolved.endpoint if resolved.decision.action is not RouteAction.GROUP else None
            else:
                # Account policy owns its own deadline and any no-answer diversion.
                # A trunk has no local ringing account, so Dial owns that wait.
                if override is None and not attempt.endpoint_id:
                    override = call.data.get("answer_timeout")
                account = runtime.endpoints.get(attempt.endpoint_id)
                selection = attempt.selection
                timeout = (resolve_ringing_timeout(runtime.transport_config, account=account,
                    override=override) if session.policy.application_ringing_owned else None)
                outcome, route = await _dial_attempt(
                    hass, registry, session, attempt, destination, timeout,
                    answer_mode=answer_mode, audio_direction=audio_direction,
                )
                if outcome.answered:
                    break
            if (route is None and account is not None and outcome.terminal_reason is not None
                    and not answer_mode and session.control is control
                    and (selection is None or selection.follow_account_forwarding)):
                route = await _failed_account_route(hass, runtime, session, account, outcome.terminal_reason)
            if route is None:
                if fallback is not None:
                    release_attempt_claim(account)
                    if await abort_forward(outcome.terminal_reason or TerminalReason.PROTOCOL_ERROR, outcome.detail):
                        fallback = None
                        continue
                raise DestinationFailure.from_dial(session, outcome,
                    f"The destination did not answer: {outcome.reason or outcome.disposition.value}")

            session.ensure_live()
            previous_destination = destination

            async def resume(target=previous_destination, identity=previous_trunk,
                             selected_by=selection):
                await install_attempt(target, identity,
                                      selected_by.redirected(target) if selected_by is not None else None)
                session.record_activity(CallActivityKind.FORWARDING, destination=session.callee, source='automation')

            fallback = RouteAbortContext(
                registry, call_id, transition_resume=True, resume_owner='automation',
                resume_control=session.control,
                resume_state=CallState.CONNECTING.value, resume_callee=session.callee,
                resume_route_kind='automation', publish_resume=resume,
            )
            failure_policy = route.on_failure or 'terminate'
            release_attempt_claim(account)
            try:
                session.configure_policy(ringing_timeout=route.ringing_timeout)
                await install_attempt(route.destination, route.trunk_id or previous_trunk, route.selection)
            except Exception as err:
                if await abort_forward(TerminalReason.PROTOCOL_ERROR, str(err)):
                    fallback = None
                    continue
                raise
        client = attempt.client
        accepted = confirmed_outgoing_dialog(registry, session, client)
        if accepted is None:
            raise DestinationFailure.from_dial(session, outcome,
                f"The destination did not answer: {outcome.reason or outcome.disposition.value}")
        application.require_current()
        # Final SIP acceptance ends ringing even if media preparation
        # needs another event-loop turn. TTS still waits for media.start().
        registry.transition(call_id, state=CallState.IN_CALL.value, expected_generation=session.generation)

        async def complete(intent: TerminationIntent):
            registry.request_termination(call_id, intent, generation=session.generation)

        media = create_outbound_application_media(hass, client, accepted, attempt.ports,
            call_id=call_id, on_complete=complete)
        if not media.can_send:
            raise ServiceValidationError("The destination cannot receive announcement audio")
        participant = await _bind_outgoing_application_media(registry, session, application, client, media)
        return complete_announcement(application, participant)
    except BaseException as err:
        if session is None and attempt is not None:
            await async_close_outbound_leg(attempt, bye_or_cancel=True)
        elif session is not None:
            await registry.terminate_call_wait(call_id, generation=session.generation,
                reason=TerminalReason.APPLICATION_FAILED, detail='automation_originate_failed')
        if isinstance(err, EndpointBusyError):
            raise DestinationFailure("The destination is already in another call", TerminalReason.BUSY) from err
        if isinstance(err, TimeoutError):
            raise DestinationFailure("The destination did not answer before the answer timeout", TerminalReason.NO_ANSWER) from err
        if isinstance(err, asyncio.CancelledError) and not asyncio.current_task().cancelling():
            raise ServiceValidationError("The destination ended while preparing call audio") from err
        raise


async def async_originate_application_call(call, *, routes, source=None, answer_mode="", audio_direction="sendrecv", preparation=None):
    """Close the existing pre-call session if an application route cannot start."""
    preliminary = None

    def capture(session):
        nonlocal preliminary
        preliminary = session

    try:
        return await _async_originate_application_call(call, source=source, answer_mode=answer_mode,
            audio_direction=audio_direction, on_preliminary=capture, routes=routes, preparation=preparation)
    except BaseException as error:
        if preliminary is not None and preliminary.live:
            registry = preliminary.state_runtime
            if (registry is not None
                    and registry.get_session(preliminary.call_id, generation=preliminary.generation) is preliminary):
                await registry.terminate_call_wait(preliminary.call_id, intent=TerminationIntent(TerminalReason.CANCELLED),
                    generation=preliminary.generation)
        if call.data.get("return_result") and isinstance(error, DestinationFailure):
            return error.result(preliminary)
        raise
