"""Connect a single outgoing automation to the first admitted account contact."""

from __future__ import annotations

from functools import partial

from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.answer import claim_runtime_answer
from ...pbx.call.application_receipt import ApplicationCommitReceipt
from ...pbx.call.session import SessionHandoff
from ...pbx.plan.dial_plan import RingPolicy, resolve_route_ring_policy
from ...pbx.plan.pbx_routing import unique_group_members
from ...pbx.plan.plan import ApplicationResult
from ..configuration.duration_policy import resolve_service_timeout
from .automation_result import DestinationFailure
from .routing.endpoint_dialing import OutboundLegPolicy
from .routing.endpoint_routing import logical_endpoint_for_member
from .routing.participant_dial import ParticipantDialRuntime, dial_participation


async def dial_contacts(application, dialer, resolved, destination, peers, entries, *, timeout):
    session, hass = application.session, application.hass
    registry = session.state_runtime
    decision = resolved.decision
    group = decision.entry.group if decision.entry is not None else None
    members = unique_group_members(group.members) if group is not None else [destination]
    account = decision.account
    policy = resolve_route_ring_policy(dialer.config, decision, endpoint=resolved.endpoint,
        account_policy=None if group is not None else RingPolicy(step_timeout=(
            account.step_timeout if account is not None else resolve_service_timeout(hass, "contact_step_timeout"))),
        override=timeout)
    composition = ParticipantDialRuntime(hass, dialer.local_ip, dialer.config,
        dialer.browser_legs_for_member, partial(dialer.prepare_outbound_leg,
            policy=OutboundLegPolicy(local_uri_user=application.contact.sip_address.from_user(trunk=False),
                allow_video=False, reuse_registered_flow=True)), partial(logical_endpoint_for_member, hass))

    async def accept(driver, publish, connected):
        receipt = None

        async def complete(intent):
            if receipt is not None:
                receipt.terminate_if_current(intent)

        prepared = await driver.prepare_application(complete, validate_source=application.require_current)
        try:
            if not prepared.media.can_send:
                raise ServiceValidationError("The destination cannot receive announcement audio")
            with SessionHandoff(registry, session) as handoff:
                handoff.preserve(application, "source_driver", "media", "invite", "answered", "commit_receipt")
                application.source_driver = driver
                media = prepared.commit(publish=application.publish_media)
                registry.attach_relay(session.call_id, media)
                participant = driver.leg
                if not session.claim_answer(session.token, lambda: claim_runtime_answer(
                        registry, session, owner="automation", caller=session.caller, callee=session.callee,
                        route_kind="automation", dest_endpoint_id=participant.endpoint_id)):
                    raise RuntimeError("The automation lost its answer claim")
                registry.observe_leg(session.call_id, participant, role=participant.role,
                    endpoint_id=participant.endpoint_id, state="in_call", generation=session.generation)
                application.answered = True
                receipt = ApplicationCommitReceipt.capture(session, application, media=media)
                application.commit_receipt = receipt
                publish(receipt)
            driver.ensure_watcher()
            connected(receipt)
            return ApplicationResult.accepted(application)
        except BaseException:
            if not prepared.committed:
                await prepared.rollback()
            raise

    result = await dial_participation(composition, session, members, peers, entries,
        caller=session.caller, ring_policy=policy, accept=accept, selection=decision.selection)
    if not result.outcome.answered or not application.answered:
        raise DestinationFailure.from_dial(session, result.outcome,
            f"The destination did not answer: {result.outcome.disposition.value}")
