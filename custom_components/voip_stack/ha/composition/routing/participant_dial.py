# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Dial accounts into an injected participation consumer.

The account's SIP contacts and HA documents share admission, launch policy,
media preparation and the first valid commit. The consumer receives a permanent
participant driver; it never chooses a transport or reconstructs a call leg.
"""

from __future__ import annotations

from ....drivers.ws.dial import DocumentOffers

from ....pbx.call.phases import LegKind


from dataclasses import dataclass

from ....pbx.dial.dial_attempt import DialAttempt
from ....pbx.dial.dial_fork import DialDisposition, DialOutcome, LegCloseMode
from ....pbx.plan.dial_plan import RingPolicy
from .group_candidates import GroupOfferSource, GroupCandidateRuntime, GroupCandidates, async_prepare_account_candidates
from ....drivers.sip.outbound_dial import async_dial_outbound_leg
from ....pbx.plan.plan import ApplicationDisposition
from .ring_group_fork import build_offer_candidates
from ....drivers.sip.dial_participant import group_leg_closer, group_leg_observer
from ...runtime.entry import require_runtime_data


@dataclass(frozen=True, slots=True)
class ParticipantDialRuntime:
    hass: object
    local_ip: str
    config: dict
    browser_legs_for_member: object
    prepare_outbound_leg: object
    logical_endpoint_for_member: object


async def dial_participation(runtime, session, member, peers, entries, *,
                             caller, ring_policy: RingPolicy, accept, selection=None):
    """Return the common first-adoption outcome for the admitted accounts.

    ``accept(driver, on_commit, on_connected)`` installs a membership and
    invokes the synchronous callback with its exact commit receipt. Captured
    receipts transfer cleanup authority before any postcommit signaling await.
    """
    from ....drivers.ws.document_connections import DocumentAdmission
    from ...media.document import prepare_document_endpoint

    data = require_runtime_data(runtime.hass)
    registry = data.sip
    prepared = GroupCandidates()
    membership_receipts = {}
    dial = None
    original_control = session.control
    observation = group_leg_observer(registry, session, selection=selection)
    close_leg = group_leg_closer(registry, session)

    def retained_by_successor(attempt):
        """A later application can adopt this exact port while room admission awaits."""
        if not session.live or session.control is original_control:
            return False
        successor = session.control.application
        receipt = successor.commit_receipt if successor is not None else None
        leg = attempt.retirement.participant
        if (receipt is None or not receipt.current or leg is None
                or session.legs.get(leg.leg_id) is not leg or leg.media is None):
            return False
        audio = leg.media.audio
        if audio is None or audio is not attempt.client.audio_media:
            return False
        attachment = audio.attachment
        return bool(attachment is not None and attachment.current
            and (receipt.media is audio or receipt.media is attachment.owner))

    try:
        await async_prepare_account_candidates(prepared, GroupCandidateRuntime(
            registry=registry, endpoint_registry=data.endpoints,
            browser_legs_for_member=runtime.browser_legs_for_member,
            prepare_outbound_leg=runtime.prepare_outbound_leg,
            logical_endpoint_for_member=runtime.logical_endpoint_for_member),
            call_id=session.call_id, members=[member] if isinstance(member, str) else list(member), peers=peers, roster_entries=entries,
            local_name=caller, ring_policy=ring_policy,
            source=GroupOfferSource(call_id=session.call_id, rtp_port_index=0),
            selection=selection)

        async def prepare_document(candidate, choice):
            endpoint = prepare_document_endpoint(runtime.hass, session,
                candidate.endpoint_id, candidate.media_client_id, selection=candidate.selection,
                send_video=choice.send_video, accept_video=choice.accept_video,
                receiver=candidate.receiver, admission=DocumentAdmission.capture(session, required=True))
            try:
                await endpoint.wait_ready()
                return endpoint
            except BaseException:
                await endpoint.rollback()
                raise

        dial = DialAttempt(session, claims=tuple(prepared.claims.values()),
            offers=DocumentOffers(current=lambda candidate: data.browser_documents.is_current(candidate.presence_record),
                prepare=prepare_document, legs=prepared.browser_legs, late_answers=True),

            attempts=prepared.attempts)

        async def dial_sip(attempt):
            observation(attempt, "calling")
            if not dial.account_offered(attempt.endpoint_id):
                return DialOutcome(DialDisposition.CANCELLED)
            return await async_dial_outbound_leg(attempt,
                ringing_timeout=None if ring_policy.overall_timeout == float("inf") else ring_policy.overall_timeout,
                on_state=lambda state: observation(attempt, state))

        async def close_sip(attempt, mode):
            if id(attempt) in membership_receipts or retained_by_successor(attempt):
                return
            await close_leg(attempt, mode)
            observation(attempt, "closed")

        def browser_candidate(candidate):
            registry.observe_leg(session.call_id, f"browser:{candidate.endpoint_id}",
                kind=LegKind.BROWSER, role='browser_phone', projects_account=True, state="ringing", endpoint_id=candidate.endpoint_id,
                generation=session.generation, selection=candidate.selection)
            return dial.offers.candidate(candidate)

        candidates, payloads = build_offer_candidates(attempts=prepared.attempts,
            browser_legs=prepared.browser_legs, preflight_failures=prepared.preflight_failures,
            dial_sip=dial_sip, close_sip=close_sip, browser_candidate=browser_candidate)

        async def commit_participant(payload):
            binding = payload.admitted_candidate(dial)
            if binding is None:
                return False
            participant = binding.leg
            dial.operation.require_current()

            def committed(receipt):
                from ....core.transactions import after_commit, on_rollback
                receipt.require_current()
                undo_endpoint = binding.bind_application(receipt) if binding.bind_application is not None else None
                membership_receipts[id(payload)] = receipt

                def undo():
                    if membership_receipts.get(id(payload)) is receipt:
                        membership_receipts.pop(id(payload))
                        if undo_endpoint is not None:
                            undo_endpoint()

                on_rollback(undo)
                dial.adopt(payload, participant, complete=False)
                for endpoint_id in prepared.claims:
                    if endpoint_id != participant.endpoint_id:
                        dial.release_offered_claim(endpoint_id)
                if binding.release_after_application is not None:
                    # The permanent SIP streams now own their individual leases,
                    # even if the waiter disappears during signaling completion.
                    after_commit(binding.release_after_application)
                return undo

            result = await accept(participant.driver, committed,
                lambda _receipt: dial.complete_adoption(payload))
            if result.disposition is not ApplicationDisposition.ACCEPTED:
                return False
            receipt = membership_receipts.get(id(payload))
            if receipt is None:
                raise RuntimeError("The participation consumer did not publish its commit receipt")
            receipt.require_current()
            return True

        return await dial.run_candidates(candidates, payloads, commit_participant,
            transferred=lambda payload: id(payload) in membership_receipts,
            strategy=ring_policy.strategy, tier_strategies=ring_policy.tier_strategies,
            step_timeout=ring_policy.step_timeout, overall_timeout=ring_policy.overall_timeout)
    finally:
        if dial is not None:
            if membership_receipts:
                dial.operation.finish()
                await dial.close_offers()
            else:
                # The next route must not try to retire this finished Dial.
                await dial.close()
        # Candidates which never reached a signaling observation still own
        # reservations. Committed membership keeps only its captured leases.
        for attempt in prepared.attempts:
            if id(attempt) not in membership_receipts:
                if retained_by_successor(attempt):
                    attempt.ports.release()
                else:
                    await close_leg(attempt, LegCloseMode.CANCEL_OR_BYE)
        if not membership_receipts:
            for endpoint_id in prepared.claims:
                prepared.release_group_claim(endpoint_id)
