# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read the confirmed dialog or the selected early branch of an admitted SIP client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...core import sip
from .calls import client_leg_for, sip_client_for, source_sip_client_for
from ...pbx.call.phases import LegPhase

if TYPE_CHECKING:
    from ...pbx.call.session import CallLeg, CallSession
    from ...pbx.runtime.registry import CallRegistry
    from .sip_client import SipCallClient
    from .sip_client_types import SipDialog
    from .sip_endpoint import SipEndpointManager
    from .sip_server_state import SipInvite


def confirmed_client_for(registry: CallRegistry, call_id: str) -> SipCallClient | None:
    """Return only the owner with a final answer, including pre-bridge confirmation."""
    client = sip_client_for(registry, call_id)
    return client if client is not None and client.dialog is not None else None


def confirmed_outgoing_dialog(
    registry: CallRegistry, session: CallSession, client: SipCallClient, *, participant: CallLeg | None = None,
) -> SipDialog | None:
    """Read final media only from the same live outbound participation."""
    if not session.live or registry.get_session(session.call_id, generation=session.generation) is not session:
        return None
    leg = participant if participant is not None else client_leg_for(registry, client, call_id=session.call_id)
    if (leg is None or session.legs.get(leg.leg_id) is not leg or leg.dialog is not client
            or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}):
        return None
    return client.dialog


def _selected_media(registry: CallRegistry, client: SipCallClient, call_id: str) -> tuple[bool, SipDialog | None]:
    """A selected but retired early branch cannot borrow another dialog."""
    if client.dialog is not None:
        return True, client.dialog
    leg = client_leg_for(registry, client, call_id=call_id) or client_leg_for(registry, client)
    tag = leg.early_dialog_tag if leg is not None else ""
    return (True, client.early_dialogs.get(tag)) if tag else (False, None)


def selected_client_dialog(registry: CallRegistry, call_id: str) -> SipDialog | None:
    """Resolve the current confirmed or explicitly selected early media contract."""
    client = sip_client_for(registry, call_id)
    if client is None:
        return None
    _, dialog = _selected_media(registry, client, call_id)
    return dialog


def provisional_status(session: CallSession) -> int:
    """Prefer the selected early dialog and avoid reporting an arbitrary fork."""
    if session.answer_committed or not session.live:
        return 0
    statuses = set()
    for leg in session.legs.values():
        if leg.role != "callee" or leg.phase not in {LegPhase.INVITING, LegPhase.RINGING}:
            continue
        code = getattr(leg.dialog, "last_sip_status_code", 0)
        if code in {180, 181, 182, 183}:
            if leg.early_dialog_tag:
                return code
            statuses.add(code)
    if 180 in statuses:
        return 180
    return next(iter(statuses)) if len(statuses) == 1 else 0


def has_outbound_signaling(session: CallSession, endpoint_id: str) -> bool:
    """Include a client's pending INVITE until its exact transaction settles."""
    return any(
        leg.endpoint_id == endpoint_id and (client := leg.dialog) is not None
        and (getattr(client, "_invite_transaction_active", False)
             or getattr(client, "dialog", None) is not None)
        for leg in session.legs.values()
    )


def observed_call_contract(registry: CallRegistry, session: CallSession,
                           listener: SipEndpointManager | None) -> SipDialog | SipInvite | None:
    """Read the outgoing, retained source or incoming contract without acquiring media."""
    client = sip_client_for(registry, session.call_id)
    if client is not None:
        selected, dialog = _selected_media(registry, client, session.call_id)
        if selected:
            return dialog
    source = source_sip_client_for(registry, session.call_id)
    if source is not None and source.dialog is not None:
        return source.dialog
    invite = listener.invite_for_call(session.call_id) if listener is not None else None
    return invite if invite is not None else session.artifacts.pending_invite or session.artifacts.caller_invite


@dataclass(frozen=True, slots=True)
class SipClientObservation:
    status: int
    transport: str
    remote_uri: str | None

    @classmethod
    def capture(cls, client: SipCallClient) -> SipClientObservation:
        dialog = client.dialog
        return cls(getattr(client, "last_sip_status_code", 0),
                   str(getattr(client, "signaling_transport", "")).lower(),
                   str(getattr(dialog, "remote_uri", "")) if dialog is not None else None)


def connected_display_name(client: SipCallClient) -> str:
    """Adapt the SIP owner's existing private display fact in one place.

    SipCallClient keeps the accepted To/UPDATE display separately from the
    fallback connected user. Its dialog exposes the URI, but not this name.
    """
    display = str(getattr(client, "_dialog_remote_display_name", "") or "")
    if display and display == getattr(client, "_pending_target_display", ""):
        dialog = getattr(client, "dialog", None)
        try:
            user = sip.parse_sip_uri(getattr(dialog, "remote_uri", "")).user
        except sip.SipError:
            user = ""
        if display == user:
            # A peer echoing our requested SIP user supplied no separate name.
            return ""
    return display


def connected_callee_identity(registry: CallRegistry, session: CallSession, call_id: str) -> tuple[str, str] | None:
    """Read the selected callee's confirmed To/UPDATE identity, preserving call direction."""
    destination_id = registry.bridge_link_for(session.call_id)
    client = confirmed_client_for(registry, destination_id or call_id)
    if client is None or client.dialog is None:
        return None
    if not destination_id and not any(leg.dialog is client and leg.role == "callee" for leg in session.legs.values()):
        return None
    display = connected_display_name(client)
    return (display, client.dialog.remote_uri) if display else None


def shown_connected_identity(leg: CallLeg | None, client: SipCallClient, name: str, uri: str) -> tuple[str, str, str]:
    """Return the party, URI and display name the other side may see.

    The line of a linked contact's number echoes its digits. Show the owner with the
    anonymous URI of RFC 3323 instead, in events as well as on the caller's phone.
    """
    selection = leg.selection if leg is not None else None
    if selection is not None and selection.number_kind:
        owner = selection.shown_destination
        return owner, "sip:anonymous@anonymous.invalid", owner
    return name, uri, connected_display_name(client)
