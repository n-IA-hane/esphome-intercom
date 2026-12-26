"""One real REGISTER flow per handset. No dialog or media is allocated for MESSAGE."""

import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.phone_config import (
    _add_phone_subentry, sip_account_phone_data, sync_registry_from_entry,
)
from custom_components.voip_stack.ha.configuration.store import config_entry
from .test_udp_outbound_flow_ha import (
    lab as lab, register_phone, trunks as trunks, wire_lab as wire_lab,
)

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.fixture
async def messaging(wire_lab):
    wire = wire_lab
    entry = config_entry(wire.lab.hass)
    data = sip_account_phone_data({"username": "outbound-phone", "password": "fixture-only-password",
        "display_name": "Feature phone", "extension": "301"}, endpoint_id="outbound-phone")
    _add_phone_subentry(wire.lab.hass, entry, data=data, title="Feature phone")
    sync_registry_from_entry(wire.lab.hass, entry)
    await register_phone(wire, outbound=False, discover=False)
    return wire


async def deliver(wire, **fields):
    return await wire.lab.hass.services.async_call("voip_stack", "send_message",
        {"device_id": "301", **fields}, blocking=True, return_response=True)


@pytest.mark.parametrize("two", [True, False])
async def test_registered_message_is_utf8_and_never_opens_audio(messaging, two):
    wire = messaging
    if two:
        await register_phone(wire, phone=wire.b, outbound=False, discover=False, cseq=3, expected_contacts=2)
    text = "Caffè pronto ☕"
    task = asyncio.create_task(deliver(wire, message=text))
    try:
        phones = [wire.a, wire.b] if two else [wire.a]
        for phone in phones:
            request, address = await phone.receive("MESSAGE")
            assert request.body == text.encode()
            assert request.header("Content-Type").lower() == "text/plain;charset=utf-8"
            assert not request.header("Contact")
            assert sip.parse_sip_uri(request.uri).user == "outbound-phone"
            phone.respond(request, address)
        assert await task == {"accepted": len(phones), "total": len(phones), "statuses": [200] * len(phones)}
        from custom_components.voip_stack.ha.media.messages import owner_id

        entry = config_entry(wire.lab.hass)
        account = wire.lab.runtime.endpoints.by_username("outbound-phone")
        history = wire.lab.runtime.services.get("message_history")
        saved = await history.for_owner(owner_id(entry, account))
        assert [row["text"] for row in saved["received"]] == [text]
        assert "sent" not in saved
        assert not wire.lab.calls.sessions
        assert set(wire.lab.runtime.rtp_port_pool.snapshot().used_ports) == wire.idle_ports
        assert not wire.manager._messaging
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("fields", [
    {"message": " "}, {"message": "test", "message_id": "abc"},
    {"message": "too long " * 180}, {"message": "Ω" * 2049},
    {"message": "intruder", "device_id": "sip:external@example.net"},
    {"mailbox": "301"}, {},
])
async def test_reject_invalid_message_before_delivery(messaging, fields):
    with pytest.raises(ServiceValidationError):
        await deliver(messaging, **fields)
    assert not messaging.manager._messaging
    assert not messaging.lab.calls.sessions


async def test_forward_exact_saved_transcript_keeps_voicemail_unread(messaging, tmp_path):
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.media.mailbox import get_archive

    wire = messaging
    wire.lab.hass.config.media_dirs = {"local": str(tmp_path)}
    archive = await get_archive(wire.lab.hass)
    writer = await archive.begin("outbound-phone", caller="Visitor")
    assert writer.offer(bytes(640), AudioFormat(16000, frame_ms=20))
    item = await writer.finish()
    await archive.store_transcription(item["id"], "outbound-phone",
        {"status": "complete", "language": "it", "text": "Il pacco è arrivato"})
    task = asyncio.create_task(deliver(wire, mailbox="301", message_id=item["id"]))
    try:
        request, address = await wire.a.receive("MESSAGE")
        assert request.body == "Il pacco è arrivato".encode()
        wire.a.respond(request, address)
        assert (await task)["accepted"] == 1
        assert archive.message(item["id"], "outbound-phone")["read"] is False
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_registered_tcp_message_uses_same_connection_and_no_dialog(trunks):
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar, sip_endpoint_manager
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from .test_sip_capabilities_ha import authorized_register, read_stream_message, CAPS

    registrar = sip_registrar(trunks.hass)
    registrar.enabled = True
    registrar.update_accounts([SipAccount("caps", "Caps", "fixture-only")])
    reader, writer = await asyncio.open_connection("127.0.0.1", trunks.runtime.transport_config["sip_port"])
    try:
        request = authorized_register(registrar, transport="TCP")
        writer.write(sip.build_request(request.method, request.uri, request.headers, request.body))
        await writer.drain()
        messages = [await read_stream_message(reader), await read_stream_message(reader)]
        assert next(row for row in messages if row.is_response).status_code == 200
        probe = next(row for row in messages if row.is_request)
        headers = [(key, probe.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", probe.header("To") + ";tag=tcp"), ("Content-Type", "application/sdp")]
        writer.write(sip.build_response(200, "OK", headers, CAPS))
        await writer.drain()
        manager = sip_endpoint_manager(trunks.hass)
        binding, = registrar.registered_contacts("caps")
        async with asyncio.TaskGroup() as group:
            sending = group.create_task(manager.async_message(binding, b"z"*1600, active=lambda: True))
            message = await asyncio.wait_for(read_stream_message(reader), 2)
            assert message.method == "MESSAGE" and message.body == b"z"*1600
            assert not message.header("Contact")
            assert await manager.async_message(binding, b"overlap", active=lambda: True) == 491
            headers = [(key, message.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
            headers.append(("To", message.header("To") + ";tag=accepted"))
            writer.write(sip.build_response(202, "Accepted", headers))
            await writer.drain()
        assert sending.result() == 202
        assert not trunks.calls.sessions and not manager._messaging
        assert len(manager.tcp_server._tcp_writers) == 1
    finally:
        writer.close()
        await writer.wait_closed()


async def test_renewal_keeps_the_same_authenticated_delivery(messaging):
    wire = messaging
    original, = wire.registrar.registered_contacts("outbound-phone")
    task = asyncio.create_task(deliver(wire, message="Refresh while waiting"))
    try:
        initial, _ = await wire.a.receive("MESSAGE")
        renewed = await register_phone(wire, outbound=False, discover=False, cseq=3)
        assert renewed is not original
        assert renewed.flow_key == original.flow_key
        assert renewed.capability_generation == original.capability_generation
        repeated, address = await wire.a.receive("MESSAGE")
        assert repeated.header("Call-ID") == initial.header("Call-ID")
        assert repeated.header("Via") == initial.header("Via")
        wire.a.respond(repeated, address)
        assert (await task)["accepted"] == 1
        assert not wire.manager._messaging
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_rejected_sip_message_does_not_create_history(messaging):
    wire = messaging
    task = asyncio.create_task(deliver(wire, message="Declined delivery"))
    try:
        request, address = await wire.a.receive("MESSAGE")
        headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers.append(("To", request.header("To") + ";tag=rejected"))
        wire.a.transport.sendto(sip.build_response(480, "Temporarily Unavailable", headers), address)
        with pytest.raises(ServiceValidationError, match="480"):
            await task
        assert wire.lab.runtime.services.get("message_history") is None
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_removed_sip_account_cannot_call_or_refresh_over_its_open_tcp_flow(trunks):
    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from .test_sip_capabilities_ha import authorized_register, read_stream_message, CAPS, build_digest_authorization

    registrar = sip_registrar(trunks.hass)
    registrar.enabled = True
    registrar.update_accounts([SipAccount("caps", "Caps", "fixture-only")])
    reader, writer = await asyncio.open_connection("127.0.0.1", trunks.runtime.transport_config["sip_port"])
    try:
        request = authorized_register(registrar, transport="TCP")
        writer.write(sip.build_request(request.method, request.uri, request.headers, request.body))
        await writer.drain()
        messages = [await read_stream_message(reader), await read_stream_message(reader)]
        assert next(row for row in messages if row.is_response).status_code == 200
        probe = next(row for row in messages if row.is_request)
        headers = [(key, probe.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
        headers += [("To", probe.header("To") + ";tag=tcp"), ("Content-Type", "application/sdp")]
        writer.write(sip.build_response(200, "OK", headers, CAPS))
        await writer.drain()
        assert registrar.registered_contacts("caps")
        uri = "sip:bedroom0@127.0.0.1"
        auth = build_digest_authorization(challenge_header=registrar._challenge()[1],
            username="caps", password="fixture-only", method="INVITE", uri=uri)
        refresh = authorized_register(registrar, transport="TCP", cseq=2)
        registrar.update_accounts([])
        assert not registrar.registered_contacts("caps")
        headers = [("Via", "SIP/2.0/TCP 127.0.0.1:41000;branch=z9hG4bK-removed;rport"),
                   ("From", request.header("From")), ("To", f"<{uri}>"),
                   ("Call-ID", "removed-line"), ("CSeq", "1 INVITE"),
                   ("Contact", request.header("Contact")), ("Authorization", auth),
                   ("Content-Type", "application/sdp")]
        writer.write(sip.build_request("INVITE", uri, headers, CAPS))
        await writer.drain()
        invite = await asyncio.wait_for(read_stream_message(reader), 2)
        assert invite.status_code in (401, 403)
        writer.write(sip.build_request(refresh.method, refresh.uri, refresh.headers, refresh.body))
        await writer.drain()
        renewed = await asyncio.wait_for(read_stream_message(reader), 2)
        assert renewed.status_code in (401, 403)
        assert not registrar.registered_contacts("caps")
        assert not trunks.calls.sessions
    finally:
        writer.close()
        await writer.wait_closed()


async def test_message_without_registered_contacts_explains_requirement(messaging):
    owner = messaging.registrar
    binding, = owner.registered_contacts("outbound-phone")
    assert owner.remove_contact(binding.flow_key)
    with pytest.raises(ServiceValidationError) as failure:
        await deliver(messaging, message="No current receiver")
    assert failure.value.translation_key == "message_no_sip_client"
