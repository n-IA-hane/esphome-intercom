# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP participant attachment and signaling lookup over the authoritative Call registry.

This adapter owns SIP wire identities and client/listener cleanup. It does not
create a second session registry or choose a destination, winner or fallback.
"""

from __future__ import annotations

import asyncio
import logging
from weakref import ref
from dataclasses import dataclass, replace
from typing import Any, Iterator

from ...pbx.call.registry import LegRole, committed_operation
from ...pbx.call.session import CallLeg
from ...pbx.call.phases import LegKind, LegPhase
from .inbound_identity import identity_fields
from .session_cleanup import async_cleanup_sip_runtime

_LOGGER = logging.getLogger(__name__)


def sip_client_for(registry, call_id: str) -> Any | None:
    """Resolve an admitted client; retired owners only remain for cleanup."""
    ended = {LegPhase.CLOSING, LegPhase.CLOSED}
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is not None:
        leg = session.legs.get(call_id)
        if leg is not None and leg.dialog is not None and leg.phase not in ended:
            return leg.dialog
        client = next((leg.dialog for leg in session.legs.values()
            if leg.sip_call_id == call_id and leg.dialog is not None and leg.phase not in ended), None)
        if client is not None:
            return client
    # A self-call's UAC can move while its UAS still owns the wire ID.
    # The reserved UAC identity already has its own current parent index.
    uac_id = f"uac:{call_id}"
    parent = registry.get_session(registry.resolve_session_id(uac_id))
    leg = parent.legs.get(uac_id) if parent is not None else None
    return (leg.dialog if leg is not None and leg.sip_call_id == call_id
            and leg.phase not in ended else None)

def client_leg_for(registry, client: Any, *, call_id: str = "") -> CallLeg | None:
    """Resolve one exact UAC owner independently of its SIP wire Call-ID.

    A call to our own listener has a UAC and a UAS with the same wire
    identifier. They retain separate CallLegs, transports and contracts.
    The client object identifies its side without guessing from the
    current application owner or from the incoming leg's media.
    """
    if client is None:
        return None
    if not call_id:
        binding = getattr(client, "_media_signaling", None)
        bound_leg = getattr(binding, "leg", None)
        if bound_leg is not None and getattr(binding, "registry", None) is registry:
            parent = registry.get_session(registry.resolve_session_id(bound_leg.leg_id))
            if (parent is not None and parent.legs.get(bound_leg.leg_id) is bound_leg
                    and bound_leg.dialog is client):
                return bound_leg
    wire_id = str(getattr(getattr(client, "dialog_ids", None), "call_id", ""))
    identities = (call_id,) if call_id else (wire_id, f"uac:{wire_id}")
    for identity in identities:
        session = registry.get_session(registry.resolve_session_id(identity))
        if session is not None:
            leg = next((leg for leg in session.legs.values() if leg.dialog is client), None)
            if leg is not None:
                return leg
    return None

def sip_client_items(registry) -> Iterator[tuple[str, Any]]:
    return (
        (leg.sip_call_id or leg.leg_id, leg.dialog)
        for session in registry.sessions.values()
        for leg in session.legs.values()
        if leg.dialog is not None
    )

def source_sip_client_for(registry, call_id: str) -> Any | None:
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is None:
        return None
    clients = [leg.dialog for leg in session.legs.values()
               if leg.role == "caller" and leg.dialog is not None
               and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]
    return clients[0] if len(clients) == 1 else None

def current_icon_uri(session, direction: str, offer=None) -> str:
    """Private presentation input, never a URL to relay to the recipient."""
    if not session.live or session.metadata.get("conference_room"):
        return ""
    if direction == "initiator":
        # A transfer may temporarily leave two answered trunks. Keep their
        # private hints on the clients until the connected party is unambiguous.
        clients = [leg.dialog for leg in session.legs.values()
                   if leg.kind is LegKind.TRUNK and leg.role == "callee"
                   and leg.phase in {LegPhase.ANSWERED, LegPhase.HELD}
                   and leg.leg_id not in session.retired_signaling_ids and leg.dialog is not None]
        return getattr(clients[0], "connected_icon_uri", "") if len(clients) == 1 else ""
    if direction != "recipient":
        return ""
    source = session.legs.get(session.call_id)
    if (source is None or source.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
            or session.call_id in session.retired_signaling_ids):
        return ""
    if session.caller_icon_endpoint_id:
        if (source.kind is not LegKind.SIP or source.role != "caller"
                or source.endpoint_id != session.caller_icon_endpoint_id
                or source.endpoint_id != session.participants.source_endpoint_id):
            return ""
    elif source.kind is not LegKind.TRUNK or source.role not in {"trunk", "caller"}:
        return ""
    if session.caller_icon_uri is not None:
        return session.caller_icon_uri
    if offer is None or offer.caller_number != session.metadata.get("caller_number"):
        return ""
    return offer.caller_icon_uri


def _bind_caller_icon(session, invite):
    updates = getattr(invite, "icon_updates", None)
    if updates is None or updates.publish is not None or invite.call_id != session.call_id:
        return
    if updates.withheld:
        session.caller_photo_withheld = True
        return
    owner = ref(session)
    session.caller_icon_endpoint_id = "" if invite.received_via_trunk else invite.identified_source_endpoint_id
    session.caller_icon_uri = invite.caller_icon_uri

    def publish(uri: str | None):
        session = owner()
        if session is None or not session.live:
            return
        withheld = uri is None
        if session.caller_icon_uri == (uri or "") and session.caller_photo_withheld == withheld:
            return
        session.caller_photo_withheld = withheld
        session.caller_icon_uri = uri or ""
        session.icon_changed()

    updates.publish = publish


def remember_invite_identity(registry, call_id: str, invite: Any) -> None:
    """Retain the first ingress identity while routing changes destinations."""
    session = registry.get_session(call_id)
    if session is not None:
        _bind_caller_icon(session, invite)
        if getattr(invite, "received_via_trunk", False):
            session.set_routing(origin=replace(session.routing_origin,
                ingress=session.routing_origin.ingress or "trunk",
                origin=session.routing_origin.origin or "trunk"))
        if (getattr(invite, "authenticated_username", "")
                and not getattr(invite, "received_via_trunk", False)
                and not getattr(invite, "identified_source_endpoint_id", "")):
            session.set_routing(permissions=replace(session.routing_permissions,
                registration_only_caller=(session.routing_permissions.registration_only_caller
                                          or invite.authenticated_username)))
        for key, value in identity_fields(invite).items():
            if value or (
                getattr(invite, "received_via_trunk", False) and hasattr(invite, key)
            ):
                if key == "inbound_trunk_id":
                    if not session.routing_origin.inbound_trunk_id:
                        session.set_routing(origin=replace(session.routing_origin, inbound_trunk_id=value))
                elif key not in session.metadata:
                    session.update_metadata(**{key: value})
        inbound = str(getattr(invite, "trunk_id", "") or "")
        outbound = str(getattr(invite, "outbound_trunk_id", "") or "")
        if inbound:
            if not session.routing_origin.inbound_trunk_id:
                session.set_routing(origin=replace(session.routing_origin, inbound_trunk_id=inbound))
        if outbound:
            if not session.policy.outbound_trunk_id:
                session.configure_policy(outbound_trunk_id=outbound)

@dataclass(frozen=True, slots=True)
class SipClientBinding:
    """Bind the physical UAC to an admitted Leg inside its publication transaction."""

    client: object

    def __call__(self, leg: CallLeg) -> None:
        from ...core.transactions import preserve

        if leg.dialog is not None and leg.dialog is not self.client:
            raise ValueError("A current participation cannot replace its SIP client")
        if leg.dialog is not self.client:
            preserve(leg, "dialog")
            leg.dialog = self.client


@committed_operation
def attach_sip_client(
    registry,
    source_call_id: str,
    dest_call_id: str,
    client: Any,
    *,
    role: LegRole = "callee",
    state: str = "",
    endpoint_id: str = "",
    trunk_id: str | None = None,
    selection=None,
) -> None:
    session_id = registry.resolve_session_id(str(source_call_id or "").strip())
    session = registry.sessions.get(session_id)
    if session is None:
        raise RuntimeError(f"call session {source_call_id!r} is unavailable")
    # Reattaching the watcher must retain a separately identified UAC;
    # its wire Call-ID can also name an incoming leg in this same call.
    existing_leg = client_leg_for(registry, client, call_id=session_id)
    leg_id = existing_leg.leg_id if existing_leg is not None else dest_call_id
    wire_id = str(getattr(getattr(client, "dialog_ids", None), "call_id", "") or dest_call_id)
    kind = LegKind.TRUNK if trunk_id else LegKind.SIP

    async def _close_client(_reason: str) -> None:
        await async_cleanup_sip_runtime(client=client, terminate_client=True)

    previous = session.legs.get(leg_id)
    if previous is not None and (
        previous.phase in {LegPhase.CLOSING, LegPhase.CLOSED}
        or previous.dialog is not None and previous.dialog is not client
    ):
        raise RuntimeError("The SIP participation already has another signaling owner")
    if not registry.observe_leg(
        session_id,
        existing_leg or leg_id,
        kind=None if existing_leg is not None else kind,
        role=role,
        state=state,
        endpoint_id=endpoint_id,
        sip_call_id=wire_id,
        bind_signaling=SipClientBinding(client),
        closer=_close_client,
        generation=session.generation,
    ):
        raise RuntimeError("The SIP participation was withdrawn before attachment")
    participant = session.legs[leg_id]
    registry.leg_index[leg_id] = session_id

    async def _relay_refer(target: Any) -> int:
        current = registry.get_session(registry.resolve_session_id(leg_id))
        if current is None or not current.live:
            return 503
        current_leg = current.legs.get(leg_id)
        if (current_leg is not participant or current_leg.dialog is not client
                or current_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
            return 481
        handler = registry.refer_call
        if handler is None:
            return 503
        try:
            return await handler(wire_id, target, source_client=client)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("SIP REFER routing failed call_id=%s", dest_call_id)
            return 500

    if hasattr(client, "on_refer") and client.on_refer is None:
        client.on_refer = _relay_refer

    if trunk_id is not None:
        session.legs[leg_id].trunk_id = trunk_id
    if selection is not None:
        session.legs[leg_id].selection = selection
    if registry.media_signaling_factory is not None and hasattr(client, "on_media_update"):
        registry.media_signaling_factory(client)
    elif (binding := getattr(client, "_media_signaling", None)) is not None:
        binding.leg = session.legs[leg_id]
        binding.leg.signaling = binding


def sip_clients_snapshot(registry) -> dict[str, Any]:
    """Return dialogs indexed by their SIP Call-ID from owned legs."""
    return dict(sip_client_items(registry))
