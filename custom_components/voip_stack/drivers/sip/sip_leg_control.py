# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Retire a SIP participant without terminating its retained conversation.

CallLeg remains the permanent media/signaling owner. This adapter contains the
UAC/listener distinction; parking and transfer publish the same retirement.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING

from ...pbx.call.retirement import AfterRetirement, RetirementActions
from ...pbx.call.phases import LegKind, LegPhase
from .sip_client import SipCallClient
from ...core.task_runtime import create_deferred_task
from ...core.sip_transfer import SipReferTarget, SipTransferResult
from ...core.task_cleanup import async_wait_for_cleanup

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry
    from ...pbx.call.session import CallLeg, CallSession, SessionHandoff
    from ...core.sip_dialog import DialogKey
    from .sip_endpoint import SipEndpointManager
    from .sip_listener import SipUdpEndpoint
    from .sip_client_types import SipDialog
    from .sip_server_state import SipInvite


def resolve_inbound_dialog(
    calls: CallRegistry | None, servers: Sequence[SipEndpointManager | SipUdpEndpoint], call_id: str,
) -> tuple[SipEndpointManager | SipUdpEndpoint | None, str, str]:
    """Resolve public C1 to its current incoming participant's wire dialog.

    Explicit protocol IDs retain their own tags. A public conversation whose
    original wire has retired selects its unique live caller CallLeg.
    """
    if calls is None:
        return None, "", ""
    wire_id = call_id
    session = calls.get_session(calls.resolve_session_id(call_id))
    if session is not None and (not session.live or session.absorbed_into_call_id):
        return None, "", ""
    if session is not None and session.live and call_id == session.call_id:
        incoming = [leg for leg in session.legs.values()
            if leg.role == "caller" and leg.dialog is None
            and leg.kind in {LegKind.SIP, LegKind.TRUNK, LegKind.ESPHOME}
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and (leg.sip_call_id or leg.leg_id) not in session.retired_signaling_ids]
        if len(incoming) == 1:
            wire_id = incoming[0].sip_call_id or incoming[0].leg_id
        elif len(incoming) > 1 or call_id in session.retired_signaling_ids:
            return None, "", ""
    for candidate in servers:
        remote_uri = candidate.remote_uri_for_call(wire_id)
        if remote_uri:
            return candidate, wire_id, remote_uri
    return None, "", ""


async def _send_refer(client: SipCallClient | None, server: SipEndpointManager | SipUdpEndpoint | None,
                      wire_id: str, target: SipReferTarget) -> SipTransferResult:
    if server is not None:
        return await server.async_refer(wire_id, target) or SipTransferResult(False, 481, "call_not_found")
    if client is None:
        return SipTransferResult(False, 481, "call_not_found")
    return await client.refer(target)


async def send_inbound_digit(
    calls: CallRegistry | None, servers: Sequence[SipEndpointManager | SipUdpEndpoint],
    call_id: str, digit: str, *, duration_ms: int,
) -> bool:
    """Use the selected listener/trunk dialog for the legacy INFO fallback."""
    server, wire_id, _uri = resolve_inbound_dialog(calls, servers, call_id)
    if server is None:
        return False
    return await server.send_dtmf_info(wire_id, digit, duration_ms=duration_ms)


class SipLegControl:
    """Capture the exact SIP participant and its existing REFER transaction."""

    def __init__(
        self, registry: CallRegistry, session: CallSession, leg: CallLeg, *,
        servers: Sequence[SipEndpointManager | SipUdpEndpoint],
        transaction: asyncio.Future[object] | None = None,
    ) -> None:
        self.registry = registry
        self.session, self.token, self.leg = session, session.token, leg
        self.wire_id = leg.sip_call_id or leg.leg_id
        self.client: SipCallClient | None = leg.dialog
        self.server: SipEndpointManager | SipUdpEndpoint | None = None
        self.key: DialogKey | tuple[str, str, str] | None = None
        self.dialog: SipDialog | SipInvite | None
        if self.client is not None:
            self.key = self._client_key()
            self.dialog = self.client.dialog or self.client.incoming_refer_dialog
            pending = self.client._incoming_refer_task
        else:
            self.server = next((server for server in servers
                if server.dialog_key(self.wire_id) is not None), None)
            if self.server is None:
                raise RuntimeError("The SIP participant has no signaling owner")
            self.key = self.server.dialog_key(self.wire_id)
            self.dialog = self.server.invite_for_call(self.wire_id)
            pending = self.server.refer_operation_for(self.wire_id)
        self.transaction = transaction or pending
        self._accepted_refer = pending
        self.validate()

    def _client_key(self) -> tuple[str, str, str]:
        if self.client is None:
            raise RuntimeError("The SIP participant has no outgoing dialog")
        identity = self.client.dialog_ids
        return (identity.call_id, getattr(identity, "local_tag", ""),
            getattr(identity, "remote_tag", ""))

    def _owns_client(self, client: SipCallClient) -> bool:
        return self.leg.dialog is client

    def signaling_current(self) -> bool:
        client = self.client
        if client is not None:
            return (self._owns_client(client) and self._client_key() == self.key
                and not client._closing and (client.dialog is not None
                    or (self.transaction is not None and not self.transaction.done()
                        and client.incoming_refer_dialog is not None)))
        return (self.server is not None and self.server.dialog_key(self.wire_id) == self.key
            and self.server.invite_for_call(self.wire_id) is not None)

    def validate(self, *, retiring: bool = False) -> CallSession:
        session, leg = self.session, self.leg
        # An accepted UAS REFER can outlive its INVITE. Only its captured
        # event usage may complete the already admitted membership departure.
        retained_refer = (retiring and self.server is not None
            and self._accepted_refer is not None and not self._accepted_refer.done()
            and self.server.dialog_key(self.wire_id) is None
            and self.server.refer_operation_for(self.wire_id) is self._accepted_refer)
        if (self.registry.get_session(self.token.call_id, generation=self.token.generation) is not session
                or not session.owns(self.token) or session.legs.get(leg.leg_id) is not leg
                or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or self.wire_id in session.retired_signaling_ids
                or not (self.signaling_current() or retained_refer)):
            raise RuntimeError("The SIP participant changed before retirement")
        return session

    async def refer(self, target: SipReferTarget) -> SipTransferResult:
        """Send REFER through the participant's actual signaling owner."""
        self.validate()
        return await _send_refer(self.client, self.server, self.wire_id, target)

    async def close(self, reason: str) -> None:
        client = self.client
        if client is not None and (not self._owns_client(client)
                or client.dialog is not None and self._client_key() != self.key):
            return
        # A listener's root leg has no leg-local BYE closer: its original
        # session used to signal the public Call-ID. Joined UAS legs may have a
        # closer too; async_send_bye retains one transaction in either case.
        async def close_signal(_reason: str) -> None:
            if self.server is not None and self.server.dialog_key(self.wire_id) == self.key:
                await self.server.async_send_bye(self.wire_id)

        await self.leg.close(reason, before_signaling=close_signal)


class PreparedLegRetirement:
    """Publish detached membership, then drain after final REFER NOTIFY."""

    def __init__(self, control: SipLegControl) -> None:
        self.control = control
        self.session, self.registry = control.session, control.registry
        self.name = f"retired_signaling:{control.wire_id}:{control.leg.leg_id}"
        self.committed = False
        self._scheduled = False
        self._actions = RetirementActions()
        self._close_task: asyncio.Task[None] | None = None
        self._watcher = (control.leg.driver.lifetime_task
            if control.leg.driver is not None else None)
        self._caller_invite = self.session.artifacts.caller_invite

    def preserve_handoff(self, handoff: SessionHandoff) -> None:
        handoff.preserve(self, "committed")

    def validate(self) -> CallSession:
        if self.committed:
            raise RuntimeError("The SIP participant already retired")
        return self.control.validate(retiring=True)

    def commit(self) -> CallLeg:
        """Publish inside SessionHandoff; do not cancel or close here."""
        from ...core.transactions import preserve
        session = self.validate()
        preserve(self, "committed")
        leg, wire_id = self.control.leg, self.control.wire_id
        from ...pbx.call.participation import commit_leg_retirement
        commit_leg_retirement(self.registry, session, leg, self,
            name=self.name, closer=self.close)
        session.retired_signaling_ids = session.retired_signaling_ids | {wire_id}
        caller = session.artifacts.caller_invite
        if caller is not None and caller.call_id == wire_id:
            session.artifacts.caller_invite = None
        self.committed = True
        return leg

    def restore(self) -> None:
        """Restore an abandoned selection before deferred retirement starts.

        The feature must still own its preceding media connection. This only
        returns signaling membership; it never restores any media attachment.
        """
        control, session = self.control, self.session
        resource = next((item for item in session.resources
            if item.name == self.name and item.value is self), None)
        if (not self.committed or self._scheduled or self._close_task is not None
                or not session.owns(control.token)
                or self.registry.get_session(control.token.call_id,
                    generation=control.token.generation) is not session
                or resource is None or control.leg.leg_id in session.legs
                or not control.signaling_current()):
            raise RuntimeError("The retired SIP selection can no longer be restored")
        from ...pbx.call.participation import restore_leg_retirement
        restore_leg_retirement(self.registry, session, control.leg, self, name=self.name)
        session.retired_signaling_ids = session.retired_signaling_ids - {control.wire_id}
        session.artifacts.caller_invite = self._caller_invite
        self.committed = False

    def retire(self, *, after: AfterRetirement | None = None) -> None:
        """Wait for this leg's final REFER settlement before its physical drain."""
        if not self.committed:
            raise RuntimeError("The SIP retirement has not committed")
        self._actions.add(after)
        if self._scheduled:
            return
        self._scheduled = True
        if self._watcher is not None and self.session.live:
            # A terminating session already owns cancellation and drain of its tasks.
            self.session.release_task(self._watcher)
            if not self._watcher.done():
                self._watcher.cancel()

        async def finish() -> None:
            await self._actions.run(lambda: self.close("forwarded"))

        def settled(_task: object = None) -> None:
            if (self.registry.get_session(self.control.token.call_id,
                    generation=self.control.token.generation) is self.session and self.session.live):
                self.session.create_cleanup_task(finish(),
                    name=f"sip-leg-retirement:{self.control.wire_id}:{id(self):x}")
            else:
                self._actions.dismiss()

        transaction = self.control.transaction
        if transaction is not None and not transaction.done():
            transaction.add_done_callback(settled)
        else:
            settled()

    async def close(self, reason: str = "forwarded") -> None:
        """Drain once; terminal cleanup never waits back on its REFER caller."""
        if not self.committed:
            return
        if self._close_task is None:
            async def close_owned() -> None:
                control = self.control
                if (self.registry.get_session(control.token.call_id,
                        generation=control.token.generation) is not self.session
                        or control.wire_id not in self.session.retired_signaling_ids
                        or self.session.legs.get(control.leg.leg_id) is control.leg):
                    return
                try:
                    await control.close(reason)
                finally:
                    try:
                        if self._watcher is not None and self._watcher is not asyncio.current_task():
                            await asyncio.gather(self._watcher, return_exceptions=True)
                    finally:
                        if self.session.live:
                            self.registry.release_resource(self.session.call_id, self.name, value=self)
            self._close_task = create_deferred_task(close_owned(), name=f"sip-retired-leg-close:{id(self):x}")
        await async_wait_for_cleanup(self._close_task)
