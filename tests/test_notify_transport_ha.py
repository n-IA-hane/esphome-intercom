"""A UDP subscriber observes application notifications on real UDP/TCP peers."""

from tests.terminal_test_inputs import legacy_intent_for


from .support.sip_policy import configured_registrar_policy

import asyncio
import time
from xml.etree import ElementTree

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_auth import verify_digest_authorization
from custom_components.voip_stack.ha.presentation.call_projection import publish_bridge_projection
from custom_components.voip_stack.ha.composition.sip_events import compose_sip_application
from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount, SipRegistrar, SipRegistration
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha
NS = {"d": "urn:ietf:params:xml:ns:dialog-info"}


async def read_record(reader):
    head = await reader.readuntil(b"\r\n\r\n")
    length = next(int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")
                  if line.lower().startswith(b"content-length:"))
    return head + await reader.readexactly(length)


async def test_notify_transport_failure_logs_reason_and_subscription_identity(lab, caplog):
    from .test_dialog_info_ha import subscribe

    private_password = "diagnostic-password-must-not-be-logged"
    registrar = SipRegistrar(policy=configured_registrar_policy(), enabled=True,
        accounts=[SipAccount("watcher", "Watcher", private_password)], local_ip="127.0.0.1", local_sip_port=5060)
    registrar.registrations["watcher"] = SipRegistration(username="watcher",
        contact_uri="sip:watcher@127.0.0.3:5060", source_host="127.0.0.3", source_port=5060,
        transport="UDP", expires_at=time.time() + 300)
    lab.calls.bind_endpoint_registry(lab.runtime.endpoints)
    lab.runtime.endpoints.update("bedroom0", extension="101")
    methods = compose_sip_application(lab.hass, registrar)
    reason = "SIP TCP flow closed while a transaction was pending"

    async def send(_request, _address, result):
        assert result.follow_up.method == "NOTIFY"
        assert result.follow_up_credentials.password == private_password
        raise ConnectionError(reason)

    try:
        result = await methods.handle(subscribe(call_id="diagnostic-subscription"),
            ("127.0.0.3", 5060), "UDP", send)
        assert result.status == 200
        subscription, = methods.subscriptions.values()
        result.follow_up_scheduler()
        await subscription.notify_task
        records = [record for record in caplog.records if record.name.endswith("drivers.sip.event_methods")
                   and record.getMessage().startswith("SIP subscription ended after transport failure")]
        assert len(records) == 1
        message = records[0].getMessage()
        assert "transport failure (ConnectionError)" in message
        assert reason in message
        for field in ("subscriber=watcher", "subscription_call_id=diagnostic-subscription", "event=dialog", "target=101"):
            assert field in message
        assert private_password not in message
        assert not any(field in message for field in ("Authorization", "Digest", "SUBSCRIBE sip:", "Via:", "Contact:"))
        assert not methods.subscriptions and not methods.notifiers and not methods.subscription_timers
    finally:
        await methods.stop()


@pytest.mark.parametrize("challenge,close_before_200,outbound", [
    pytest.param(401, False, False, id="401"), pytest.param(407, False, False, id="407"),
    pytest.param(401, True, False, id="401-close-before-200"),
    pytest.param(0, False, True, id="authenticated-outbound-udp"),
])
async def test_udp_subscription_large_dialog_notify_uses_owned_tcp_and_keeps_target(lab, challenge, close_before_200, outbound):
    import pytest_socket
    pytest_socket.socket_allow_hosts(["127.0.0.1", "127.0.0.3"])
    loop = asyncio.get_running_loop()
    observed, responses = asyncio.Queue(), asyncio.Queue()
    writers, handlers = [], set()
    challenged = False
    dropped = []
    watcher = "watcher"

    def response(request, transport, *, status=200, contact=False):
        headers = [(key, request.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")]
        if status in (401, 407):
            headers.append(("WWW-Authenticate" if status == 401 else "Proxy-Authenticate",
                            'Digest realm="watcher", nonce="independent", qop="auth"'))
        if contact:
            headers.append(("Contact", f"<sip:{watcher}@127.0.0.3:{port};transport=tcp>"))
        return sip.build_response(status, "OK" if status == 200 else "Authentication required", headers)

    async def stream(reader, writer):
        nonlocal challenged
        handlers.add(asyncio.current_task())
        writers.append(writer)
        try:
            while True:
                raw = await read_record(reader)
                request = sip.parse_message(raw)
                if b"confirmed" in request.body and not challenged:
                    challenged = True
                    writer.write(response(request, "TCP", status=challenge))
                else:
                    if b"confirmed" in request.body:
                        verify_digest_authorization(
                            authorization_header=request.header("Authorization" if challenge == 401 else "Proxy-Authorization"),
                            username=watcher, password="test-only", method="NOTIFY",
                            uri=request.uri, realm="watcher", nonce="independent")
                        if close_before_200 and not dropped:
                            dropped.append(raw)
                            await observed.put((request, "TCP_CLOSED_BEFORE_200", raw))
                            return
                    writer.write(response(request, "TCP", contact=True))
                await writer.drain()
                await observed.put((request, "TCP", raw))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            handlers.discard(asyncio.current_task())
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(stream, "127.0.0.3", 0)
    port = server.sockets[0].getsockname()[1]

    class Datagram(asyncio.DatagramProtocol):
        def connection_made(self, transport):
            self.transport = transport

        def datagram_received(self, raw, address):
            message = sip.parse_message(raw)
            if message.is_response:
                responses.put_nowait(message)
            else:
                self.transport.sendto(response(message, "UDP", contact=outbound), address)
                observed.put_nowait((message, "UDP", raw))

    udp, peer = await loop.create_datagram_endpoint(Datagram, local_addr=("127.0.0.3", port))
    registrar = SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[SipAccount(watcher, "Watcher", "test-only")],
                             local_ip="127.0.0.1", local_sip_port=5060)
    registrar.registrations[watcher] = SipRegistration(username=watcher,
        contact_uri=f"sip:{watcher}@127.0.0.3:{port};transport=udp", source_host="127.0.0.3",
        source_port=port, transport="UDP", expires_at=time.time() + 300, outbound=outbound,
        instance_id="urn:uuid:10000000-0000-4000-8000-000000000001" if outbound else "", reg_id=1 if outbound else 0)
    methods = compose_sip_application(lab.hass, registrar)
    lab.calls.bind_endpoint_registry(lab.runtime.endpoints)
    lab.runtime.endpoints.update("bedroom0", extension="101")
    manager = SipEndpointManager(host="127.0.0.1", port=0, local_ip="127.0.0.1",
        local_rtp_port=41000, supported_formats=[AudioFormat(16000)], on_invite=lambda _: None,
        on_request=methods.handle, request_router=methods)
    assert await manager.start()
    owned_tcp = manager.tcp_server
    target = manager.udp_server.transport.get_extra_info("sockname")
    headers = [("Via", f"SIP/2.0/UDP 127.0.0.3:{port};branch=z9hG4bK-subscribe"),
        ("From", f"<sip:{watcher}@127.0.0.3>;tag=watcher"), ("To", "<sip:101@127.0.0.1>"),
        ("Contact", f"<sip:{watcher}@127.0.0.3:{port};transport=udp>"),
        ("Call-ID", "notify-transport-subscription"), ("CSeq", "1 SUBSCRIBE"),
        ("Event", "dialog"), ("Expires", "300"), ("Accept", "application/dialog-info+xml")]

    async def next_notify():
        return await asyncio.wait_for(observed.get(), 2)

    try:
        udp.sendto(sip.build_request("SUBSCRIBE", "sip:101@127.0.0.1", headers), target)
        accepted = await asyncio.wait_for(responses.get(), 2)
        assert accepted.status_code == 200
        initial, initial_transport, _ = await next_notify()
        assert initial_transport == "UDP"
        assert not ElementTree.fromstring(initial.body).findall("d:dialog", NS)
        # Standard peer identity data keeps the document large even with compact dialog ids.
        peer_display = ("Independent reception desk " * 16).strip()
        lab.runtime.endpoints.update("bedroom1", name=peer_display)
        session = lab.calls.upsert("caller-" + "x" * 180 + "@independent.test", state="connecting",
            owner="router", route_kind="sip", source_endpoint_id="bedroom0",
            dest_endpoint_id="bedroom1", callee=peer_display)
        lab.calls.claim_endpoint(session.call_id, "bedroom0", role="source")
        publish_bridge_projection(lab.hass, session)
        trying, trying_transport, trying_raw = await next_notify()
        assert ElementTree.fromstring(trying.body).find("d:dialog/d:state", NS).text == "proceeding"
        trying_dialog = ElementTree.fromstring(trying.body).find("d:dialog", NS)
        assert len(trying_dialog.attrib["id"]) == 64
        assert trying_dialog.find("d:remote/d:identity", NS).attrib["display"] == peer_display
        assert len(trying_raw) > 1300
        assert trying_transport == ("UDP" if outbound else "TCP")
        if outbound:
            assert not writers
            pinned = next(iter(methods.subscriptions.values())).outbound_flow
            assert pinned is not None and pinned.outbound
            # The peer changed Contact to TCP in its first response. Only this
            # authenticated binding permits the oversized request on UDP.
            assert "transport=tcp" in trying.uri
            lab.calls.transition(session.call_id, state="in_call")
            publish_bridge_projection(lab.hass, session)
            active, protocol, _ = await next_notify()
            assert protocol == "UDP" and b"confirmed" in active.body
            registrar.registrations[watcher].capability_generation = "replacement-binding"
            lab.calls.transition(session.call_id, state="held")
            publish_bridge_projection(lab.hass, session)
            async with asyncio.timeout(2):
                while methods.notifiers:
                    await asyncio.sleep(.001)
            assert not methods.subscriptions and not methods.subscription_timers
            assert observed.empty() and not writers
            headers = [(key, "outbound-recovered" if key == "Call-ID" else value) for key, value in headers]
            udp.sendto(sip.build_request("SUBSCRIBE", "sip:101@127.0.0.1", headers), target)
            accepted = await asyncio.wait_for(responses.get(), 2)
            full, protocol, _ = await next_notify()
            document = ElementTree.fromstring(full.body)
            assert protocol == "UDP" and document.attrib["state"] == "full" and document.attrib["version"] == "0"
            assert document.find("d:dialog/d:state", NS).text == "confirmed"
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "remote_hangup"))
            publish_bridge_projection(lab.hass, session, intent=session.termination_intent)
            idle, protocol, _ = await next_notify()
            assert protocol == "UDP" and not ElementTree.fromstring(idle.body).findall("d:dialog", NS)
            stop = [(key, value) for key, value in headers if key not in {"Via", "To", "CSeq", "Expires"}]
            stop += [("Via", f"SIP/2.0/UDP 127.0.0.3:{port};branch=z9hG4bK-stop"),
                     ("To", accepted.header("To")), ("CSeq", "2 SUBSCRIBE"), ("Expires", "0")]
            udp.sendto(sip.build_request("SUBSCRIBE", "sip:101@127.0.0.1", stop), target)
            assert (await asyncio.wait_for(responses.get(), 2)).status_code == 200
            terminal, protocol, _ = await next_notify()
            assert protocol == "UDP" and terminal.header("Subscription-State").startswith("terminated")
            return
        lab.calls.transition(session.call_id, state="in_call")
        publish_bridge_projection(lab.hass, session)
        challenged_request, challenged_transport, _ = await next_notify()
        confirmed, confirmed_transport, _ = await next_notify()
        if close_before_200:
            assert confirmed_transport == "TCP_CLOSED_BEFORE_200"
            async with asyncio.timeout(2):
                while methods.notifiers:
                    await asyncio.sleep(.001)
            assert not methods.subscriptions and not methods.subscription_timers
            assert not methods.task_failures and observed.empty()
            # Delivery already happened. Recovery is a fresh SUBSCRIBE with
            # a complete snapshot, never a replay of the uncertain NOTIFY.
            challenged = False
            headers = [(key, "notify-transport-recovered" if key == "Call-ID" else value)
                       for key, value in headers]
            udp.sendto(sip.build_request("SUBSCRIBE", "sip:101@127.0.0.1", headers), target)
            recovered = await asyncio.wait_for(responses.get(), 2)
            assert recovered.status_code == 200 and recovered.header("To") != accepted.header("To")
            accepted = recovered
            challenged_request, challenged_transport, _ = await next_notify()
            confirmed, confirmed_transport, _ = await next_notify()
            assert ElementTree.fromstring(confirmed.body).attrib["state"] == "full"
            assert int(ElementTree.fromstring(confirmed.body).attrib["version"]) == 0
            assert len(writers) == 2
        assert challenged_transport == confirmed_transport == "TCP"
        assert ElementTree.fromstring(confirmed.body).find("d:dialog/d:state", NS).text == "confirmed"
        assert ElementTree.fromstring(confirmed.body).find("d:dialog", NS).attrib["id"] == trying_dialog.attrib["id"]
        assert confirmed.uri == challenged_request.uri
        assert sip.parse_cseq(confirmed.header("CSeq")).number > sip.parse_cseq(challenged_request.header("CSeq")).number
        assert confirmed.header("Authorization" if challenge == 401 else "Proxy-Authorization")
        assert "SIP/2.0/TCP" in confirmed.header("Via")
        assert "transport=tcp" in confirmed.header("Contact")
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "remote_hangup"))
        publish_bridge_projection(lab.hass, session, intent=session.termination_intent)
        idle, idle_transport, idle_raw = await next_notify()
        assert len(idle_raw) < 1300
        assert idle_transport == "TCP"
        assert not ElementTree.fromstring(idle.body).findall("d:dialog", NS)
        assert [int(ElementTree.fromstring(message.body).attrib["version"])
                for message in (initial, trying, challenged_request, confirmed, idle)] == (
                    [0, 1, 0, 0, 1] if close_before_200 else [0, 1, 2, 2, 3])
        assert len(methods.subscriptions) == 1
        await asyncio.wait_for(asyncio.gather(*(s.notify_task for s in methods.notifiers.values())), 1)
        assert not methods.notifiers
        for cseq, expires in ((2, 300), (3, 0)):
            refresh = [(key, value) for key, value in headers if key not in {"Via", "To", "CSeq", "Expires"}]
            refresh += [("Via", f"SIP/2.0/UDP 127.0.0.3:{port};branch=z9hG4bK-refresh{cseq}"),
                        ("To", accepted.header("To")), ("CSeq", f"{cseq} SUBSCRIBE"), ("Expires", str(expires))]
            udp.sendto(sip.build_request("SUBSCRIBE", "sip:101@127.0.0.1", refresh), target)
            refreshed = await asyncio.wait_for(responses.get(), 2)
            assert refreshed.status_code == 200 and refreshed.header("To") == accepted.header("To")
            notification, _, _ = await next_notify()
            assert notification.header("Subscription-State").startswith("active" if expires else "terminated")
            assert int(ElementTree.fromstring(notification.body).attrib["version"]) == cseq + (0 if close_before_200 else 2)
            await asyncio.wait_for(asyncio.gather(*(s.notify_task for s in methods.notifiers.values())), 1)
            assert len(methods.subscriptions) == bool(expires)
        assert not methods.notifiers
    finally:
        await methods.stop()
        await manager.stop()
        udp.close()
        for writer in writers:
            writer.close()
        await asyncio.gather(*handlers, return_exceptions=True)
        server.close()
        await server.wait_closed()
        assert not methods.tasks and not methods.subscriptions and not methods.notifiers
        assert not manager.servers
        assert not owned_tcp._client_tasks and not owned_tcp._writers and not owned_tcp._tcp_writers
