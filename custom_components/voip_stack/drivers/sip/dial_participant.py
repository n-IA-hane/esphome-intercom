# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish and retire the exact SIP dialog and allocation of one outbound offer."""

from __future__ import annotations

from dataclasses import replace

from ...core.task_cleanup import async_wait_for_cleanup
from .calls import SipClientBinding
from ...pbx.call.participation import commit_leg_retirement
from ...pbx.call.phases import LegKind, LegPhase
from ...pbx.call.session import SessionHandoff
from ...pbx.dial.offers import LegCloseMode
from .outbound_attempts import async_close_outbound_leg


def group_leg_observer(registry, session, *, selection=None, offer_peer_leg_id=None):
    """Project fork branches through the authoritative call session."""

    token = session.token
    observed = {}

    def observe(outbound, state):
        if not session.owns(token):
            return
        identity = outbound.client.dialog_ids.call_id
        if state == "closed":
            leg = session.legs.get(identity)
            if leg is not None and leg is observed.get(identity):
                if not leg.closed:
                    raise RuntimeError("A fork CallLeg must finish closing before removal")
                registry.remove_leg(token.call_id, identity)
            return
        previous = observed.get(identity)
        if previous is not None:
            if (session.legs.get(identity) is not previous
                    or previous.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
                # A late provisional/final response still belongs to the
                # captured closer. It cannot revive a retired participation.
                return
        # The projection retains a snapshot of this physical candidate. Its
        # retirement receipt is shared with the Dial's original candidate.
        owned_attempt = replace(outbound)

        async def close(reason):
            await async_close_outbound_leg(owned_attempt,
                bye_or_cancel=reason != LegCloseMode.CLOSE.value)

        with registry.state_operation():
            participant = registry.add_leg(
                token.call_id,
                identity,
                kind=LegKind.TRUNK if outbound.trunk_id else LegKind.SIP,
                role="callee",
                state=state,
                endpoint_id=outbound.endpoint_id,
                selection=(previous.selection if previous is not None
                           else outbound.selection or selection),
            )
            participant.trunk_id = outbound.trunk_id or ""
            observed[identity] = participant
            registry.observe_leg(
                token.call_id,
                participant,
                role="callee",
                state=state,
                endpoint_id=outbound.endpoint_id,
                bind_signaling=SipClientBinding(outbound.client),
                closer=close,
                generation=token.generation,
                offer_peer_leg_id=offer_peer_leg_id,
            )
            from ...core.transactions import preserve
            captured = outbound.retirement.participant
            if captured is not None and captured is not participant:
                raise RuntimeError("A SIP candidate cannot replace its physical participant")
            preserve(outbound.retirement, "participant")
            outbound.retirement.participant = participant

    return observe


def group_leg_closer(registry, session):
    """Keep the exact signaling and media owners until their transaction drains."""
    token = session.token

    async def close(outbound, mode):
        retirement = outbound.retirement
        if retirement.drain_task is not None:
            await async_wait_for_cleanup(retirement.drain_task)
            return

        identity = outbound.client.dialog_ids.call_id
        leg = outbound.capture_participant(session)
        # A later tier may have prepared transports but never have sent an
        # INVITE or published a CallLeg. Capture its pending owner once too.
        pending = registry.get_leg_media(token.call_id, identity) if leg is None else None
        relay = outbound.video_relay
        owns_pending = (registry.get_session(token.call_id, generation=token.generation) is session
            and identity not in session.legs and pending is not None
            and (pending.audio is not None and pending.audio is outbound.client.audio_media
                 or pending.video is not None and relay is not None
                 and pending.video is relay.right_stream
                 or pending.video is not None
                 and pending.video is getattr(outbound.client, "video_stream", None)))
        captured = replace(outbound)
        retiring = None
        if (leg is not None and leg.phase is not LegPhase.CLOSING and mode is not LegCloseMode.ANSWERED_ELSEWHERE
                and session.owns(token) and registry.get_session(token.call_id, generation=token.generation) is session
                and session.legs.get(identity) is leg and leg.dialog is captured.client):
            retiring = captured.client.retiring_initial_invite
        if retiring is not None:
            # A late response belongs only to the old client. Detach this
            # participation before the next destination can claim the call.
            retired = f"retired_destination:{identity}"

            async def join(_reason):
                await async_wait_for_cleanup(retirement.drain_task)

            with SessionHandoff(registry, session):
                registry.retire_leg(token.call_id, leg, endpoint_id=leg.endpoint_id, generation=token.generation)
                commit_leg_retirement(registry, session, leg, leg, name=retired, closer=join)

        async def drain():
            if leg is not None:
                try:
                    if retiring is not None:
                        await async_wait_for_cleanup(retiring)
                finally:
                    await leg.close(mode.value)
                if retiring is not None:
                    if session.owns(token):
                        session.release_resource(retired, value=leg)
                    return
                if (session.live
                        and registry.get_session(token.call_id, generation=token.generation) is session
                        and session.legs.get(identity) is leg):
                    registry.remove_leg(token.call_id, identity)
                return
            try:
                await async_close_outbound_leg(captured,
                    bye_or_cancel=mode is not LegCloseMode.CLOSE)
            finally:
                if owns_pending:
                    if (session.live
                            and registry.get_session(token.call_id, generation=token.generation) is session
                            and registry.get_leg_media(token.call_id, identity) is pending):
                        registry.release_resource(token.call_id,
                            f"media_leg:{pending.identity}", value=pending)
                    await pending.close(mode.value)

        retirement.drain_task = session.create_cleanup_task(drain(),
            name=f"outbound-retirement:{identity}")
        if retiring is None:
            await async_wait_for_cleanup(retirement.drain_task)

    return close
