"""Exact outbound retirement, witnessed at an independent real UDP peer.

Each case saves the original peer datagrams with endpoints and transaction
identity. This is observation at the peer socket, not a tcpdump capture.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import json
from pathlib import Path
import socket
import time

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.configuration.config import entry_transport_config
from custom_components.voip_stack.core import rtp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.media.ports import RtpPortReservation
from custom_components.voip_stack.pbx.dial.dial_fork import LegCloseMode
from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx.call.session import CallLeg, CallSession
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.drivers.sip.dial_participant import (
    group_leg_closer,
    group_leg_observer,
)
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

pytestmark = pytest.mark.ha

Address = tuple[str, int]
Transaction = tuple[str, str, str]


def transaction(message: sip.SipMessage) -> Transaction:
    """Distinguish a retransmission from another request in the same dialog."""
    return (
        message.header("Call-ID"),
        message.header("CSeq"),
        sip.parse_via(message.header("Via")).branch,
    )


@dataclass(frozen=True)
class ReceivedDatagram:
    raw: bytes
    message: sip.SipMessage
    address: Address


class RetirementPeer(asyncio.DatagramProtocol):
    """Supply only SIP peer responses; the real PBX owns every local action."""

    def __init__(self, media_port: int) -> None:
        self.media_port = media_port
        self.messages: asyncio.Queue[ReceivedDatagram] = asyncio.Queue()
        self.invites: dict[Transaction, ReceivedDatagram] = {}
        self.final_invites: set[Transaction] = set()
        self.answered_terminal: set[Transaction] = set()
        self.terminal: list[ReceivedDatagram] = []
        self.trace: list[dict[str, object]] = []
        self.errors: list[Exception] = []
        self.finishing = False
        self.closed = asyncio.Event()

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport
        self.address = transport.get_extra_info("sockname")[:2]

    def connection_lost(self, error: Exception | None) -> None:
        if error is not None:
            self.errors.append(error)
        self.closed.set()

    def record(self, raw: bytes, source: Address, destination: Address, direction: str) -> None:
        message = sip.parse_message(raw)
        self.trace.append({
            "ordinal": len(self.trace),
            "monotonic_ns": time.monotonic_ns(),
            "direction": direction,
            "source": source,
            "destination": destination,
            "method": message.method,
            "status": message.status_code,
            "call_id": message.header("Call-ID"),
            "cseq": message.header("CSeq"),
            "via_branch": sip.parse_via(message.header("Via")).branch,
            "original_datagram_base64": base64.b64encode(raw).decode("ascii"),
        })

    def respond(self, received: ReceivedDatagram, status: int, reason: str, *, audio: bool = False) -> None:
        request = received.message
        to = request.header("To")
        if ";tag=" not in to:
            to += ";tag=retirement-peer"
        headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
        headers.append(("To", to))
        body = b""
        if audio:
            headers.extend((
                ("Contact", f"<sip:peer@{self.address[0]}:{self.address[1]}>"),
                ("Content-Type", "application/sdp"),
            ))
            body = (
                "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=Retirement peer\r\n"
                "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
                f"m=audio {self.media_port} RTP/AVP 96\r\n"
                "a=rtpmap:96 L16/16000/1\r\na=ptime:20\r\na=sendrecv\r\n"
            ).encode()
        raw = sip.build_response(status, reason, headers, body)
        self.transport.sendto(raw, received.address)
        self.record(raw, self.address, received.address, "peer_to_client")
        if request.method == "INVITE" and status >= 200:
            self.final_invites.add(transaction(request))
        elif request.method in {"CANCEL", "BYE"} and status >= 200:
            self.answered_terminal.add(transaction(request))

    def datagram_received(self, raw: bytes, address: Address) -> None:
        try:
            self.record(bytes(raw), address, self.address, "client_to_peer")
            received = ReceivedDatagram(bytes(raw), sip.parse_message(raw), address)
            self.messages.put_nowait(received)
            if received.message.method == "INVITE":
                self.invites[transaction(received.message)] = received
                self.respond(received, 487 if self.finishing else 180,
                             "Request Terminated" if self.finishing else "Ringing")
            elif received.message.method in {"CANCEL", "BYE"}:
                self.terminal.append(received)
                if self.finishing:
                    self.respond(received, 200, "OK")
                    self.finish_pending()
        except Exception as error:
            self.errors.append(error)

    async def receive(self, method: str) -> ReceivedDatagram:
        async with asyncio.timeout(3):
            while True:
                received = await self.messages.get()
                if received.message.method == method:
                    return received

    def finish_pending(self) -> None:
        """Allow real owners to drain even after a failed test assertion."""
        self.finishing = True
        for received in self.terminal:
            if transaction(received.message) not in self.answered_terminal:
                self.respond(received, 200, "OK")
        for key, received in self.invites.items():
            if key not in self.final_invites:
                self.respond(received, 487, "Request Terminated")

    def save(self, path: Path) -> None:
        path.write_text(json.dumps({
            "observation_scope": (
                "Original datagrams delivered to the independent UDP peer socket, "
                "and original responses sent by its UDP transport. Not tcpdump."
            ),
            "datagrams": self.trace,
        }, indent=2) + "\n")


@dataclass
class ReservationReleaseObservation:
    """Observe one real inventory without replacing its allocation or release."""

    release_calls: int = 0
    allocation_releases: int = 0


class ObservedClient(SipCallClient):
    """Observe public cleanup calls without replacing their SIP implementation."""

    def __init__(self, reservation: RtpPortReservation, call_id: str,
                 cleanup_error: Exception | None = None) -> None:
        super().__init__(
            local_ip="127.0.0.1", local_name="retirement-candidate", local_sip_port=0,
            local_rtp_port=reservation.ports[0], media_reservation=reservation,
            call_id=call_id, supported_formats=[AudioFormat(16000, frame_ms=20)],
            include_common_codecs=False,
        )
        self.terminate_calls = 0
        self.close_calls = 0
        self.cleanup_error = cleanup_error

    async def terminate(self, timeout: float = 1.5) -> str:
        self.terminate_calls += 1
        return await super().terminate(timeout)

    async def close(self) -> None:
        self.close_calls += 1
        await super().close()
        if self.cleanup_error is not None:
            raise self.cleanup_error


@dataclass
class RetirementRig:
    hass: HomeAssistant
    runtime: VoipStackRuntime
    session: CallSession
    peer: RetirementPeer
    media_peer: socket.socket
    attempts: list[OutboundLeg] = field(default_factory=list)
    waiters: list[asyncio.Task[None]] = field(default_factory=list)
    releases: dict[RtpPortReservation, ReservationReleaseObservation] = field(
        default_factory=dict
    )

    def prepare(self, call_id: str = "outbound-retirement", *,
                ports: tuple[int, ...] | None = None,
                cleanup_error: Exception | None = None) -> OutboundLeg:
        reservation = (
            self.runtime.rtp_port_pool.admit(ports)
            if ports is not None
            else reserve_rtp_ports(self.hass)
        )
        self.releases[reservation] = ReservationReleaseObservation()
        reservation.bind_audio_sockets()
        client = ObservedClient(reservation, call_id, cleanup_error)
        attempt = OutboundLeg("peer", sip.parse_sip_uri("sip:peer@127.0.0.1"),
                              client, reservation, endpoint_id="retirement-account")
        self.attempts.append(attempt)
        return attempt

    async def ring(self, attempt: OutboundLeg, *, publish: bool) -> ReceivedDatagram:
        result = await attempt.client.invite(target="peer", remote_host="127.0.0.1",
                                            remote_sip_port=self.peer.address[1], timeout=3)
        assert result == "ringing"
        invite = await self.peer.receive("INVITE")
        if publish:
            self.publish(attempt, "ringing")
        return invite

    def publish(self, attempt: OutboundLeg, state: str) -> CallLeg:
        observer = group_leg_observer(self.runtime.sip, self.session)
        observer(attempt, state)
        leg = self.session.legs[attempt.client.dialog_ids.call_id]
        assert leg.driver is not None and leg.driver.current()
        return leg

    def close(self, attempt: OutboundLeg) -> asyncio.Task[None]:
        closer = group_leg_closer(self.runtime.sip, self.session)
        waiter = asyncio.create_task(closer(attempt, LegCloseMode.CANCEL_OR_BYE))
        self.waiters.append(waiter)
        return waiter


@pytest.fixture
async def retirement_rig(
    hass: HomeAssistant,
    socket_enabled,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Compose real Call/SIP/lease owners and an independently controlled peer."""
    entry = MockConfigEntry(domain="voip_stack", version=7, minor_version=7,
        data=initialize_duration_config({"advertise_host": "127.0.0.1"}))
    entry.add_to_hass(hass)
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    endpoints = EndpointRegistry()
    runtime = entry.runtime_data = VoipStackRuntime(
        transport_config=entry_transport_config(entry), assist_config={}, trunk_config={},
        endpoints=endpoints, phones=PhoneAdapterRegistry(hass, endpoints), sip=calls,
    )
    compose_call_runtime(hass, runtime)
    session = calls.upsert("retirement-call", state="ringing", owner="forward")
    media_peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media_peer.bind(("127.0.0.1", 0))
    media_peer.setblocking(False)
    transport, peer = await hass.loop.create_datagram_endpoint(
        lambda: RetirementPeer(media_peer.getsockname()[1]), local_addr=("127.0.0.1", 0))
    rig = RetirementRig(hass, runtime, session, peer, media_peer)
    native_release = RtpPortReservation.release

    def observe_release(reservation: RtpPortReservation) -> None:
        observation = rig.releases.get(reservation)
        if observation is not None:
            observation.release_calls += 1
            if not reservation.released:
                observation.allocation_releases += 1
        native_release(reservation)

    monkeypatch.setattr(RtpPortReservation, "release", observe_release)
    try:
        yield rig
    finally:
        peer.finish_pending()
        for attempt in rig.attempts:
            rig.close(attempt)
        await asyncio.gather(*rig.waiters, return_exceptions=True)
        await runtime.services.shutdown(calls)
        peer.save(tmp_path / "sip-wire-witness.json")
        transport.close()
        await peer.closed.wait()
        media_peer.close()
        assert not peer.errors
        assert not calls.sessions and not calls.leg_index and not calls.media_legs
        assert not calls.endpoint_claims_snapshot()
        assert not runtime.rtp_port_pool.snapshot().used_ports
        assert not runtime.rtp_port_pool.snapshot().lease_counts
        assert not session.tasks and not session.cleanup_tasks and not session.resources


def reserved_sockets(attempt: OutboundLeg) -> tuple[socket.socket, ...]:
    sockets = tuple(attempt.ports.audio_socket(port + delta)
                    for port in attempt.ports.ports for delta in (0, 1))
    assert all(stream is not None and stream.fileno() >= 0 for stream in sockets)
    return sockets


@pytest.mark.parametrize("published", [False, True], ids=["unpublished", "published"])
async def test_late_200_retirement_joins_one_wire_transaction(retirement_rig, published):
    rig = retirement_rig
    attempt = rig.prepare()
    streams = reserved_sockets(attempt)
    invite = await rig.ring(attempt, publish=published)
    leg = rig.session.legs.get(attempt.client.dialog_ids.call_id)
    first, second = rig.close(attempt), rig.close(attempt)
    cancel = await rig.peer.receive("CANCEL")
    first.cancel()
    await asyncio.sleep(0)
    assert not first.done() and not second.done()
    assert attempt.client.terminate_calls == 1
    assert cancel.message.uri == invite.message.uri
    assert cancel.message.header("Via") == invite.message.header("Via")
    assert cancel.message.header("Call-ID") == invite.message.header("Call-ID")
    assert sip.parse_cseq(cancel.message.header("CSeq")).number == sip.parse_cseq(
        invite.message.header("CSeq")).number
    rig.peer.respond(cancel, 200, "OK")
    rig.peer.respond(invite, 200, "OK", audio=True)
    ack = await rig.peer.receive("ACK")
    bye = await rig.peer.receive("BYE")
    assert ack.message.header("Call-ID") == invite.message.header("Call-ID")
    assert sip.parse_cseq(ack.message.header("CSeq")).number == sip.parse_cseq(
        invite.message.header("CSeq")).number
    assert ack.message.header("To") == bye.message.header("To")
    assert ";tag=retirement-peer" in ack.message.header("To")
    assert sip.parse_cseq(bye.message.header("CSeq")).number > sip.parse_cseq(
        invite.message.header("CSeq")).number
    # Withhold the first BYE response: observe a real retransmission rather
    # than treating two received datagrams as two independent requests.
    repeated = await rig.peer.receive("BYE")
    assert repeated.raw == bye.raw and repeated.address == bye.address
    assert transaction(repeated.message) == transaction(bye.message)
    assert not first.done() and not second.done()
    assert not attempt.ports.released and all(stream.fileno() >= 0 for stream in streams)
    if leg is not None:
        assert not leg.closed and rig.session.legs[leg.leg_id] is leg
    rig.peer.respond(repeated, 200, "OK")
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError) and results[1] is None
    await rig.close(attempt)
    assert attempt.client.terminate_calls == 1 and attempt.client.close_calls == 1
    assert rig.releases[attempt.ports].allocation_releases == 1
    assert all(stream.fileno() == -1 for stream in streams)
    assert attempt.client.transport is None and attempt.client.dialog is None
    assert attempt.client.dialog_ids.call_id not in rig.session.legs
    assert attempt.client.dialog_ids.call_id not in rig.runtime.sip.leg_index
    if leg is not None:
        assert leg.closed and attempt.retirement.participant is leg
    byes = [item for item in rig.peer.terminal if item.message.method == "BYE"]
    assert len(byes) >= 2 and {transaction(item.message) for item in byes} == {transaction(bye.message)}
    assert all(item.raw == bye.raw for item in byes)
    assert not rig.runtime.rtp_port_pool.snapshot().used_ports
    assert not rig.runtime.rtp_port_pool.snapshot().lease_counts


async def test_uninvited_candidate_has_one_physical_retirement(retirement_rig):
    rig = retirement_rig
    attempt = rig.prepare()
    streams = reserved_sockets(attempt)
    await attempt.client.start()
    await asyncio.gather(rig.close(attempt), rig.close(attempt))
    await rig.close(attempt)
    assert not rig.peer.trace and not rig.session.legs
    assert attempt.retirement.participant is None
    assert attempt.client.terminate_calls == 1 and attempt.client.close_calls == 1
    assert rig.releases[attempt.ports].allocation_releases == 1
    assert all(stream.fileno() == -1 for stream in streams)
    assert attempt.client.transport is None


async def test_old_retirement_cannot_touch_successor_with_same_wire_id(retirement_rig):
    rig = retirement_rig
    old = rig.prepare()
    await rig.ring(old, publish=True)
    old_leg = rig.session.legs[old.client.dialog_ids.call_id]
    old_close = rig.close(old)
    cancel = await rig.peer.receive("CANCEL")
    invite = next(iter(rig.peer.invites.values()))
    rig.peer.respond(cancel, 200, "OK")
    rig.peer.respond(invite, 200, "OK", audio=True)
    await rig.peer.receive("ACK")
    old_bye = await rig.peer.receive("BYE")
    rig.peer.respond(old_bye, 200, "OK")
    await old_close
    assert old_leg.closed and old_leg.leg_id not in rig.session.legs

    successor = rig.prepare(old.client.dialog_ids.call_id, ports=old.ports.ports)
    streams = reserved_sockets(successor)
    new_invite = await rig.ring(successor, publish=True)
    new_leg = rig.session.legs[successor.client.dialog_ids.call_id]
    new_driver = new_leg.driver
    assert new_leg is not old_leg and transaction(new_invite.message) != transaction(invite.message)
    rig.peer.respond(new_invite, 200, "OK", audio=True)
    await rig.peer.receive("ACK")
    assert await successor.client.wait_for_final(timeout=3) == "in_call"
    await asyncio.gather(rig.close(old), rig.close(old))
    assert rig.session.legs[new_leg.leg_id] is new_leg and new_leg.driver is new_driver
    assert new_driver.current() and not new_leg.closed
    assert successor.client.terminate_calls == 0 and successor.client.close_calls == 0
    assert old.client.terminate_calls == 1 and old.client.close_calls == 1
    assert all(stream.fileno() >= 0 for stream in streams)
    assert not successor.ports.released
    assert rig.releases[old.ports].allocation_releases == 1
    # The successor's actual rebound RTP socket still carries both directions.
    media = successor.ports.audio_socket(successor.ports.ports[0])
    incoming = rtp.build_packet(rtp.RtpPacket(96, 7, 320, 0x1234, b"\x12\x34" * 320))
    outgoing = rtp.build_packet(rtp.RtpPacket(96, 8, 640, 0x5678, b"\x23\x45" * 320))
    async with asyncio.timeout(3):
        await rig.hass.loop.sock_sendto(rig.media_peer, incoming, ("127.0.0.1", successor.ports.ports[0]))
        assert await rig.hass.loop.sock_recv(media, 4096) == incoming
        await rig.hass.loop.sock_sendto(media, outgoing, rig.media_peer.getsockname())
        assert await rig.hass.loop.sock_recv(rig.media_peer, 4096) == outgoing
    assert len([item for item in rig.peer.terminal if item.message.method == "BYE"]) == 1
    successor_close = rig.close(successor)
    new_bye = await rig.peer.receive("BYE")
    assert transaction(new_bye.message) != transaction(old_bye.message)
    rig.peer.respond(new_bye, 200, "OK")
    await successor_close
    assert new_leg.closed and all(stream.fileno() == -1 for stream in streams)
    assert successor.client.terminate_calls == 1 and successor.client.close_calls == 1
    assert rig.releases[successor.ports].allocation_releases == 1


async def test_real_cleanup_error_reaches_every_waiter_after_wire_drain(retirement_rig):
    rig = retirement_rig
    failure = OSError("controlled post-drain close failure")
    attempt = rig.prepare(cleanup_error=failure)
    streams = reserved_sockets(attempt)
    invite = await rig.ring(attempt, publish=True)
    leg = rig.session.legs[attempt.client.dialog_ids.call_id]
    first, second = rig.close(attempt), rig.close(attempt)
    cancel = await rig.peer.receive("CANCEL")
    rig.peer.respond(cancel, 200, "OK")
    rig.peer.respond(invite, 200, "OK", audio=True)
    await rig.peer.receive("ACK")
    bye = await rig.peer.receive("BYE")
    rig.peer.respond(bye, 200, "OK")
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert results == [failure, failure]
    with pytest.raises(OSError, match="controlled post-drain close failure") as repeated:
        await rig.close(attempt)
    assert repeated.value is failure
    assert leg.closed and attempt.client.transport is None
    assert all(stream.fileno() == -1 for stream in streams)
    assert rig.releases[attempt.ports].allocation_releases == 1
    assert attempt.client.terminate_calls == 1 and attempt.client.close_calls == 1
    assert [item.message.method for item in rig.peer.terminal] == ["CANCEL", "BYE"]
