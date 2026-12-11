"""Community packetization witnesses through independent SIPp and native HA."""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
import hashlib
import json
import math
import os
import pwd
from pathlib import Path
import socket
import shlex
import struct
import subprocess

import pytest
from aiohttp import WSMessage, WSMsgType

from custom_components.voip_stack.core.media.audio_ws import decode_audio_frame, encode_audio_frame
from custom_components.voip_stack.core.audio_format import parse_audio_format_token
from custom_components.voip_stack.core.audio_capabilities import HA_AUDIO_CAPABILITIES
from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
from custom_components.voip_stack.ha.configuration.contact_writer import replace_contacts
from custom_components.voip_stack.ha.configuration.store import config_entry
from tests.native_document_test_inputs import (
    DocumentBoundary, begin_call, drain_tasks, register_documents,
)
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
from tests.test_trunk_calls_ha import lab as lab, trunks as trunks
from tests.test_sip_capabilities_ha import wait_until

pytestmark = [pytest.mark.ha, pytest.mark.live, pytest.mark.skipif(not os.environ.get("VOIP_TEST_SIPP_COMMAND"),
    reason="Independent PCAP playback requires an explicitly configured SIPp with raw socket access")]


class BrowserSink(DocumentBoundary):
    """Use the maintained document boundary, grant and READY handshake."""

    @property
    def audio(self):
        return self.frames


async def assert_station_pcm(browser, native, expected, evidence):
    """Keep exact decoder bytes and independently check the native WS clock."""
    wire = native.contract.recv_format
    assert not wire.max_frame_ms or wire.max_frame_ms >= 40
    assert HA_AUDIO_CAPABILITIES.max_receive_packet_ms(wire) >= 40
    capture = parse_audio_format_token(browser.contracts[-1]["tx_format"])
    playback = parse_audio_format_token(browser.contracts[-1]["rx_format"])
    assert (capture.sample_rate, capture.frame_ms) == (48000, 10)
    assert (playback.sample_rate, playback.frame_ms) == (48000, 20)
    decoded, errors = [], []
    remove = native.observe_pcm(lambda pcm, fmt: decoded.append((bytes(pcm), fmt)), errors.append)
    feed = asyncio.create_task(feed_browser_tone(browser, capture))
    frames = []
    try:
        # The independent station sends exactly 800 ms of mono s16le source
        # samples. The document output forwards complete quanta without
        # clocking silence, so count samples rather than decoder callbacks.
        source_samples, remainder = divmod(len(expected), 2)
        assert not remainder and source_samples * 1000 == 800 * wire.sample_rate
        frame_count, remainder = divmod(source_samples * playback.sample_rate,
                                        wire.sample_rate * playback.nominal_frame_samples)
        assert not remainder and frame_count == 40
        async with asyncio.timeout(4):
            for _ in range(frame_count):
                frame = decode_audio_frame(await browser.frames.get())
                assert len(frame) == playback.nominal_frame_bytes
                frames.append(frame)
        # Keep observing the live connection for five more frame periods.
        # Neither a repeated final packet nor fabricated padding may arrive.
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(browser.frames.get(), 5 * playback.frame_ms / 1000)
        assert not errors
        actual = b"".join(pcm for pcm, _fmt in decoded)
        assert actual == expected
        assert all(fmt.sample_rate == wire.sample_rate for _pcm, fmt in decoded)
        (evidence / "native-decoder-received.s16le").write_bytes(actual)
        rendered = b"".join(frames)
        (evidence / "browser-received.s16le").write_bytes(rendered)
        reference = await asyncio.to_thread(subprocess.run, ["ffmpeg", "-hide_banner",
            "-loglevel", "error", "-f", "s16le", "-ar", str(wire.sample_rate), "-ac", "1",
            "-i", "pipe:0", "-ar", str(playback.sample_rate), "-f", "s16le", "pipe:1"],
            input=expected, capture_output=True, check=True)
        (evidence / "independent-browser-reference.s16le").write_bytes(reference.stdout)
        samples = struct.unpack("<%dh" % (len(rendered) // 2), rendered)
        reference_samples = struct.unpack("<%dh" % (len(reference.stdout) // 2), reference.stdout)
        nonzero = [i for i, sample in enumerate(samples) if sample]
        assert nonzero
        start, stop = nonzero[0], nonzero[-1] + 1
        assert playback.sample_rate * .78 <= stop - start <= playback.sample_rate * .82
        signal = samples[start:stop]
        # The independent 48 kHz reference also has finite-stream filter
        # transients. Measure the sustained tone, retaining the entire
        # decoder byte equality and 800 ms rendered-span checks above.
        central = signal[playback.sample_rate // 10:playback.sample_rate * 7 // 10]
        crossings = [i for i in range(1, len(central)) if central[i - 1] <= 0 < central[i]]
        tone = playback.sample_rate * (len(crossings) - 1) / (crossings[-1] - crossings[0])
        assert abs(tone - 500) < 1
        # Compare the central 600 ms to an independent resampler. Boundary
        # silence and resampler filter delay do not alter the decoder oracle.
        width = playback.sample_rate * 3 // 5
        observed = signal[playback.sample_rate // 10:][:width:6]
        offset = playback.sample_rate // 10
        errors_by_phase = [sum((value - reference_samples[offset + phase + i * 6]) ** 2
            for i, value in enumerate(observed)) / sum(value * value for value in observed)
            for phase in range(playback.sample_rate // 500)]
        normalized_error = min(errors_by_phase)
        assert normalized_error < .002
        return {"receive_capacity_ms": wire.max_frame_ms, "sip_frame_ms": wire.frame_ms,
            "native_received_samples": len(actual) // 2,
            "native_sample_sha256": hashlib.sha256(actual).hexdigest(),
            "browser_received_frames": len(frames), "browser_signal_samples": len(signal),
            "browser_tx_format": capture.wire_token(), "browser_rx_format": playback.wire_token(),
            "measured_tone_hz": tone, "independent_resample_normalized_squared_error": normalized_error}
    finally:
        remove()
        feed.cancel()
        await asyncio.gather(feed, return_exceptions=True)


def start_capture(evidence):
    """Open the capture socket with privilege, then write as the test user."""
    user = pwd.getpwuid(os.getuid()).pw_name
    return subprocess.Popen([*shlex.split(os.environ.get("VOIP_TEST_CAPTURE_COMMAND", "sudo -n tcpdump")),
        "-i", "lo", "-U", "--immediate-mode", "-Z", user,
        "-w", str(evidence / "wire.pcap"), "udp or tcp"],
        stdout=subprocess.DEVNULL, stderr=(evidence / "tcpdump.log").open("w"))


async def feed_browser_tone(browser, audio_format):
    """Supply a separate 450 Hz source through the real browser wire framing."""
    rate = audio_format.sample_rate
    count = audio_format.nominal_frame_bytes // 2
    position = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time()
    while True:
        pcm = struct.pack("<%dh" % count, *(round(8000 * math.sin(2 * math.pi * 450 * (position + i) / rate))
            for i in range(count)))
        await browser.messages.put(WSMessage(WSMsgType.BINARY, encode_audio_frame(pcm), ""))
        position += count
        # Model the capture clock without adding generation cost to each quantum.
        deadline += audio_format.frame_ms / 1000
        await asyncio.sleep(max(0, deadline - loop.time()))


def captured_peer_tone(path, encoding):
    """Decode the peer-bound wire payload independently with FFmpeg."""
    trace = subprocess.run(["tshark", "-r", str(path), "-Y", "udp.dstport == 25000", "-T", "fields",
        "-e", "udp.payload"], capture_output=True, text=True, check=True).stdout
    packets = [bytes.fromhex(line.replace(":", "")) for line in trace.splitlines() if line]
    wire = b"".join(raw[12:] for raw in packets if len(raw) > 12 and raw[0] >> 6 == 2)
    rate = 16000 if encoding == "PCM" else 8000
    decoded = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-f",
        "s16le" if encoding == "PCM" else "mulaw", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
        "-f", "s16le", "pipe:1"], input=wire, capture_output=True, check=True).stdout
    samples = struct.unpack("<%dh" % (len(decoded) // 2), decoded)
    assert len(samples) >= rate // 2
    powers = {frequency: abs(sum(value * complex(math.cos(2 * math.pi * frequency * index / rate),
        math.sin(2 * math.pi * frequency * index / rate)) for index, value in enumerate(samples)))
        for frequency in (440, 450, 460, 500)}
    assert max(powers, key=powers.get) == 450 and powers[450] > 10000
    path.with_suffix(".peer-received.s16le").write_bytes(decoded)
    return {"decoded_samples": len(samples), "measured_tone_hz": 450, "rtp_packets": len(packets)}


def media_pcap(path, encoding):
    """Write independent Ethernet/IPv4/UDP/RTP packets, 40 ms per packet."""
    rate, pt = (16000, 97) if encoding == "PCM" else (8000, 0)
    expected = bytearray()
    data = bytearray(struct.pack("<IHHIIII", 0xa1b2c3d4, 2, 4, 0, 0, 65535, 1))
    for index in range(20):
        samples = [round(8000 * math.sin(2 * math.pi * 500 * (index * rate // 25 + i) / rate))
                   for i in range(rate // 25)]
        if encoding == "PCM":
            payload = struct.pack("<%dh" % len(samples), *samples)
            expected.extend(payload)
        else:
            # ffmpeg's independent G.711 encoder supplies the wire bytes.
            pcm = struct.pack("<%dh" % len(samples), *samples)
            payload = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "s16le", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
                "-f", "mulaw", "pipe:1"], input=pcm, capture_output=True, check=True).stdout
            expected.extend(subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error",
                "-f", "mulaw", "-ar", str(rate), "-ac", "1", "-i", "pipe:0",
                "-f", "s16le", "pipe:1"], input=payload, capture_output=True, check=True).stdout)
        rtp = struct.pack("!BBHII", 0x80, pt, index + 1, index * rate // 25, 0x12345678) + payload
        udp = struct.pack("!HHHH", 25000, 40000, len(rtp) + 8, 0) + rtp
        header = struct.pack("!BBHHHBBH4s4s", 0x45, 0, len(udp) + 20, index, 0, 64, 17, 0,
                             socket.inet_aton("127.0.0.1"), socket.inet_aton("127.0.0.1"))
        words = struct.unpack("!10H", header)
        total = sum(words)
        while total >> 16:
            total = (total & 0xffff) + (total >> 16)
        header = header[:10] + struct.pack("!H", ~total & 0xffff) + header[12:]
        packet = bytes.fromhex("00112233445566778899aabb0800") + header + udp
        data.extend(struct.pack("<IIII", 1, index * 40000, len(packet), len(packet)) + packet)
    path.write_bytes(data)
    return bytes(expected)


def uas_scenario(path, encoding, media, user_agent):
    pt, rate = (97, 16000) if encoding == "PCM" else (0, 8000)
    path.write_text(f'''<?xml version="1.0" encoding="ISO-8859-1" ?>
<!DOCTYPE scenario SYSTEM "sipp.dtd">
<scenario name="Community packetization independent UAS">
<recv request="INVITE" optional="true" next="10"/>
<recv request="OPTIONS"/>
<send next="99"><![CDATA[
SIP/2.0 405 Method Not Allowed
[last_Via:]
[last_From:]
[last_To:];tag=community-options
[last_Call-ID:]
[last_CSeq:]
Content-Length: 0

]]></send>
<label id="10"/>
<send><![CDATA[
SIP/2.0 200 OK
[last_Via:]
[last_From:]
[last_To:];tag=community
[last_Call-ID:]
[last_CSeq:]
Contact: <sip:door@[local_ip]:[local_port]>
User-Agent: {user_agent}
Content-Type: application/sdp
Content-Length: [len]

v=0
o=- 1 1 IN IP4 [local_ip]
s=Community station witness
c=IN IP4 [local_ip]
t=0 0
m=audio [media_port] RTP/AVP {pt}
a=rtpmap:{pt} {encoding}/{rate}/1
a=ptime:20
a=sendrecv
]]></send>
<recv request="ACK"/>
<pause milliseconds="350"/>
<nop><action><exec play_pcap_audio="{media}"/></action></nop>
<recv request="BYE" timeout="8000"/>
<send><![CDATA[
SIP/2.0 200 OK
[last_Via:]
[last_From:]
[last_To:]
[last_Call-ID:]
[last_CSeq:]
Content-Length: 0

]]></send>
<pause milliseconds="100"/>
<label id="99"/>
<nop/>
</scenario>
''')


def registration_scenario(path, user_agent):
    # Finish each independent OPTIONS transaction rather than inheriting SIPp's
    # default four-second out-of-call timer after the REGISTER scenario ends.
    (path.parent / "options.xml").write_text('''<?xml version="1.0"?>
<scenario name="Independent OPTIONS">
<recv request="OPTIONS"/>
<send><![CDATA[
SIP/2.0 405 Method Not Allowed
[last_Via:]
[last_From:]
[last_To:];tag=independent-options
[last_Call-ID:]
[last_CSeq:]
Content-Length: 0

]]></send>
</scenario>''')
    request = """REGISTER sip:[remote_ip]:[remote_port] SIP/2.0
Via: SIP/2.0/[transport] [local_ip]:[local_port];branch=[branch];rport
From: <sip:door@[remote_ip]>;tag=community-register
To: <sip:door@[remote_ip]>
Call-ID: [call_id]
CSeq: {sequence} REGISTER
Contact: <sip:door@[local_ip]:[local_port];transport=udp>
Expires: 60
User-Agent: {user_agent}
{authorization}Content-Length: 0

"""
    first = request.format(sequence=1, user_agent=user_agent, authorization="")
    second = request.format(sequence=2, user_agent=user_agent,
        authorization='[authentication username=door password=isolated-test-only]\n')
    path.write_text('<?xml version="1.0"?><scenario name="Independent REGISTER">'
        + '<send><![CDATA[' + first + ']]></send><recv response="401" auth="true"/>'
        + '<send><![CDATA[' + second + ']]></send><recv response="200"/>'
        + '<pause milliseconds="1000"/></scenario>')


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("encoding,route", [("PCM", "registered"), ("PCM", "static"), ("PCMU", "static")])
async def test_sipp_40ms_station_audio_reaches_native_browser_owner(trunks, tmp_path, hass_admin_user, encoding, route):
    """Exercise real peer RTP, negotiated receive capacity and complete teardown."""
    lab = trunks
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_stop_sip_trunk
    await async_stop_sip_trunk(lab.hass)
    lab.runtime.trunk_configs = {}
    lab.runtime.trunk_config = {}
    lab.runtime.default_trunk_id = ""
    evidence = Path(os.environ.get("VOIP_COMMUNITY_EVIDENCE_DIR", str(tmp_path / "evidence"))) / (encoding + "-" + route)
    evidence.mkdir(parents=True, exist_ok=True)
    source = PhoneEndpoint(endpoint_id="browser:community", name="Community browser",
        device_id="community-browser", kind=EndpointKind.BROWSER, availability="available")
    lab.runtime.endpoints.register(source)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        peer_port = probe.getsockname()[1]
    ua = "Dahua UAC/3.0 VTO2111D-P-S2 V4.700.0.3" if encoding == "PCM" else "Hikvision-community-witness"
    metadata = {"sip_profile": "dahua", "dahua_audio": "pcm"} if encoding == "PCM" else {}
    registrar = _integration_services(lab.hass).get("registrar")
    if route == "registered":
        registrar.enabled = True
        registrar.update_accounts([SipAccount("door", "Community door", "isolated-test-only")])
        lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="door", name="Community door",
            username="door", kind=EndpointKind.SIP_ACCOUNT))
        register = evidence / "register.xml"
        registration_scenario(register, ua)
        registered = await asyncio.to_thread(subprocess.run,
            [*shlex.split(os.environ.get("VOIP_TEST_SIPP_COMMAND", "sipp")),
             f"127.0.0.1:{lab.runtime.transport_config['sip_port']}", "-sf", str(register),
             "-i", "127.0.0.1", "-p", str(peer_port), "-m", "1", "-timeout", "4s", "-nostdin",
             "-oocsf", str(evidence / "options.xml"),
             "-trace_msg", "-message_file", str(evidence / "registration.log")],
            cwd=evidence, capture_output=True, text=True)
        (evidence / "registration-console.log").write_text(registered.stdout + registered.stderr)
        assert registered.returncode == 0
        binding, = registrar.registered_contacts("door")
        assert binding.user_agent == ua
        rows = registrar.registered_roster_entries()
        assert rows and rows[0].metadata["sip_profile"] == "dahua"
        lab.roster.extend(rows)
    else:
        entry = config_entry(lab.hass)
        replace_contacts(lab.hass, entry, [*contact_dicts(entry),
            {"id": "community-door", "name": "Community door",
             "sip_uri": f"sip:door@127.0.0.1:{peer_port}", "metadata": metadata}])
    lab.runtime.directory.replace(lab.roster)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    assert lab.runtime.transport_config["advertise_host"] == "127.0.0.1"
    document_id = "community-media-owner"
    context = await register_documents(lab, (source,), hass_admin_user, (document_id,))
    expected = await asyncio.to_thread(media_pcap, evidence / "source.pcap", encoding)
    scenario = evidence / "station.xml"
    uas_scenario(scenario, encoding, evidence / "source.pcap", ua)
    capture = start_capture(evidence)
    result_capture_pid = capture.pid
    process = subprocess.Popen([*shlex.split(os.environ.get("VOIP_TEST_SIPP_COMMAND", "sipp")), "-sf", str(scenario), "-i", "127.0.0.1", "-p", str(peer_port),
        "-mi", "127.0.0.1", "-mp", "25000", "-m", "2" if route == "registered" else "1", "-timeout", "12s", "-nostdin",
        "-trace_msg", "-message_file", str(evidence / "sipp-messages.log"), "-trace_err",
        "-error_file", str(evidence / "sipp-errors.log")], cwd=evidence,
        stdout=(evidence / "sipp.log").open("w"), stderr=subprocess.STDOUT)
    browser = BrowserSink()
    tasks = []
    result = {"candidate": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "candidate_diff_sha256": hashlib.sha256(subprocess.check_output(["git", "diff"])).hexdigest(), "encoding": encoding, "route": route,
        "scope": "native HA public outgoing browser service to independent SIPp peer",
        "hardware_tested": False, "peer_pid": process.pid, "capture_pid": result_capture_pid, "passed": False}
    try:
        await asyncio.sleep(.15)
        assert process.poll() is None, (evidence / "sipp.log").read_text()
        session, _document, command = await begin_call(lab, source, "Community door",
            document_id, context, tasks, boundary=browser)
        await command
        def confirmed_client():
            return next((leg.dialog for leg in session.legs.values()
                if leg.dialog is not None and getattr(leg.dialog, "dialog", None) is not None), None)
        await wait_until(lambda: confirmed_client() is not None)
        active = confirmed_client()
        assert active is not None
        await wait_until(lambda: active.audio_media is not None and session.answer_committed)
        native = active.audio_media
        assert native.contract.recv_format.encoding == encoding
        # SIPp advertises a=ptime:20 for both encodings; the document
        # capture quantum is independently checked as 10 ms in HELLO.
        assert native.contract.recv_format.frame_ms == 20
        result.update(await assert_station_pcm(browser, native, expected, evidence))
        browser.force_close()
        await drain_tasks(tasks)
        await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": source.device_id}, blocking=True)
        await wait_until(lambda: not lab.calls.sessions)
        assert await asyncio.to_thread(process.wait, 4) == 0, (evidence / "sipp.log").read_text()
        assert not lab.calls.endpoint_claims_snapshot()
        assert not sip_calls.sip_clients_snapshot(lab.calls)
        assert not lab.calls.client_watchers_snapshot()
        assert not lab.calls.relays_snapshot()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        assert active.dialog is None and active.audio_rtp_socket is None
        result["resources_zero"] = result["passed"] = True
    finally:
        browser.force_close()
        await drain_tasks(tasks)
        if lab.runtime.endpoints.require(source.endpoint_id).active_call_id:
            await lab.hass.services.async_call("voip_stack", "hangup", {"device_id": source.device_id}, blocking=True)
        if process.poll() is None:
            process.terminate()
            await asyncio.to_thread(process.wait, 2)
        if capture.poll() is None:
            subprocess.run(["sudo", "-n", "kill", "-INT", str(capture.pid)], check=True)
            await asyncio.to_thread(capture.wait, 3)
        result["capture_exit"] = capture.returncode
        if result["passed"]:
            result["passed"] = False
            result["independent_peer_receive"] = await asyncio.to_thread(captured_peer_tone, evidence / "wire.pcap", encoding)
            result["passed"] = True
        (evidence / "RESULT.json").write_text(json.dumps(result, indent=2) + "\n")
