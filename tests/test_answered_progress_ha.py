"""Remote in-band progress while HA already owns the answered conversation."""

import asyncio
import struct
from types import SimpleNamespace
import pytest

from homeassistant.components.conversation.agent_manager import async_converse

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.pbx.contacts.model import ContactNumber
from .test_assist_contact_choices_ha import (
    book_lab as book_lab,
    lab as lab,
    office as office,
    publish,
    queue_lab as queue_lab,
    trunks as trunks,
)
from .test_sip_audio_conference_ha import isolated_room as isolated_room
from .test_connected_wait_audio_ha import worker as worker

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


def provisional(phone, direction="sendrecv"):
    """Respond with SDP without answering the pending INVITE."""
    request = phone.last_request
    fmt = next(f for f in sdp.offered_pcm_formats(request.body) if f.encoding == "L16" and f.sample_rate == 16000)
    headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
    headers += [
        ("To", request.header("To") + ";tag=bedroom"),
        ("Content-Type", "application/sdp"),
        ("Contact", f"<sip:bedroom@127.0.0.1:{phone.transport.get_extra_info('sockname')[1]}>"),
    ]
    body = sdp.build_answer_directional(
        "127.0.0.1", "127.0.0.1", phone.rtp_socket.getsockname()[1], fmt, fmt, remote_sdp=request.body
    ).replace("a=sendrecv", "a=" + direction)
    phone.transport.sendto(sip.build_response(183, "Session Progress", headers, body.encode()), phone.remote)
    return fmt.payload_type, ("127.0.0.1", sdp.parse_sdp(request.body)["media_port"])


async def inject(loop, sock, target, pt, number, value):
    packet = rtp.RtpPacket(pt, number, number * 320, 99888, struct.pack(">h", value) * 320)
    await loop.sock_sendto(sock, rtp.build_packet(packet), target)


@pytest.mark.parametrize(
    "kind", ["voice", "sdp", "silence", "inactive", "recvonly", "sendonly", "progress_only", "declined"]
)
async def test_assist_switches_only_on_permitted_audible_progress(isolated_room, office, monkeypatch, kind):
    from custom_components.voip_stack.ha.assist import assist_pipeline

    phone = office.phones[0]
    phone.auto_answer = False
    if kind == "progress_only":
        respond = phone.respond
        monkeypatch.setattr(
            phone,
            "respond",
            lambda req, addr, status, body=b"": respond(req, addr, status, body) if status != 180 else None,
        )
    office.runtime.endpoints.update("bedroom0", name="Giulia Example", extension="205")
    publish(
        office,
        [ContactNumber("205", label="work", preferred=True)],
        name="Giulia Example",
        linked=True,
        directory_only=True,
    )
    office.runtime.transport_config["default_ringing_timeout"] = 5
    monkeypatch.setattr(
        assist_pipeline,
        "configured_pipeline",
        lambda *_: SimpleNamespace(tts_engine=None, tts_voice=None, tts_language="it", language="it"),
    )
    office.hass.config.country = "IT"
    command = asyncio.create_task(
        async_converse(office.hass, "Passami Giulia", None, office.context, language="it")
    )
    loop = office.hass.loop
    before = office.session.control.application
    initial = before.media
    dialog = office.client.dialog
    caller = (dialog.remote_rtp_host, dialog.remote_rtp_port)

    async def hear():
        raw = await loop.sock_recv(office.caller_audio, 4096)
        packet = rtp.parse_packet(raw)
        return struct.unpack(">320h", packet.payload)

    try:
        await asyncio.wait_for(phone.invited.wait(), 2)
        if kind == "progress_only":
            # Discard silence already clocked during Assist initialization.
            while True:
                try:
                    office.caller_audio.recv(4096)
                except BlockingIOError:
                    break
        else:
            async with asyncio.timeout(1):
                while max(await hear()) < 1500:
                    pass
        payload, address = provisional(phone, kind if kind in {"inactive", "recvonly", "sendonly"} else "sendrecv")
        await asyncio.sleep(0.08)
        frames = []
        for i in range(10):
            if kind != "sdp":
                await inject(loop, phone.rtp_socket, address, payload, 200 + i, 0 if kind == "silence" else 6543)
            await inject(loop, office.caller_audio, caller, dialog.send_format.payload_type, 200 + i, 9876)
            await asyncio.sleep(0.02)
        async with asyncio.timeout(0.7):
            while len(frames) < 16:
                frames.append(await hear())
        assert not command.done() and office.session.control.application is before and before.media is initial
        assert phone.audio.empty(), "The unselected destination heard the caller before it answered"
        if kind in {"voice", "sendonly", "progress_only", "declined"}:
            assert sum(set(frame) == {6543} for frame in frames) >= 5, [max(f) for f in frames]
            first = next(i for i, frame in enumerate(frames) if 6543 in frame)
            assert all(set(frame) in ({0}, {6543}) for frame in frames[first:])
        else:
            assert sum(1600 < max(frame) <= 2100 for frame in frames) >= 12
            assert not any(6543 in frame for frame in frames)
        if kind == "declined":
            phone.final_status = 486
        phone.answer()
        await asyncio.wait_for(command, 4)
        if kind == "declined":
            assert not office.conversation.detached and office.session.control.application is before
            assert initial.output_playback.active is None
            return
        assert office.conversation.detached
        for i in range(10):
            await inject(loop, phone.rtp_socket, address, phone.payload_type, 210 + i, 4444)
            await inject(loop, office.caller_audio, caller, dialog.send_format.payload_type, 210 + i, 2222)
            await asyncio.sleep(0.02)
        async with asyncio.timeout(1):
            while set(await hear()) != {4444}:
                pass
            while rtp.parse_packet((await phone.audio.get())[0]).payload != struct.pack(">h", 2222) * 320:
                pass
    finally:
        command.cancel()
        await asyncio.gather(command, return_exceptions=True)


@pytest.mark.parametrize("recipient", ["sip", "browser"])
@pytest.mark.parametrize("worker", [False, True], indirect=True)
async def test_connected_transfer_keeps_original_bridge_and_listener(queue_lab, monkeypatch, recipient, worker):
    from .test_browser_retained_refer_ha import browser_call, send_refer, wait_for
    from .native_document_test_inputs import drain_tasks
    from .terminal_test_inputs import legacy_intent_for
    from custom_components.voip_stack.core.media import audio_ws

    state = queue_lab
    caller = None
    operator, phone = state.phones
    phone.auto_answer = False
    loop = state.hass.loop
    try:
        if recipient == "browser":
            session = await browser_call(state, monkeypatch)
            stream = state.browser_audio["retained"].socket.frames

            async def hear():
                payload = audio_ws.decode_audio_frame(await stream.get())
                return struct.unpack(f"<{len(payload) // 2}h", payload)
        else:
            caller, audio = await state.caller()
            result = await caller.invite(
                target="bedroom0",
                remote_host="127.0.0.1",
                remote_sip_port=state.runtime.transport_config["sip_port"],
                timeout=3,
            )
            if result == "ringing":
                result = await caller.wait_for_final(timeout=3)
            assert result == "in_call"
            session = state.calls.get_session(caller.dialog_ids.call_id)

            async def hear():
                return struct.unpack(">320h", rtp.parse_packet(await loop.sock_recv(audio, 4096)).payload)

        original = operator.datagram_received

        def dispatch(raw, address):
            message = sip.parse_message(raw)
            original(raw, address)
            if message.method == "NOTIFY":
                operator.respond(message, address, 200)

        monkeypatch.setattr(operator, "datagram_received", dispatch)
        previous = state.calls.resource_for(session.call_id, "relay")
        send_refer(state, f"sip:bedroom1@127.0.0.1:{state.runtime.transport_config['sip_port']}")
        await asyncio.wait_for(phone.invited.wait(), 2)
        async with asyncio.timeout(1):
            while max(await hear()) < 1500:
                pass
        payload, address = provisional(phone)
        await asyncio.sleep(0.08)
        for i in range(12):
            await inject(loop, phone.rtp_socket, address, payload, 200 + i, 6543)
            if caller:
                dialog = caller.dialog
                await inject(
                    loop,
                    audio,
                    (dialog.remote_rtp_host, dialog.remote_rtp_port),
                    dialog.send_format.payload_type,
                    100 + i,
                    9876,
                )
            await asyncio.sleep(0.02)
        frames = []
        async with asyncio.timeout(1):
            while sum(6300 < max(frame) < 7500 for frame in frames) < 5:
                frames.append(await hear())
        assert state.calls.resource_for(session.call_id, "relay") is previous and previous.connected
        assert phone.audio.empty()
        phone.answer()
        await wait_for(lambda: state.calls.resource_for(session.call_id, "relay") is not previous)
        assert session.live
        for i in range(12):
            await inject(loop, phone.rtp_socket, address, phone.payload_type, 212 + i, 4444)
            await asyncio.sleep(0.02)
        async with asyncio.timeout(1):
            while 4444 not in await hear():
                pass
    finally:
        if caller is not None and caller.dialog is not None:
            await caller.terminate()
        for session in list(state.calls.sessions.values()):
            await state.calls.terminate_call_wait(
                session.call_id, intent=legacy_intent_for(state.calls.terminate_call_wait, "test_done")
            )
        await drain_tasks(getattr(state, "browser_tasks", []))


async def test_one_offer_at_a_time_can_play_and_the_next_can_take_over(isolated_room, queue_lab, monkeypatch):
    from .test_assist_call_forward_ha import enter_assist
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.pbx.dial.forward_plan import ForwardRequest
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection

    lab = queue_lab
    loop = lab.hass.loop
    first, second = lab.phones
    for phone in lab.phones:
        phone.auto_answer = False
    client, audio = await enter_assist(lab, monkeypatch)
    call_id = client.dialog_ids.call_id
    session = lab.calls.get_session(call_id)
    entry = RosterEntry(
        "attempt",
        name="Ring",
        ha_bridge=True,
        metadata={"group_type": "ring", "members": ["bedroom0", "bedroom1"], "step_timeout": 15},
    )
    try:
        admission = await lab.runtime.forwarding.admit(
            ForwardRequest(
                call_id=call_id,
                selection=DestinationSelection("Ring"),
                on_failure="resume",
                expected_state="",
                expected_sequence=0,
                initial_selection=False,
                trunk_id="",
                precondition=None,
                control_endpoint_id="",
                resolved_decision=RouteDecision(RouteAction.GROUP, target="Ring", entry=entry),
                ring_timeout=4,
                queue_offer=None,
            )
        )
        await asyncio.wait_for(asyncio.gather(*(phone.invited.wait() for phone in lab.phones)), 2)
        # Both 183 responses arrive in the same event-loop turn.
        pts = [provisional(phone) for phone in lab.phones]
        await asyncio.sleep(0.08)

        async def hear():
            return struct.unpack(">320h", rtp.parse_packet(await loop.sock_recv(audio, 4096)).payload)

        for i in range(10):
            for phone, (pt, address), value in zip(lab.phones, pts, (6543, 3456), strict=True):
                if i or phone is first:
                    await inject(loop, phone.rtp_socket, address, pt, 200 + i, value)
            await asyncio.sleep(0.02)
        frames = []
        async with asyncio.timeout(1):
            while sum(set(f) == {6543} for f in frames) < 7:
                frames.append(await hear())
        assert not any(3456 in frame for frame in frames)
        first.final_status = 486
        first.answer()
        await asyncio.sleep(0.12)
        # No repeated greeting and no overlap after loss of the first offer.
        async with asyncio.timeout(1):
            while not 1500 < max(await hear()) < 2500:
                pass
        for i in range(10):
            pt, address = pts[1]
            await inject(loop, second.rtp_socket, address, pt, 210 + i, 3456)
            await asyncio.sleep(0.02)
        async with asyncio.timeout(1):
            while set(await hear()) != {3456}:
                pass
        assert first.audio.empty() and second.audio.empty()
        second.answer()
        await asyncio.wait_for(admission.task, 3)
        assert session.live and session.control.application is None
    finally:
        if client.dialog is not None:
            await client.terminate()
        async with asyncio.timeout(3):
            while lab.calls.sessions:
                await asyncio.sleep(0.01)
