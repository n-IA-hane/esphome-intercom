"""Retire a SIP participant without terminating its retained conversation.

CallLeg remains the permanent media/signaling owner. This adapter contains the
UAC/listener distinction; parking and transfer publish the same retirement.
"""

from __future__ import annotations

import asyncio

from .endpoint_session import CleanupStage, LegKind, LegPhase
from .sip_client import SipCallClient
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime_data import VoipStackRuntime
from .core import sip, sip_transfer
from .session_cleanup import async_wait_for_cleanup


class TransferAdmissionError(RuntimeError):
    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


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


def client_for_call(runtime: VoipStackRuntime, call_id: str) -> SipCallClient | None:
    calls = runtime.sip
    if calls is None:
        return None
    if client := calls.sip_client_for(call_id):
        return client if isinstance(client, SipCallClient) else None
    session = calls.get_session(call_id)
    if session is None:
        return None
    destination = str(session.metadata.get("bridge_dest_call_id") or "")
    if destination and isinstance(client := calls.sip_client_for(destination), SipCallClient):
        return client
    candidates = tuple(
        leg.dialog
        for leg in session.legs.values()
        if isinstance(leg.dialog, SipCallClient) and leg.dialog.dialog is not None
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
    )
    return candidates[0] if len(candidates) == 1 else None


def inbound_server(runtime: VoipStackRuntime, call_id: str):
    server, _wire_id, uri = inbound_sip_dialog(runtime, call_id)
    return server, uri


def attended_target(
    consultation: SipCallClient,
) -> sip_transfer.SipReferTarget:
    dialog = consultation.dialog
    if dialog is None or not consultation.dialog_ids.remote_tag:
        raise sip.SipError("replacement dialog is unavailable")
    target_uri = dialog.remote_uri
    if dialog.remote_target_uri:
        contact = sip.parse_sip_uri(dialog.remote_target_uri)
        if any(key.casefold() == "gr" for key, _value in contact.params):
            target_uri = str(contact)
    return sip_transfer.SipReferTarget(
        target_uri,
        sip_transfer.SipReplaces(
            consultation.dialog_ids.call_id,
            to_tag=consultation.dialog_ids.remote_tag,
            from_tag=consultation.dialog_ids.local_tag,
        ),
    )


def server_local_uri(server) -> str:
    port = getattr(server, "local_sip_port", None) or getattr(server, "port", 5060)
    return str(sip.SipUri("HA", server.local_ip, port))


async def _send_refer(client, server, wire_id, target):
    from .core.sip_transfer import SipTransferResult
    if server is not None:
        return await server.async_refer(wire_id, target) or SipTransferResult(False, 481, "call_not_found")
    return await client.refer(target)


class SipTransferPeer:
    """A signaling operation on one retained leg, without exporting SIP roles.

    This is not a call state owner. The session, exact permanent leg and live
    dialog remain authoritative throughout target resolution and REFER.
    """

    def __init__(self, runtime, session, leg, *, client=None, server=None, wire_id="",
                 remote_uri="", referrer=None, referring_wire_id="", endpoint_id=""):
        self._runtime, self._session, self._leg = runtime, session, leg
        self._token = session.token
        self._control = session.control
        self._client, self._server, self._wire_id = client, server, wire_id
        self._dialog = client.dialog if client is not None else None
        self._remote_uri = remote_uri
        self._local_uri = self._dialog.local_uri if self._dialog is not None else server_local_uri(server)
        self._referrer, self._referring_wire_id = referrer, referring_wire_id
        self._endpoint_id = endpoint_id
        self.validate()

    def validate(self):
        session, leg, registry = self._session, self._leg, self._runtime.sip
        if (registry.get_session(self._token.call_id, generation=self._token.generation) is not session
                or not session.owns(self._token) or session.control is not self._control
                or session.legs.get(leg.leg_id) is not leg
                or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
                or (leg.sip_call_id or leg.leg_id) in session.retired_signaling_ids):
            raise TransferAdmissionError(481, "call_not_found")
        if self._client is not None:
            if leg.dialog is not self._client or self._client.dialog is not self._dialog:
                raise TransferAdmissionError(481, "call_not_found")
        elif self._server.remote_uri_for_call(self._wire_id) != self._remote_uri:
            raise TransferAdmissionError(481, "call_not_found")

    def blind_target(self, destination, *, entries=None, hass=None):
        from .call_transfer import _blind_target
        self.validate()
        return _blind_target(self._runtime, self._remote_uri, destination, entries=entries, hass=hass)

    def consultation_target(self, call_id):
        self.validate()
        consultation = client_for_call(self._runtime, call_id)
        if consultation is None or consultation is self._client:
            raise TransferAdmissionError(481, "replacement_not_found")
        return attended_target(consultation)

    def admit(self, target, *, entries=None):
        from .call_transfer import _external_transfer_denied
        self.validate()
        if _external_transfer_denied(self._runtime, self._session.call_id, target,
                self._remote_uri, self._local_uri, entries=entries):
            raise TransferAdmissionError(403, "external_calls_disabled")

    async def prepare_retained(self, hass, *, transaction=None):
        self.validate()
        return await self._session.control.prepare_transfer(hass, self._referrer,
            self._referring_wire_id, endpoint_id=self._endpoint_id, transaction=transaction)

    def replacement_grant(self, target):
        from .call_replaces import prepare_replacement_grant
        self.validate()
        return prepare_replacement_grant(self._runtime, self._session.call_id, target, self._referrer)

    async def local_audio_transfer(self, hass, grant):
        from .local_transfer import try_local_audio_transfer
        self.validate()
        return await try_local_audio_transfer(hass, self._runtime, grant, self._referrer)

    async def refer(self, target):
        self.validate()
        return await _send_refer(self._client, self._server, self._wire_id, target)


def transfer_peer(runtime, call_id, *, endpoint_id="", referrer=None, inbound=False):
    """Resolve the actual opposite leg once at the signaling boundary."""
    calls = runtime.sip
    session = calls.control_session(call_id) if calls is not None else None
    if session is None or not session.live:
        raise TransferAdmissionError(481, "call_not_found")
    server, wire_id, remote_uri = None, "", ""
    from_callee = bool(endpoint_id and endpoint_id == session.metadata.get("dest_endpoint_id"))
    if inbound and referrer is not None:
        candidates = {id(leg.dialog): leg.dialog for leg in session.legs.values()
            if isinstance(leg.dialog, SipCallClient) and leg.dialog is not referrer
            and leg.dialog.dialog is not None and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}}
        if len(candidates) > 1:
            raise TransferAdmissionError(603, "ambiguous_call")
        client = next(iter(candidates.values()), None)
    else:
        client = calls.source_sip_client_for(session.call_id) if from_callee else client_for_call(runtime, call_id)
    if client is not None and client.dialog is not None:
        leg = calls.client_leg_for(client, call_id=session.call_id)
        remote_uri = client.dialog.remote_uri
        wire_id = leg.sip_call_id or leg.leg_id if leg is not None else ""
    else:
        client = None
        server, wire_id, remote_uri = inbound_sip_dialog(runtime,
            session.call_id if from_callee or referrer is not None else call_id)
        leg = next((candidate for candidate in session.legs.values()
            if candidate.dialog is None and (candidate.sip_call_id or candidate.leg_id) == wire_id), None)
    if not remote_uri or leg is None:
        raise TransferAdmissionError(481, "call_not_found")
    if not inbound:
        referrer = client_for_call(runtime, call_id) if from_callee else calls.source_sip_client_for(session.call_id)
    referring_leg = calls.client_leg_for(referrer, call_id=session.call_id) if referrer is not None else None
    referring_wire_id = (referring_leg.sip_call_id or referring_leg.leg_id
                        if referring_leg is not None else call_id)
    return SipTransferPeer(runtime, session, leg, client=client, server=server,
        wire_id=wire_id, remote_uri=remote_uri, referrer=referrer,
        referring_wire_id=referring_wire_id, endpoint_id=endpoint_id)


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

        self.hass = hass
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

    def retained_browser(self):
        """Select the opposite, live frame participant by graph membership."""
        candidates = [leg for leg in self.session.legs.values()
            if leg.kind is LegKind.BROWSER and leg.dialog is None
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and leg.endpoint_id in self.session.endpoint_claims]
        if len(candidates) != 1:
            raise RuntimeError("The SIP participant has no unique retained browser")
        return candidates[0]

    def retained_browser_arguments(self):
        """Accepted binding used only by the browser source driver."""
        return {"retained_endpoint_id": self.retained_browser().endpoint_id,
            "departing_endpoint_id": self.leg.endpoint_id,
            "established_client": self.client, "established_dialog": self.dialog,
            "established_server": self.server}

    def admit_browser_transfer(self, target):
        """Validate REFER authority and resolve its PBX routing destination."""
        from .core import sip
        from .endpoint_routing import is_local_listener_uri
        from .runtime_data import require_runtime_data, sip_endpoint_manager
        from .call_transfer import _external_transfer_denied

        self.validate()
        runtime = require_runtime_data(self.hass)
        manager = sip_endpoint_manager(self.hass)
        if manager is None or runtime.sip.forward_call is None:
            raise TransferAdmissionError(488, "local_transfer_unavailable")
        uri = sip.parse_sip_uri(target.uri)
        local = is_local_listener_uri(uri, local_ip=manager.local_ip,
            sip_port=int(runtime.transport_config["sip_port"]))
        remote_uri = str(self.dialog.caller_uri) if self.server is not None else self.dialog.remote_uri
        local_uri = self.server.local_uri_for_call(self.wire_id) if self.server is not None else self.dialog.local_uri
        if (target.replaces is not None or not local) and _external_transfer_denied(
                runtime, self.session.call_id, target, remote_uri, local_uri):
            raise TransferAdmissionError(403, "external_calls_disabled")
        return uri.user if local else target.uri

    def replacement_grant(self, runtime, target):
        from .call_replaces import prepare_replacement_grant
        self.validate()
        return prepare_replacement_grant(runtime, self.session.call_id, target, self.client)

    async def refer(self, target):
        """Send REFER through the participant's actual signaling owner."""
        self.validate()
        return await _send_refer(self.client, self.server, self.wire_id, target)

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
