"""Independent wire and pre-send failures for the shared application sender."""

import errno

from .sip_peer_sockets import reserve_udp_tcp_sockets
from .voip_phase1_support import asyncio, audio_format, sip, sip_endpoint, sip_listener, unittest, patch
from custom_components.voip_stack.core.sip_auth import SipDigestCredentials, verify_digest_authorization
from custom_components.voip_stack.core.sip_dialog import SubscriptionDialog
from custom_components.voip_stack.drivers.sip import sip_server_dialogs


class FollowUpTransportTest(unittest.IsolatedAsyncioTestCase):
    async def setup_peer(self, *, body=b"state", uri_transport="udp"):
        queue = asyncio.Queue()

        class Peer(asyncio.DatagramProtocol):
            def datagram_received(self, raw, address):
                queue.put_nowait((sip.parse_message(raw), address, raw))

        # A challenge may switch the same SIP destination from UDP to TCP.
        udp_sock, self.tcp_sock = reserve_udp_tcp_sockets()
        self.addCleanup(self.tcp_sock.close)
        transport, _ = await asyncio.get_running_loop().create_datagram_endpoint(Peer, sock=udp_sock)
        self.addCleanup(transport.close)
        port = transport.get_extra_info("sockname")[1]
        manager = sip_endpoint.SipEndpointManager(host="127.0.0.1", port=0, local_ip="127.0.0.1",
            local_rtp_port=41000, supported_formats=[audio_format.AudioFormat(16000)], on_invite=lambda _: None)
        self.assertTrue(await manager.start())
        request = sip.parse_message(sip.build_request("SUBSCRIBE", "sip:desk@127.0.0.1", [
            ("From", "<sip:watcher@127.0.0.1>;tag=watcher"), ("To", "<sip:desk@127.0.0.1>"),
            ("Contact", f"<sip:watcher@127.0.0.1:{port};transport={uri_transport}>"),
            ("Call-ID", "transport-boundary"), ("CSeq", "1 SUBSCRIBE")]))
        state = SubscriptionDialog.from_request(request, "notifier")
        result = sip_listener.SipRequestResult(to_tag="notifier", follow_up_dialog=state,
            follow_up_credentials=SipDigestCredentials("watcher", "test-only"),
            follow_up=sip_listener.SipFollowUpRequest(method="NOTIFY", cseq=state.next_cseq(),
                headers=(("Event", "presence"), ("Subscription-State", "active;expires=60")), body=body))
        self.addAsyncCleanup(manager.stop)
        return manager, transport, queue, port, request, state, result

    @staticmethod
    def answer(request, status=200, extra=()):
        return sip.build_response(status, "OK" if status == 200 else "Authentication required",
            [(name, request.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")] + list(extra))

    async def test_targeted_snom_sync_uses_exact_event_and_registered_udp_or_tcp_flow(self):
        manager, udp, queue, port, _, _, _ = await self.setup_peer()
        for protocol in ("UDP", "TCP"):
            with self.subTest(protocol=protocol):
                reader = writer = None
                address = ("127.0.0.1", port)
                if protocol == "TCP":
                    bound = manager.tcp_server.server.sockets[0].getsockname()
                    reader, writer = await asyncio.open_connection(*bound)
                    self.addCleanup(writer.close)
                    address = writer.get_extra_info("sockname")
                    writer.write(b"\r\n\r\n")
                    await writer.drain()
                    await asyncio.wait_for(reader.readexactly(2), 1)
                sent = []
                uri = f"sip:office@{address[0]}:{address[1]};transport={protocol.lower()}"
                task = asyncio.create_task(manager.async_snom_check_sync(uri, address, protocol,
                    active=lambda: True, on_sent=lambda: sent.append(True), timeout=1))
                try:
                    if reader:
                        raw = await asyncio.wait_for(sip_listener._read_sip_stream_message(reader), 1)
                        request = sip.parse_message(raw)
                    else:
                        request, target, _raw = await asyncio.wait_for(queue.get(), 1)
                    self.assertEqual((request.method, request.uri, request.header("Event"), request.body),
                        ("NOTIFY", uri, "check-sync;reboot=false", b""))
                    self.assertEqual(request.header("Subscription-State"), "terminated")
                    self.assertEqual(request.header("CSeq"), "1 NOTIFY")
                    if writer:
                        writer.write(self.answer(request))
                        await writer.drain()
                    else:
                        udp.sendto(self.answer(request), target)
                    self.assertEqual((await task).status_code, 200)
                    self.assertEqual(sent, [True])
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    if writer:
                        writer.close()
                        await writer.wait_closed()

    async def test_tcp_ingress_does_not_override_an_ordinary_udp_contact(self):
        manager, udp, queue, port, request, _, result = await self.setup_peer()
        task = asyncio.create_task(manager.tcp_server.endpoint._send_application_follow_up(
            request, ("127.0.0.1", port + 1), result))
        try:
            notification, address, raw = await asyncio.wait_for(queue.get(), 1)
            self.assertIn("SIP/2.0/UDP", notification.header("Via"))
            self.assertLessEqual(len(raw), 1300)
            self.assertEqual(notification.uri, f"sip:watcher@127.0.0.1:{port};transport=udp")
            udp.sendto(self.answer(notification), address)
            self.assertEqual((await task).status_code, 200)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_authorization_crossing_threshold_keeps_ids_and_uses_tcp(self):
        for status in (401, 407):
            with self.subTest(status=status):
                manager, udp, queue, port, request, state, result = await self.setup_peer()
                received = asyncio.get_running_loop().create_future()
                writers, handlers = [], set()

                async def target(reader, writer):
                    handlers.add(asyncio.current_task())
                    writers.append(writer)
                    try:
                        raw = await sip_listener._read_sip_stream_message(reader)
                        notification = sip.parse_message(raw)
                        verify_digest_authorization(
                            authorization_header=notification.header("Authorization" if status == 401 else "Proxy-Authorization"),
                            username="watcher", password="test-only", method="NOTIFY",
                            uri=notification.uri, realm="watcher", nonce=nonce)
                        writer.write(self.answer(notification))
                        await writer.drain()
                        received.set_result((notification, raw))
                        await reader.read()
                    finally:
                        handlers.discard(asyncio.current_task())
                        writer.close()
                        await writer.wait_closed()

                server = await asyncio.start_server(target, sock=self.tcp_sock)
                task = asyncio.create_task(manager.udp_server.endpoint._send_application_follow_up(
                    request, ("127.0.0.1", port), result))
                try:
                    first, address, raw = await asyncio.wait_for(queue.get(), 1)
                    self.assertLessEqual(len(raw), 1300)
                    nonce = "opaque" * 190
                    challenge = "WWW-Authenticate" if status == 401 else "Proxy-Authenticate"
                    udp.sendto(self.answer(first, status, [(challenge,
                        f'Digest realm="watcher", nonce="{nonce}", qop="auth"')]), address)
                    retry, retried_raw = await asyncio.wait_for(asyncio.shield(received), 2)
                    self.assertGreater(len(retried_raw), 1300)
                    self.assertIn("SIP/2.0/TCP", retry.header("Via"))
                    self.assertIn("transport=tcp", retry.header("Contact"))
                    self.assertEqual(retry.uri, first.uri)
                    self.assertEqual(retry.body, first.body)
                    for name in ("Call-ID", "From", "To", "Route"):
                        self.assertEqual(retry.header(name), first.header(name))
                    self.assertEqual(sip.parse_cseq(retry.header("CSeq")).number, 2)
                    self.assertIn(nonce, retry.header("Authorization" if status == 401 else "Proxy-Authorization"))
                    self.assertEqual((await task).status_code, 200)
                    self.assertEqual(state.local_cseq, 3)
                    self.assertTrue(queue.empty())
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    await manager.stop()
                    for writer in writers:
                        writer.close()
                    await asyncio.gather(*handlers, return_exceptions=True)
                    server.close()
                    await server.wait_closed()

    async def test_only_pre_send_refusal_permits_udp_fallback(self):
        for mode in ("refused", "timeout", "explicit_tcp"):
            with self.subTest(mode=mode):
                manager, udp, queue, port, request, _, result = await self.setup_peer(
                    body=b"large" * 300, uri_transport="tcp" if mode == "explicit_tcp" else "udp")
                endpoint = manager.udp_server.endpoint
                tcp = manager.tcp_server.endpoint
                async def timeout(*_args):
                    raise TimeoutError("independent setup deadline")
                context = patch.object(tcp, "request_route", timeout) if mode == "timeout" else patch.object(tcp, "request_route", tcp.request_route)
                with context:
                    task = asyncio.create_task(endpoint._send_application_follow_up(request, ("127.0.0.1", port), result))
                    try:
                        if mode == "refused":
                            notification, address, raw = await asyncio.wait_for(queue.get(), 2)
                            self.assertGreater(len(raw), 1300)
                            self.assertIn("SIP/2.0/UDP", notification.header("Via"))
                            udp.sendto(self.answer(notification), address)
                            self.assertEqual((await task).status_code, 200)
                        else:
                            with self.assertRaises(TimeoutError if mode == "timeout" else OSError) as raised:
                                await task
                            if mode == "explicit_tcp":
                                self.assertEqual(raised.exception.errno, errno.ECONNREFUSED)
                            self.assertTrue(queue.empty())
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        await manager.stop()
                self.assertFalse(endpoint._client_transaction_responses)
                self.assertFalse(tcp._client_transaction_responses)

    async def test_unanswered_tcp_request_never_falls_back_to_udp(self):
        manager, _, queue, port, request, _, result = await self.setup_peer(body=b"large" * 300)
        received = asyncio.get_running_loop().create_future()
        handlers, writers = set(), []

        async def target(reader, writer):
            handlers.add(asyncio.current_task())
            writers.append(writer)
            try:
                raw = await sip_listener._read_sip_stream_message(reader)
                received.set_result(sip.parse_message(raw))
                await reader.read()
            finally:
                handlers.discard(asyncio.current_task())
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(target, sock=self.tcp_sock)
        try:
            with patch.object(sip_server_dialogs, "_INVITE_2XX_TIMEOUT", .5):
                response = await manager.udp_server.endpoint._send_application_follow_up(
                    request, ("127.0.0.1", port), result)
            self.assertIsNone(response)
            self.assertTrue(received.done())
            self.assertIn("SIP/2.0/TCP", received.result().header("Via"))
            self.assertTrue(queue.empty())
            self.assertEqual(len(writers), 1)
        finally:
            await manager.stop()
            for writer in writers:
                writer.close()
            await asyncio.gather(*handlers, return_exceptions=True)
            server.close()
            await server.wait_closed()

    async def test_delivered_notify_eof_never_replays_its_transaction(self):
        manager, _, queue, port, request, _, result = await self.setup_peer(body=b"large" * 300)
        attempts, handlers = [], set()

        async def close_before_response(reader, writer):
            handlers.add(asyncio.current_task())
            try:
                attempts.append(await sip_listener._read_sip_stream_message(reader))
            finally:
                handlers.discard(asyncio.current_task())
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(close_before_response, sock=self.tcp_sock)
        try:
            with self.assertRaises(ConnectionError):
                await asyncio.wait_for(manager.udp_server.endpoint._send_application_follow_up(
                    request, ("127.0.0.1", port), result), 2)
            # The peer read the complete request before closing. Delivery is
            # uncertain; RFC 3261 18.1.1 does not permit transport-level replay.
            self.assertEqual(len(attempts), 1)
            self.assertTrue(queue.empty())
        finally:
            await manager.stop()
            await asyncio.gather(*handlers, return_exceptions=True)
            server.close()
            await server.wait_closed()

    async def test_local_tcp_reader_timeout_does_not_reopen_notify(self):
        manager, _, queue, port, request, _, result = await self.setup_peer(body=b"large" * 300)
        manager.tcp_server.initial_message_timeout = .05
        attempts, handlers, writers = [], set(), []

        async def silent_peer(reader, writer):
            handlers.add(asyncio.current_task())
            writers.append(writer)
            try:
                attempts.append(await sip_listener._read_sip_stream_message(reader))
                await reader.read()
            finally:
                handlers.discard(asyncio.current_task())
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(silent_peer, sock=self.tcp_sock)
        try:
            with patch.object(sip_server_dialogs, "_INVITE_2XX_TIMEOUT", .5):
                response = await manager.udp_server.endpoint._send_application_follow_up(
                    request, ("127.0.0.1", port), result)
            self.assertIsNone(response)
            self.assertEqual(len(attempts), 1)
            self.assertTrue(queue.empty())
        finally:
            await manager.stop()
            for writer in writers:
                writer.close()
            await asyncio.gather(*handlers, return_exceptions=True)
            server.close()
            await server.wait_closed()

    async def test_pre_send_closed_tcp_flow_reopens_same_target_without_duplicate_delivery(self):
        manager, _, udp_queue, port, request, _, result = await self.setup_peer(uri_transport="tcp")
        handlers, received = set(), []
        connections = []

        async def target(reader, writer):
            handlers.add(asyncio.current_task())
            connections.append(writer)
            try:
                raw = await sip_listener._read_sip_stream_message(reader)
                if raw is not None:
                    received.append(raw)
                    writer.write(self.answer(sip.parse_message(raw)))
                    await writer.drain()
                    await reader.read()
            finally:
                handlers.discard(asyncio.current_task())
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(target, sock=self.tcp_sock)
        endpoint = manager.tcp_server.endpoint
        original = endpoint.request_route
        route_calls = []

        async def close_first_flow(uri, source):
            address = await original(uri, source)
            route_calls.append(address)
            if len(route_calls) == 1:
                manager.tcp_server._writers[address].close()
            return address

        try:
            with patch.object(endpoint, "request_route", close_first_flow):
                answer = await manager.udp_server.endpoint._send_application_follow_up(
                    request, ("127.0.0.1", port), result)
            self.assertEqual(answer.status_code, 200)
            self.assertEqual(route_calls, [("127.0.0.1", port)] * 2)
            self.assertEqual(len(received), 1)
            self.assertEqual(len(connections), 2)
            self.assertTrue(udp_queue.empty())
        finally:
            await manager.stop()
            for writer in connections:
                writer.close()
            await asyncio.gather(*handlers, return_exceptions=True)
            server.close()
            await server.wait_closed()

    async def test_closed_flow_does_not_fail_another_pending_transaction(self):
        manager, _, _, _, _, _, _ = await self.setup_peer()
        close_first, release_second = asyncio.Event(), asyncio.Event()
        received = [asyncio.Event(), asyncio.Event()]
        handlers = set()

        async def serve(index, reader, writer):
            handlers.add(asyncio.current_task())
            try:
                request = sip.parse_message(await sip_listener._read_sip_stream_message(reader))
                received[index].set()
                await (close_first if index == 0 else release_second).wait()
                if index == 1:
                    writer.write(self.answer(request))
                    await writer.drain()
                    await reader.read()
            finally:
                handlers.discard(asyncio.current_task())
                writer.close()
                await writer.wait_closed()

        servers = [await asyncio.start_server(lambda r, w, i=i: serve(i, r, w), "127.0.0.1", 0)
                   for i in range(2)]
        endpoint = manager.tcp_server.endpoint
        tasks = []
        try:
            for server in servers:
                port = server.sockets[0].getsockname()[1]
                uri = sip.SipUri("watcher", "127.0.0.1", port)
                address = await manager.tcp_server._request_route(uri, ("127.0.0.1", 0))
                tasks.append(asyncio.create_task(endpoint.async_options(str(uri), address, timeout=2)))
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in received)), 1)
            close_first.set()
            with self.assertRaises(ConnectionError):
                await tasks[0]
            self.assertFalse(tasks[1].done())
            release_second.set()
            self.assertEqual((await tasks[1]).status_code, 200)
        finally:
            close_first.set()
            release_second.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await manager.stop()
            await asyncio.gather(*handlers, return_exceptions=True)
            for server in servers:
                server.close()
                await server.wait_closed()
