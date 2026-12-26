# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""RFC 4235 full-state documents derived from the existing call registry."""

from ...drivers.ws.participants import find_document_participant


from ...drivers.sip import calls as sip_calls


from ...drivers.sip.dialog_info import DialogState, filter_dialogs
from .call_presentation import accepted_media_view, offered_peer, projection_details
from ...pbx.call.phases import LegPhase


def _snapshot(runtime, selected_endpoint_id=None):
    """Project current legs, optionally limiting DTO assembly to one endpoint."""
    calls = runtime.sip
    if calls is None:
        return {}
    result = {}
    manager = runtime.services.get("udp_listener")
    phases = {
        "new": "trying",
        "route_requested": "trying",
        "calling": "trying",
        "connecting": "proceeding",
        "ringing": "early",
        "remote_ringing": "early",
        "in_call": "confirmed",
        "answered": "confirmed",
        "held": "confirmed",
        "transferring": "confirmed",
    }
    for session in tuple(calls.sessions.values()):
        # Signaling cleanup can outlive the logical call by a transaction timer.
        if session.termination_started.is_set():
            continue
        legs = {}
        for leg in session.legs.values():
            if leg.endpoint_id and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}:
                legs.setdefault(leg.endpoint_id, []).append(leg)
        endpoint_ids = session.endpoint_claims.keys() | legs.keys()
        if selected_endpoint_id is not None:
            if selected_endpoint_id not in endpoint_ids:
                continue
            endpoint_ids = (selected_endpoint_id,)
        retired = {
            resource.value.endpoint_id
            for resource in session.resources
            if resource.name.startswith("retired_destination:")
        }
        for endpoint_id in endpoint_ids:
            source = endpoint_id == session.participants.source_endpoint_id
            matching = legs.get(endpoint_id, ())
            endpoint = runtime.endpoints.get(endpoint_id)
            browser = endpoint is not None and endpoint.kind.is_legacy_browser
            projected = []
            if not matching and endpoint_id in retired:
                continue
            peer_id = str(
                ((session.participants.dest_endpoint_id
                  or session.participants.target_endpoint_id)
                 if source
                 else session.participants.source_endpoint_id)
                or ""
            )
            peer = runtime.endpoints.get(peer_id) if peer_id else None
            # Use the same accepted identity observation as the account view.
            # A SIP display name is not a directory lookup key, even when it
            # happens to equal another contact's number or opaque identifier.
            peer_name = projection_details(runtime, session, endpoint_id)["peer_name"]
            pending_peer = offered_peer(session, endpoint_id)
            if pending_peer is not None:
                # The candidate is offered the retained participant. Both
                # existing participants still see their current conversation
                # until the common membership transaction commits.
                peer_id = pending_peer.endpoint_id
                peer = runtime.endpoints.get(peer_id)
            invited = session.route_kind == "conference" and session.metadata.get("conference_room")
            if invited:
                peer_id, peer = "", None
            application = session.control.application
            contact = getattr(application, "contact", None)
            if source and contact is not None:
                # The actual application is the opposite participant. The
                # unchanged SIP URI still identifies the original dialog.
                peer_id, peer, peer_name = "", None, contact.display_name
            for leg in matching or (None,):
                wire_id = (
                    leg.sip_call_id
                    if leg is not None
                    else session.call_id
                    if source
                    else str(session.relations.bridge_dest_call_id or "")
                )
                client = sip_calls.sip_client_for(calls, wire_id)
                if (client is None and not source
                        and find_document_participant(session, str(session.participants.source_endpoint_id or "")) is not None
                        and not session.relations.bridge_dest_call_id
                        and endpoint_id == (session.participants.dest_endpoint_id
                                            or session.participants.target_endpoint_id)
                        and endpoint_id in session.endpoint_claims):
                    # A direct browser call owns one UAC leg under the session
                    # ID, rather than a separate bridge destination dialog.
                    direct = sip_calls.sip_client_for(calls, session.call_id)
                    direct_key = getattr(direct, "dialog_ids", None)
                    if direct_key is not None and direct_key.call_id == session.call_id:
                        client, wire_id = direct, session.call_id
                key = getattr(client, "dialog_ids", None)
                contract = getattr(client, "dialog", None)
                early = getattr(client, "early_dialogs", {})
                if (
                    key is not None
                    and not getattr(client, "dialog", None)
                    and len(early) == 1
                ):
                    from ...core.sip_dialog import DialogKey

                    remote_tag = next(iter(early))
                    key = DialogKey(key.call_id, key.local_tag, remote_tag)
                    contract = early[remote_tag]
                local_uri = remote_uri = remote_target = ""
                local_target = str(getattr(client, "_pending_contact_uri", "")
                                   or getattr(client, "local_contact_uri", "") or "")
                if contract is not None:
                    local_uri = str(getattr(contract, "local_uri", "") or "")
                    remote_uri = str(getattr(contract, "remote_uri", "") or "")
                    remote_target = str(getattr(contract, "remote_target_uri", "") or remote_uri)
                elif client is not None:
                    # These are the actual strings sent in the existing
                    # INVITE, without inventing a media contract or peer Contact.
                    local_uri = str(getattr(client, "_pending_local_uri", "") or "")
                    remote_uri = str(getattr(client, "_pending_remote_uri", "") or "")
                if key is None and manager is not None:
                    key = manager.dialog_key(wire_id)
                    if key is not None:
                        contract = manager.invite_for_call(wire_id)
                        local_uri = manager.local_uri_for_call(wire_id)
                        remote_uri = manager.remote_uri_for_call(wire_id)
                        remote_target = manager.remote_target_for_call(wire_id)
                local_tag, remote_tag = (
                    str(getattr(key, "local_tag", "")),
                    str(getattr(key, "remote_tag", "")),
                )
                if not browser:
                    local_tag, remote_tag = remote_tag, local_tag
                    local_uri, remote_uri = remote_uri, local_uri
                    local_target, remote_target = remote_target, local_target
                state = leg.state if leg is not None else session.state
                has_dialog_key = bool(key is not None and getattr(key, "call_id", "")
                                      and local_tag and remote_tag)
                if leg is None and not source and contract is None and not has_dialog_key:
                    # A reservation has neither a delivered leg nor received SIP dialog tags.
                    continue
                media = accepted_media_view(session, leg, wire_id=wire_id,
                    local_side=browser)
                held = state == "held" or bool(media is not None and media.held)
                receives_video = bool(media is not None and media.receives_video)
                identity = f"{session.call_id}:{session.generation}"
                observed_wire = str(getattr(key, "call_id", ""))
                if observed_wire or (not browser and wire_id):
                    identity += ":" + (observed_wire or wire_id)
                projected.append(
                    DialogState(
                        identity,
                        phases.get(state, "terminated"),
                        "recipient" if invited or not source or (leg is not None and leg.role == "callback") else "initiator",
                        observed_wire,
                        local_tag,
                        remote_tag,
                        held=held,
                        session_id=session.call_id,
                        generation=session.generation,
                        leg_id=leg.leg_id if leg is not None else "",
                        peer_endpoint_id=peer_id,
                        peer_name=peer_name,
                        peer_user=str(peer.sip_uri_user if peer else ""),
                        local_uri=local_uri,
                        remote_uri=remote_uri,
                        local_target=local_target,
                        remote_target=remote_target,
                        rendering="no" if held and not receives_video else "",
                    )
                )
            # Internal media/projection legs are not additional SIP dialogs.
            wired = [item for item in projected if item.call_id]
            if wired:
                unique = {
                    (item.call_id, item.local_tag, item.remote_tag): item
                    for item in wired
                }
                projected = list(unique.values())
            elif projected:
                rank = {
                    "terminated": 0,
                    "trying": 1,
                    "proceeding": 2,
                    "early": 3,
                    "confirmed": 4,
                }
                projected = [max(projected, key=lambda item: rank[item.state])]
            result.setdefault(endpoint_id, []).extend(projected)
    parking = runtime.services.get("parking_projection")
    if parking is not None:
        for parked in parking.snapshots:
            slot = parked.parking.slot
            if selected_endpoint_id is not None and selected_endpoint_id != "parking:" + slot:
                continue
            result["parking:" + slot] = [
                DialogState(
                    f"{parked.call_id}:{parked.generation}",
                    "confirmed" if parked.answer_committed else "early",
                    "recipient",
                    held=True,
                    session_id=parked.call_id,
                    generation=parked.generation,
                    peer_name=parked.caller,
                )
            ]
    return {endpoint: tuple(states) for endpoint, states in result.items()}


def snapshot_all(runtime):
    """Project all call legs once; the registry remains the sole state owner."""
    return _snapshot(runtime)


def snapshot(runtime, endpoint_id, match=("", "", "")):
    return filter_dialogs(_snapshot(runtime, endpoint_id).get(endpoint_id, ()), match)


def activity_snapshot(runtime, *, dialogs=None):
    """Project occupied slots and active phone dialogs without caller details."""
    if runtime is None or runtime.sip is None:
        return {"parked": [], "phones": []}
    parking = runtime.services.get("parking_projection")
    parked = (
        sorted(item.parking.slot for item in parking.snapshots)
        if parking is not None
        else []
    )
    phones = []
    dialogs = snapshot_all(runtime) if dialogs is None else dialogs
    for endpoint in runtime.endpoints.endpoints:
        states = [
            item
            for item in dialogs.get(endpoint.endpoint_id, ())
            if item.state != "terminated"
        ]
        if not states:
            continue
        ringing = any(
            item.state == "early" and item.direction == "recipient" for item in states
        )
        connected = any(item.state == "confirmed" for item in states)
        phones.append(
            {
                "endpoint_id": endpoint.endpoint_id,
                "device_id": endpoint.device_id,
                "name": endpoint.name,
                "state": "ringing" if ringing else "busy" if connected else "calling",
                "call_ids": sorted({item.session_id for item in states if item.session_id}),
            }
        )
    return {"parked": parked, "phones": phones}
