"""TCP composition and stream behavior through the production owner APIs."""

import ast
import errno
import importlib
import inspect
import json
from pathlib import Path
import sys
import socket
import types
import pytest

from .voip_phase1_support import asyncio, audio_format, sip, sip_endpoint, sip_listener, recorded_tcp_connections


owner_module = importlib.import_module(sip_listener.__package__ + ".sip_tcp_server")


def test_transport_owner_import_does_not_load_the_request_protocol():
    name = "_isolated_sip_tcp_owner"
    package = types.ModuleType(name)
    package.__path__ = [str(Path(__file__).parents[1] / "custom_components/voip_stack")]
    sys.modules[name] = package
    try:
        module = importlib.import_module(name + ".drivers.sip.sip_tcp_server")
        assert module.SipTcpServer.__module__ == name + ".drivers.sip.sip_tcp_server"
        assert name + ".drivers.sip.sip_listener" not in sys.modules
        assert name + ".drivers.sip.sip_client" not in sys.modules
        assert name + ".drivers.sip.sip_endpoint" not in sys.modules
    finally:
        for key in tuple(sys.modules):
            if key == name or key.startswith(name + "."):
                sys.modules.pop(key)


def test_legacy_constructor_keeps_every_frozen_keyword_and_default():
    baseline = json.loads((Path(__file__).parent / "fixtures/sip_tcp_server_constructor.json").read_text())
    public = inspect.signature(sip_listener.SipTcpServer)
    names = [field["name"] for field in baseline]
    assert [name for name in public.parameters if name in names] == names
    assert set(public.parameters) - set(names) == {
        "codec_policy", "advertised_ip", "ipv6_host", "on_media_rejected"
    }
    assert public.parameters["on_media_rejected"].kind is inspect.Parameter.KEYWORD_ONLY
    assert public.parameters["on_media_rejected"].default is None
    assert public.parameters["ipv6_host"].kind is inspect.Parameter.KEYWORD_ONLY
    assert public.parameters["ipv6_host"].default == ""
    assert public.parameters["advertised_ip"].kind is inspect.Parameter.KEYWORD_ONLY
    assert public.parameters["advertised_ip"].default is None
    assert public.parameters["codec_policy"].default is None
    for field in baseline:
        parameter = public.parameters[field["name"]]
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
        expected = inspect.Parameter.empty if field["default"] is None else ast.literal_eval(field["default"])
        assert parameter.default == expected
    owned = inspect.signature(owner_module.SipTcpServer)
    assert owned.parameters["endpoint_factory"].default is inspect.Parameter.empty
    assert list(owned.parameters) == [*public.parameters, "endpoint_factory"]
    assert issubclass(sip_listener.SipTcpServer, owner_module.SipTcpServer)


def configuration():
    async def invite(_request):
        return sip_listener.SipInviteResult(486, "Busy Here")

    return dict(host="127.0.0.1", port=0, local_ip="127.0.0.1", local_rtp_port=41000,
                supported_formats=[audio_format.AudioFormat(16000, "s16le", 1, 20)], on_invite=invite)


async def test_manager_composes_the_transport_owner_directly():
    manager = sip_endpoint.SipEndpointManager(**configuration(), udp_enabled=False)
    try:
        assert await manager.start()
        assert type(manager.tcp_server) is owner_module.SipTcpServer
        assert isinstance(manager.tcp_server.endpoint, sip_listener.SipUdpEndpoint)
        assert len(manager.tcp_server.endpoints) == 1
    finally:
        await manager.stop()


async def test_one_protocol_handles_fragmented_and_pipelined_requests_on_two_streams():
    created = []

    def factory(**values):
        protocol = sip_listener.SipUdpEndpoint(**values)
        created.append(protocol)
        return protocol

    server = owner_module.SipTcpServer(**configuration(), endpoint_factory=factory)
    assert await server.start()
    port = server.server.sockets[0].getsockname()[1]
    first_reader, first_writer = await asyncio.open_connection("127.0.0.1", port)
    second_reader, second_writer = await asyncio.open_connection("127.0.0.1", port)

    def request(identity):
        return sip.build_request("OPTIONS", "sip:HA@127.0.0.1", [
            ("Via", f"SIP/2.0/TCP 127.0.0.1;branch=z9hG4bK{identity}"),
            ("From", "<sip:probe@127.0.0.1>;tag=probe"), ("To", "<sip:HA@127.0.0.1>"),
            ("Call-ID", identity), ("CSeq", "1 OPTIONS"), ("Max-Forwards", "70"),
        ])

    async def read(reader):
        record = await asyncio.wait_for(sip_listener._read_sip_stream_message(reader), 1)
        assert record is not None
        return sip.parse_message(record)

    try:
        initial = request("split-first")
        first_writer.write(initial[:13])
        await first_writer.drain()
        first_writer.write(initial[13:] + request("pipelined-second"))
        second_writer.write(request("other-stream"))
        await asyncio.gather(first_writer.drain(), second_writer.drain())
        first = [await read(first_reader), await read(first_reader)]
        second = await read(second_reader)
        assert {reply.header("Call-ID") for reply in first} == {"split-first", "pipelined-second"}
        assert second.header("Call-ID") == "other-stream"
        assert all(reply.status_code == 200 for reply in (*first, second))
        assert created == [server.endpoint] and server.endpoints == {server.endpoint}
        assert len(server._client_tasks) == 2
        assert len(server._tcp_writers) == 2
        for writer in server._writers.values():
            sock = writer.get_extra_info("socket")
            assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
            if sys.platform.startswith("linux"):
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 30
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 10
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3
                assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT) == 60000
        await asyncio.wait_for(server.stop(), 1)
        assert await asyncio.wait_for(first_reader.read(), 1) == b""
        assert await asyncio.wait_for(second_reader.read(), 1) == b""
        assert not server._client_tasks and not server._writers and not server._tcp_writers
        assert not server.endpoints and server.endpoint is None
    finally:
        for writer in (first_writer, second_writer):
            writer.close()
        await asyncio.gather(first_writer.wait_closed(), second_writer.wait_closed())
        await server.stop()


@pytest.mark.parametrize("stage", ["cached-route", "send-admission", "healthy-cached-route"])
async def test_completed_notify_then_fin_is_fenced_before_another_send(monkeypatch, tmp_path, stage):
    from custom_components.voip_stack.core.sip_transport import SipResponseMailbox
    from custom_components.voip_stack.drivers.sip.sip_server_state import _SipRequestNotSent

    server = owner_module.SipTcpServer(**configuration(), endpoint_factory=sip_listener.SipUdpEndpoint)
    assert await server.start()
    parked, release = asyncio.Event(), asyncio.Event()
    sent, readers, facts = [], [], {}
    real_read = owner_module._read_sip_stream_message
    real_connect = owner_module.open_sip_tcp_connection
    address = ("127.0.0.1", 5060)
    with recorded_tcp_connections(sent) as writers:
        reader, writer = await asyncio.open_connection(*address)
        readers.append(reader)
        reads = 0

        async def hold_cleanup(current, **kwargs):
            nonlocal reads
            if current is reader:
                reads += 1
                if reads == 2:
                    parked.set()
                    await release.wait()
            return await real_read(current, **kwargs)

        async def connect(*args, **kwargs):
            current, stream = await real_connect(*args, **kwargs)
            readers.append(current)
            return current, stream

        monkeypatch.setattr(owner_module, "_read_sip_stream_message", hold_cleanup)
        monkeypatch.setattr(owner_module, "open_sip_tcp_connection", connect)
        first = sip.SipDialogIds("subscription", "ha", "watcher", 23, "z9hG4bK-first")
        headers = [("Via", "SIP/2.0/TCP 127.0.0.1;branch=" + first.branch),
                   ("From", "<sip:HA@127.0.0.1>;tag=ha"),
                   ("To", "<sip:watcher@127.0.0.1>;tag=watcher"),
                   ("Call-ID", first.call_id), ("CSeq", "23 NOTIFY")]
        reader.feed_data(sip.build_response(200, "OK", headers))
        endpoint = server.endpoint
        mailbox = SipResponseMailbox(lambda message: sip.response_matches_dialog_transaction(
            message, first, "NOTIFY"), flow=writer)
        endpoint._client_transaction_responses[first.branch] = mailbox
        ready = asyncio.get_running_loop().create_future()
        flow_task = server._start_flow(reader, writer, ready)
        assert flow_task is not None
        try:
            assert await ready == address
            response, _ = await mailbox.receive(1)
            assert response.status_code == 200
            endpoint._client_transaction_responses.pop(first.branch)
            await asyncio.wait_for(parked.wait(), 1)
            eof = stage != "healthy-cached-route"
            if eof:
                reader.feed_eof()
            facts = {"received_status": response.status_code, "reader_at_eof": reader.at_eof(),
                     "writer_is_closing": writer.is_closing(), "reader_task_pending": not flow_task.done(),
                     "writer_task_pending": not server._tcp_writers[address].task.done()}
            assert reader.at_eof() is eof and not writer.is_closing() and not flow_task.done()
            if stage == "send-admission":
                second = sip.SipDialogIds("subscription", "ha", "watcher", 24, "z9hG4bK-second")
                second_headers = [(key, "SIP/2.0/TCP 127.0.0.1;branch=" + second.branch if key == "Via"
                                   else "24 NOTIFY" if key == "CSeq" else value) for key, value in headers]
                raw = sip.build_request("NOTIFY", "sip:watcher@127.0.0.1", second_headers)
                with pytest.raises(_SipRequestNotSent):
                    await endpoint._run_client_transaction(raw=raw, addr=address, ids=second,
                        method="NOTIFY", transport="TCP", timeout=1)
                assert sent == []
            else:
                target = sip.parse_sip_uri("sip:watcher@127.0.0.1:5060;transport=tcp")
                assert await server._request_route(target, address) == address
                assert len(writers) == (2 if eof else 1)
                if eof:
                    replacement = server._writers[address]
                    assert replacement is not writer
                    release.set()
                    await flow_task
                    assert server._writers[address] is replacement
        finally:
            facts["opened_connections"] = len(writers)
            facts["written_records"] = len(sent)
            (tmp_path / "notify-fin-witness.json").write_text(json.dumps(facts, indent=2) + "\n")
            release.set()
            for current in readers:
                current.feed_eof()
            await server.stop()


@pytest.mark.parametrize(("stage", "number"), [
    ("socket", errno.EHOSTUNREACH), ("socket", errno.EINVAL), ("dispatch", errno.EHOSTUNREACH),
])
async def test_only_a_lost_socket_route_is_a_normal_tcp_disconnect(monkeypatch, caplog, stage, number):
    from custom_components.voip_stack.core.sip_transport import SipResponseMailbox

    closed = []
    server = owner_module.SipTcpServer(
        **configuration(), endpoint_factory=sip_listener.SipUdpEndpoint,
        on_flow_closed=lambda *args: closed.append(args),
    )
    assert await server.start()
    addr = ("127.0.0.1", 5060)
    try:
        with recorded_tcp_connections([]):
            reader, transport = await asyncio.open_connection(*addr)
            protocol = asyncio.StreamReaderProtocol(reader)
            loop = asyncio.get_running_loop()
            writer = asyncio.StreamWriter(transport, protocol, reader, loop)
            ready = loop.create_future()
            task = server._start_flow(reader, writer, ready)
            assert task and await ready == addr
            waiting = SipResponseMailbox(lambda message: True, flow=writer)
            server.endpoint._client_transaction_responses["pending"] = waiting
            error = OSError(number, stage)
            if stage == "socket":
                # asyncio delivers the same exception to the reader and wait_closed().
                protocol.connection_lost(error)
            else:
                def fail_dispatch(*args, **kwargs):
                    raise error

                monkeypatch.setattr(server.endpoint, "submit_datagram", fail_dispatch)
                reader.feed_data(sip.build_request("OPTIONS", "sip:HA@127.0.0.1", [
                    ("Via", "SIP/2.0/TCP 127.0.0.1;branch=z9hG4bKprobe"),
                    ("From", "<sip:probe@127.0.0.1>;tag=probe"), ("To", "<sip:HA@127.0.0.1>"),
                    ("Call-ID", "probe"), ("CSeq", "1 OPTIONS"), ("Max-Forwards", "70"),
                ]))
                protocol.connection_lost(None)
            result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
            assert writer.is_closing() and closed == [(*addr, "TCP")]
            assert not server._client_tasks and not server._writers and not server._tcp_writers
            if stage == "socket" and number == errno.EHOSTUNREACH:
                assert result is None
                assert "SIP TCP flow failed" not in caplog.text
                with pytest.raises(OSError) as exc:
                    await waiting.receive(1)
                assert exc.value is error
            else:
                assert result is error
                assert "SIP TCP flow failed" in caplog.text
    finally:
        await server.stop()
