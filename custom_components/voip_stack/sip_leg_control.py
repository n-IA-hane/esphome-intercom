"""Retire a SIP participant without terminating its retained conversation.

CallLeg remains the permanent media/signaling owner. This adapter contains the
UAC/listener distinction; parking and transfer publish the same retirement.
"""

from __future__ import annotations

import asyncio

from .endpoint_session import CleanupStage, LegKind, LegPhase
from .session_cleanup import async_wait_for_cleanup


def inbound_sip_dialog(runtime, call_id):
    """Resolve public C1 to its current incoming participant's wire dialog.

    Explicit protocol IDs retain their own tags. A public conversation whose
    original wire has retired selects its unique live caller CallLeg.
    """
    calls = runtime.sip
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
    server = calls.component("udp_listener")
    identities = runtime.trunk_configs or {"": runtime.trunk_config}
    trunks = [calls.component(f"trunk:{identity}" if identity else "trunk") for identity in identities]
    for candidate in (server, *(getattr(trunk, "inbound_endpoint", None) for trunk in trunks)):
        if candidate is not None:
            remote_uri = candidate.remote_uri_for_call(wire_id)
            if remote_uri:
                return candidate, wire_id, remote_uri
    return None, "", ""


async def send_inbound_dtmf(runtime, call_id, digit, *, duration_ms):
    """Use the selected listener/trunk dialog for the legacy INFO fallback."""
    server, wire_id, _uri = inbound_sip_dialog(runtime, call_id)
    if server is None:
        return False
    send = getattr(server, "async_send_dtmf_info", None) or getattr(server, "send_dtmf_info", None)
    return bool(send is not None and await send(wire_id, digit, duration_ms=duration_ms))


class SipLegControl:
    """Capture the exact SIP participant and its existing REFER transaction."""

    def __init__(self, hass, session, leg, *, transaction=None):
        from .endpoint_lifecycle import call_registry
        from .sip_runtime import sip_servers

        self.registry = call_registry(hass)
        self.session, self.token, self.leg = session, session.token, leg
        self.wire_id = leg.sip_call_id or leg.leg_id
        self.client = leg.dialog
        self.server = None
        self.key = None
        if self.client is not None:
            self.key = self._client_key()
            self.dialog = self.client.dialog or self.client.incoming_refer_dialog
            pending = self.client._incoming_refer_task
        else:
            self.server = next((server for server in sip_servers(hass)
                if server.dialog_key(self.wire_id) is not None), None)
            if self.server is None:
                raise RuntimeError("The SIP participant has no signaling owner")
            self.key = self.server.dialog_key(self.wire_id)
            self.dialog = self.server.invite_for_call(self.wire_id)
            pending = self.server.refer_operation_for(self.wire_id)
        self.transaction = transaction or pending
        self.validate()

    def _client_key(self):
        identity = self.client.dialog_ids
        return (identity.call_id, getattr(identity, "local_tag", ""),
            getattr(identity, "remote_tag", ""))

    def signaling_current(self):
        if self.client is not None:
            return (self.leg.dialog is self.client and self._client_key() == self.key
                and not self.client._closing
                and (self.client.dialog is not None
                    or (self.transaction is not None and not self.transaction.done()
                        and self.client.incoming_refer_dialog is not None)))
        return (self.server.dialog_key(self.wire_id) == self.key
            and self.server.invite_for_call(self.wire_id) is not None)

    def validate(self):
        session, leg = self.session, self.leg
        if (self.registry.get_session(self.token.call_id, generation=self.token.generation) is not session
                or not session.owns(self.token) or session.legs.get(leg.leg_id) is not leg
                or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or self.wire_id in session.retired_signaling_ids or not self.signaling_current()):
            raise RuntimeError("The SIP participant changed before retirement")
        return session

    async def close(self, reason):
        if self.client is not None and (self.leg.dialog is not self.client
                or self.client.dialog is not None and self._client_key() != self.key):
            return
        # A listener's root leg has no leg-local BYE closer: its original
        # session used to signal the public Call-ID. Joined UAS legs may have a
        # closer too; async_send_bye retains one transaction in either case.
        try:
            if self.server is not None and self.server.dialog_key(self.wire_id) == self.key:
                await self.server.async_send_bye(self.wire_id)
        finally:
            await self.leg.close(reason)


class PreparedLegRetirement:
    """Publish detached membership, then drain after final REFER NOTIFY."""

    def __init__(self, control):
        self.control = control
        self.session, self.registry = control.session, control.registry
        self.name = f"retired_signaling:{control.wire_id}:{control.leg.leg_id}"
        self.committed = False
        self._scheduled = False
        self._callbacks = []
        self._close_task = None
        self._watcher = None
        self._caller_invite = self.session.artifacts.caller_invite

    def preserve_handoff(self, handoff):
        handoff.preserve(self, "committed")

    def validate(self):
        if self.committed:
            raise RuntimeError("The SIP participant already retired")
        return self.control.validate()

    def commit(self):
        """Publish inside SessionHandoff; do not cancel or close here."""
        session = self.validate()
        leg, wire_id = self.control.leg, self.control.wire_id
        if self.registry.remove_leg(session.call_id, leg.leg_id) is not leg:
            raise RuntimeError("The retiring SIP participant changed")
        session.retired_signaling_ids = session.retired_signaling_ids | {wire_id}
        caller = session.artifacts.caller_invite
        if caller is not None and caller.call_id == wire_id:
            session.artifacts.caller_invite = None
        session.add_resource(self.name, self, self.close, stage=CleanupStage.LEG)
        self.committed = True
        return leg

    def restore(self):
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
        session.release_resource(self.name, value=self)
        session.add_leg(control.leg)
        self.registry.leg_index[control.leg.leg_id] = session.call_id
        session.retired_signaling_ids = session.retired_signaling_ids - {control.wire_id}
        session.artifacts.caller_invite = self._caller_invite
        self.committed = False

    def after_refer(self, callback=None):
        """Run retirement work only after the existing REFER usage settles."""
        if not self.committed:
            raise RuntimeError("The SIP retirement has not committed")
        if callback is not None and callback not in self._callbacks:
            self._callbacks.append(callback)
        if self._scheduled:
            return
        self._scheduled = True
        self._watcher = self.registry.cancel_task(self.session.call_id,
            f"client_watcher:{self.control.wire_id}")

        async def finish():
            failure = None
            try:
                try:
                    await self.close("forwarded")
                except BaseException as error:
                    failure = error
                for operation in self._callbacks:
                    try:
                        await operation()
                    except BaseException as error:
                        failure = failure or error
            finally:
                self._callbacks.clear()
            if failure is not None:
                raise failure

        def settled(_task=None):
            if (self.registry.get_session(self.control.token.call_id,
                    generation=self.control.token.generation) is self.session and self.session.live):
                self.session.create_task(finish(),
                    name=f"sip-leg-retirement:{self.control.wire_id}:{id(self):x}")

        transaction = self.control.transaction
        if transaction is not None and not transaction.done():
            transaction.add_done_callback(settled)
        else:
            settled()

    async def close(self, reason="forwarded"):
        """Drain once; terminal cleanup never waits back on its REFER caller."""
        if not self.committed:
            return
        if self._close_task is None:
            async def close_owned():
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
            self._close_task = asyncio.create_task(close_owned(), name=f"sip-retired-leg-close:{id(self):x}")
        await async_wait_for_cleanup(self._close_task)


def prepare_leg_retirement(hass, session, leg, *, transaction=None):
    """Select one existing participant; publish with commit/after_refer."""
    return PreparedLegRetirement(SipLegControl(hass, session, leg, transaction=transaction))
