"""Exercise the normal package entry and common media without HA or its adapters."""

from pathlib import Path
import subprocess
import sys
import textwrap


def test_common_call_and_native_media_run_without_home_assistant():
    source = textwrap.dedent(r'''
        import asyncio
        import importlib.abc
        from pathlib import Path
        import socket
        import sys

        forbidden = []

        class NoHost(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if (fullname == "homeassistant" or fullname.startswith("homeassistant.")
                    or fullname == "custom_components.voip_stack.ha"
                    or fullname.startswith("custom_components.voip_stack.ha.")):
                    forbidden.append(fullname)
                    raise AssertionError("Core attempted a host import: " + fullname)

        sys.meta_path.insert(0, NoHost())
        import custom_components.voip_stack as package
        assert Path(package.__file__).resolve() == Path("custom_components/voip_stack/__init__.py").resolve()
        assert package.__spec__ is not None
        from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
        from tests.support.reference_driver import connection_fixture, prepare_connection
        assert "tests.support.module_loader" not in sys.modules

        async def main():
            registry, call, _, left, right, _ = connection_fixture()
            try:
                prepared = await prepare_connection(call, left, right)
                prepared.commit(connected_party="reference")
                await prepared.complete()
                assert prepared.receipt.current and call.answer_committed
                left.port.dispatch(b"native-memory", None)
                assert prepared.relay.received == [b"native-memory"]
                await left.send_dtmf("5", duration_ms=80)
                assert left.port.digits == [("5", 80)]
            finally:
                await registry.shutdown()
            assert left.port.closed and right.port.closed
            assert left.port.closes == right.port.closes == 1

            # Exercise the actual MediaStream binder and both UDP paths. Merely
            # importing its class would miss a local import made during start.
            stream = None
            for attempt in range(32):
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
                if port == 65535:
                    continue
                stream = MediaStream(port)
                try:
                    await stream.start()
                except OSError:
                    await stream.close()
                    continue
                break
            else:
                raise AssertionError("No free native RTP/RTCP pair")
            got_rtp, got_rtcp = asyncio.Event(), asyncio.Event()
            packets = []

            def receive(data, address, *, control=False):
                packets.append((control, data))
                (got_rtcp if control else got_rtp).set()

            attachment = stream.prepare_consumer(object(), receive,
                on_control=lambda data, address: receive(data, address, control=True)).commit()
            peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            peer.setblocking(False)
            try:
                loop = asyncio.get_running_loop()
                await loop.sock_sendto(peer, b"native-rtp", ("127.0.0.1", port))
                await loop.sock_sendto(peer, b"native-rtcp", ("127.0.0.1", port + 1))
                async with asyncio.timeout(2):
                    await asyncio.gather(got_rtp.wait(), got_rtcp.wait())
                assert sorted(packets) == [(False, b"native-rtp"), (True, b"native-rtcp")]
                assert attachment.current
                stream.validate_binding(require_bound=True)
            finally:
                peer.close()
                await stream.close()
            assert stream.closed and not attachment.current
            assert not forbidden, forbidden
            print("common Call, memory media, DTMF, RTP/RTCP and cleanup: no host imports")

        asyncio.run(main())
    ''')
    result = subprocess.run(
        [sys.executable, "-c", source], cwd=Path(__file__).resolve().parents[1],
        text=True, capture_output=True, timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no host imports" in result.stdout
