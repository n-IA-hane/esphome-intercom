"""Private RFC 3261 image hints follow only the admitted trunk dialog."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from .test_inbound_did_identity import endpoint, wire_invite
from .voip_phase1_support import audio_format, sdp, sip, sip_client, sip_listener
from custom_components.voip_stack.drivers.sip.calls import current_icon_uri, remember_invite_identity
from custom_components.voip_stack.drivers.sip.sip_ingress import apply_caller_identity
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.call.session import CallLeg, CallSession


ICON = "https://provider.invalid/a;b,c.png?x=3&y=4"
HINT = ("Call-Info", f"<{ICON}>;purpose=icon")


def test_repeated_headers_and_quoted_parameters_do_not_confuse_icon_and_auto_answer():
    message = sip.SipMessage(headers=(
        ("call-info", "<sip:a@provider.invalid>;answer-after=0"),
        ("Call-Info", '<https://provider.invalid/info>;purpose=info;label="good,night;purpose=icon", '
                      f'<{ICON}> ; PURPOSE = "Icon"'),
    ))
    assert sip.call_info_icon(message) == ICON


@pytest.mark.parametrize("separate", [False, True])
def test_call_info_chooses_first_valid_permitted_icon_in_wire_order(separate):
    denied = "https://other.invalid/source.png"
    first = f'<sip:auto@example.test>;answer-after=0, <{denied}>;purpose=icon;verified="true"'
    rest = (f'<cid:business@example.test>;purpose=jcard;call-reason="Appointments, today", '
            f'<https://bad.invalid/%00>;purpose=icon, <{ICON}>;purpose=icon, '
            '<https://provider.invalid/later.jpg>;purpose=icon')
    fields = (first, rest) if separate else (first + ", " + rest,)
    message = sip.SipMessage(headers=tuple(("Call-Info", field) for field in fields))
    checked = []

    def permitted(uri):
        checked.append(uri)
        return uri == ICON

    assert sip.call_info_icon(message) == denied
    assert sip.call_info_icon(message, allowed=permitted) == ICON
    assert checked == [denied, ICON]
    assert not sip.call_info_icon(message, allowed=lambda _: False)


@pytest.mark.parametrize("value", [
    "<https://example.test/no-purpose>", "<https://example.test>;purpose=info",
    "<https://example.test>;purpose=icon;Purpose=card", "https://example.test;purpose=icon",
    "<https://example.test>;note=\";purpose=icon\"", "<https://example.test;purpose=icon>",
    "<https://example.test>;purpose=icon,", "<https://example.test>;purpose=icon\r\nFake: test",
    "<https://example.test/%00>;purpose=icon", "<https://example.test/%0a>;purpose=icon",
    "<http://user:secret@example.test/>;purpose=icon", "<https://example.test:0>;purpose=icon",
    "<file:///tmp/file>;purpose=icon", "<https://[bad/>;purpose=icon",
    "<http://a/" + "x" * 512 + ">;purpose=icon",
])
def test_bad_hint_is_ignored(value):
    assert sip.call_info_icon(sip.SipMessage(headers=(("Call-Info", value),))) == ""


def admitted(request, trusted=True, *, icon_allowed=None):
    owner = endpoint(trusted=trusted)
    owner.invite_identity_resolver = lambda message, initial: apply_caller_identity(
        message, initial, trunk_config=lambda _: {}, display_name=lambda *_: "", icon_allowed=icon_allowed)
    return owner, owner._parse_initial_invite(request, ("127.0.0.1", 5090), authorize=True)


@pytest.mark.parametrize("trusted,hidden,user", [
    (True, False, "123"), (False, False, "123"), (True, True, "123"), (True, False, "anonymous"),
])
def test_trunk_admission_and_privacy_precede_icon(trusted, hidden, user):
    message = sip.parse_message(wire_invite().replace(b"001111@", user.encode() + b"@"))
    message = replace(message, headers=(*message.headers, HINT, ("Privacy", "id" if hidden else "none")))
    owner, initial = admitted(message, trusted)
    invite = owner._parse_invite(message, ("127.0.0.1", 5090), initial=initial)
    assert initial.caller_icon_uri == invite.caller_icon_uri == (ICON if trusted and not hidden and user == "123" else "")
    assert ICON not in repr(initial) and ICON not in repr(invite)


async def test_ingress_update_replaces_or_revokes_only_the_current_icon():
    msg = sip.parse_message(wire_invite())
    msg = replace(msg, headers=(*msg.headers, HINT))
    owner, initial = admitted(msg, icon_allowed=lambda url: url.startswith("https://provider.invalid/"))
    addr = ("127.0.0.1", 5090)
    first = owner._parse_invite(msg, addr, initial=initial)
    pending = sip_listener._PendingInvite(msg, addr, "local", "UDP",
        identity=first, media_contract=first, codec_policy=first.codec_policy)
    dialog = owner._activate_dialog(first.call_id, pending, msg, addr)
    session = CallSession(first.call_id, 1)
    leg = CallLeg(first.call_id, LegKind.TRUNK, role="trunk", phase=LegPhase.ANSWERED)
    session.add_leg(leg)
    remember_invite_identity(SimpleNamespace(get_session=lambda _: session), first.call_id, first)
    assert current_icon_uri(session, "recipient") == ICON
    assert ICON not in repr(dict(session.metadata))
    fresh = "https://provider.invalid/current"
    update = sip.SipMessage(method="UPDATE", headers=(("From", msg.header("From")),))
    owner._accept_remote_connected_identity(dialog, update)
    assert current_icon_uri(session, "recipient") == ICON
    owner._accept_remote_connected_identity(dialog, replace(update, headers=(
        *update.headers, ("Call-Info", "<https://other.invalid/image.png>;purpose=icon"),
        ("Call-Info", f"<{fresh}>;purpose=icon"))))
    assert current_icon_uri(session, "recipient") == fresh
    owner._accept_remote_connected_identity(dialog, update)
    assert current_icon_uri(session, "recipient") == fresh and not session.caller_photo_withheld
    owner._accept_remote_connected_identity(dialog, replace(update, headers=(
        *update.headers, ("Privacy", "id"), HINT)))
    assert not current_icon_uri(session, "recipient")
    assert session.caller_photo_withheld
    owner._accept_remote_connected_identity(dialog, update)
    assert not current_icon_uri(session, "recipient") and session.caller_photo_withheld
    owner._accept_remote_connected_identity(dialog, replace(update, headers=(*update.headers, HINT)))
    assert current_icon_uri(session, "recipient") == ICON and not session.caller_photo_withheld
    owner._accept_remote_connected_identity(dialog, replace(update, headers=(("From", "<sip:222@caller.example>"),)))
    assert not current_icon_uri(session, "recipient")
    assert session.caller_photo_withheld
    leg.phase = LegPhase.CLOSED
    owner._accept_remote_connected_identity(dialog, replace(update, headers=(*update.headers, HINT)))
    assert not current_icon_uri(session, "recipient")
    await owner.wait_closed()


@pytest.mark.parametrize("trusted", [True, False])
async def test_only_selected_trunk_response_and_accepted_updates_supply_connected_icon(trusted):
    fmt = audio_format.AudioFormat(16000, "s16le", 1, 20)
    rtp = sdp.audio_format_to_rtp(fmt, 96)
    client = sip_client.SipCallClient(local_ip="192.0.2.10", local_name="Desk",
        local_sip_port=5060, local_rtp_port=41000, supported_formats=[fmt])
    sent = []
    client.transport = SimpleNamespace(sendto=lambda raw, addr: sent.append(raw))
    client.accept_trunk_icons = trusted

    async def read_response(_timeout):
        invite = sip.parse_message(sent[-1])
        answer = sdp.build_answer_directional("192.0.2.20", "192.0.2.20", 42000,
            rtp, rtp, remote_sdp=invite.body).encode()
        response = sip.build_response(200, "OK", [
            ("Via", invite.header("Via")), ("From", invite.header("From")),
            ("To", "<sip:123@provider.invalid>;tag=remote"), ("Call-ID", invite.header("Call-ID")),
            ("CSeq", invite.header("CSeq")), ("Contact", "<sip:123@192.0.2.20:5060>"),
            HINT, ("Content-Type", "application/sdp")], answer)
        return sip.parse_message(response), ("192.0.2.20", 5060)

    client._read_response = read_response
    assert await client.invite(target="123", remote_host="192.0.2.20", remote_sip_port=5060,
                               request_uri="sip:123@provider.invalid") == "in_call"
    session = CallSession("local", 1)
    leg = CallLeg(client.dialog_ids.call_id, LegKind.TRUNK, role="callee", phase=LegPhase.ANSWERED, dialog=client)
    session.add_leg(leg)
    assert current_icon_uri(session, "initiator") == (ICON if trusted else "")

    async def update(seq, *headers):
        message = sip.parse_message(sip.build_request("UPDATE", "sip:Desk@192.0.2.10:5060", [
            ("Via", f"SIP/2.0/UDP 192.0.2.20:5060;branch=z9hG4bK{seq}"),
            ("From", "<sip:123@provider.invalid>;tag=remote"),
            ("To", f"<sip:Desk@192.0.2.10:5060>;tag={client.dialog_ids.local_tag}"),
            ("Call-ID", client.dialog_ids.call_id), ("CSeq", f"{seq} UPDATE"), *headers]))
        await client._handle_dialog_media_request(message, "192.0.2.20", 5060)

    fresh = "https://provider.invalid/updated"
    await update(3, ("Call-Info", f"<{fresh}>;purpose=icon"))
    assert current_icon_uri(session, "initiator") == (fresh if trusted else "")
    await update(2, HINT)
    assert current_icon_uri(session, "initiator") == (fresh if trusted else "")
    await update(4, ("Privacy", "id"), HINT)
    assert not current_icon_uri(session, "initiator")
    await update(5, HINT)
    leg.phase = LegPhase.CLOSING
    assert not current_icon_uri(session, "initiator")


def test_connected_icon_follows_one_active_provider_across_hold_and_replacement():
    session = CallSession("local", 1)
    original = session.add_leg(CallLeg("original", LegKind.TRUNK, role="callee", phase=LegPhase.HELD,
        dialog=SimpleNamespace(connected_icon_uri=ICON)))
    fresh = "https://provider.invalid/replacement"
    replacement = session.add_leg(CallLeg("replacement", LegKind.TRUNK, role="callee", phase=LegPhase.RINGING,
        dialog=SimpleNamespace(connected_icon_uri=fresh)))
    session.add_leg(CallLeg("phone", LegKind.SIP, role="callee", phase=LegPhase.ANSWERED,
        dialog=SimpleNamespace(connected_icon_uri=fresh)))
    assert current_icon_uri(session, "initiator") == ICON
    replacement.phase = LegPhase.ANSWERED
    assert not current_icon_uri(session, "initiator")
    session.retired_signaling_ids = frozenset({original.leg_id})
    assert current_icon_uri(session, "initiator") == fresh
    session.update_metadata(conference_room="room")
    assert not current_icon_uri(session, "initiator")
    assert ICON not in repr(dict(session.metadata)) and fresh not in repr(dict(session.metadata))


@pytest.mark.parametrize("auth,lease,source,visible", [
    ("001111", "001111", "desk", True), ("", "001111", "desk", False),
    ("001111", "", "desk", False), ("001111", "other", "desk", False),
    ("other", "other", "desk", False), ("001111", "001111", "", False),
])
def test_local_icon_requires_an_authenticated_registered_owner(auth, lease, source, visible):
    from custom_components.voip_stack.core.sip_contacts import ContactLease
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    msg = sip.parse_message(wire_invite())
    msg = replace(msg, headers=(*msg.headers, HINT))
    _, initial = admitted(msg, trusted=False)
    uri = "sip:caller@127.0.0.1:5090"
    contact = RosterEntry(id=auth, name="Desk", account_username=auth, sip_uri=uri,
        contact_leases=(ContactLease(lease, uri, "one"),)) if lease else None
    local = replace(initial, authenticated_username=auth, identified_source_endpoint_id=source, offer_contact=contact)
    invite = apply_caller_identity(msg, local, trunk_config=lambda _: {}, display_name=lambda *_: "")
    session = CallSession(invite.call_id, 1)
    session.update_participants(source_endpoint_id=source)
    session.add_leg(CallLeg(invite.call_id, LegKind.SIP, role="caller", endpoint_id=source, phase=LegPhase.ANSWERED))
    remember_invite_identity(SimpleNamespace(get_session=lambda _: session), invite.call_id, invite)
    assert current_icon_uri(session, "recipient") == (ICON if visible else "")
    session.update_participants(source_endpoint_id="replacement")
    assert not current_icon_uri(session, "recipient")


def test_connected_image_retransmissions_and_changed_identity():
    from custom_components.voip_stack.drivers.sip.sip_server_state import IconUpdates

    first, second = "http://pbx.example/one.png", "http://pbx.example/two.png"
    images = {"101": first, "102": second}
    icons = IconUpdates(picture_header="X-Picture", connected=lambda user, _: images.get(user, ""))
    assert icons.picture("101", status=180) == (("X-Picture", first),)
    assert icons.picture("102", status=200) == (("X-Picture", second),)
    images.clear()
    assert icons.picture("102", status=200) == (("X-Picture", second),)
    assert not icons.picture("102")
    images["101"] = first
    assert icons.picture("101") == (("X-Picture", first),)


@pytest.mark.parametrize("value", ["", "file:///a", "http://p/\r\nOther: x", "http://p/" + "x" * 119])
def test_unusable_managed_image_is_omitted(value):
    from custom_components.voip_stack.drivers.sip.sip_server_state import IconUpdates

    assert not IconUpdates(picture_header="X-Picture", connected=lambda *_: value).picture("101", status=180)
