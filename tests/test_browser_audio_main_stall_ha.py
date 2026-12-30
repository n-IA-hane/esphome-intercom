"""A blocked Chromium renderer cannot interrupt its actual duplex call media."""

import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import pwd
import shlex
import signal
import subprocess
import wave

import numpy as np
import pytest

from tests.test_native_browser_authorization_chromium_ha import (
    lab as lab, native_local_accounts as native_local_accounts, media_stats, until,
)
from tests.test_sip_phone_transfers_ha import registered_phones as registered_phones, trunks as trunks
from tests.test_browser_logical_availability_ha import resources
from tests.support.native_authenticated_browser import NativeCard, native_browser_server
from tools import browser_phone_matrix
from tools.ssh_pcap_capture import tcpdump_statistics

pytestmark = [pytest.mark.ha, pytest.mark.browser_real, pytest.mark.timeout(60)]


async def start_card(card, monkeypatch, *args, **kwargs):
    """Use the maintained native-auth fixture with this test's command driver."""
    native_spawn = asyncio.create_subprocess_exec
    original = Path(__file__).parent / 'support/shared_codec_chromium.py'
    driver = original.with_name('audio_main_stall_chromium.py')

    async def spawn(executable, program, *arguments, **options):
        if Path(program) == original:
            program = str(driver)
        return await native_spawn(executable, program, *arguments, **options)

    with monkeypatch.context() as scoped:
        scoped.setattr(asyncio, 'create_subprocess_exec', spawn)
        return await card.start_native(*args, **kwargs)


async def next_playback_report(card):
    """Wait for a new playback worklet report, independently of transport stats."""
    snapshot = await card.command('stats')
    previous = snapshot['card']['stats'].get('frames_out', 0)
    return await media_stats(card, lambda update: update['card']['stats'].get('frames_out', 0) > previous)


def counter_delta(before, after):
    result = {}
    for side in ('left', 'right'):
        for key in ('tx_playout_plc', 'tx_playout_late_discard', 'dropped_frames',
                    'drop_sequence', 'drop_payload_size', 'decode_error', 'tx_error'):
            result[side + '/' + key] = after[side].get(key, 0) - before[side].get(key, 0)
    return result


def recorded_window(values, reference, quantum, first_packet, stop_packet):
    """Match the entire recording before extracting the wire-indexed window."""
    assert 0 <= first_packet < stop_packet <= len(reference) // quantum
    assert 0 < len(values) <= len(reference)
    # Baresip can drop a queued silent startup packet before its sndfile
    # filter runs. G.711 silence decodes to +/-8 in A-law and 0 in mu-law.
    # Only the very first 20 ms may be absent. Never realign within the dump.
    offset = 0
    if np.max(np.abs(values - reference[:len(values)])) > 2:
        assert first_packet > 0 and np.all(np.abs(reference[:quantum]) <= 8)
        offset = quantum
        assert offset + len(values) <= len(reference)
        assert np.max(np.abs(values - reference[offset:offset + len(values)])) <= 2
    start, stop = first_packet * quantum - offset, stop_packet * quantum - offset
    assert len(values) >= stop, 'The independent peer dump misses critical audio'
    return values[start:stop].reshape(-1, quantum), offset // quantum


def test_peer_recording_only_allows_a_silent_startup_quantum():
    quantum = 160
    silence = np.full(quantum, 8.0)
    signal = np.arange(1000, 1000 + 5 * quantum, dtype=float)
    wire = np.concatenate((silence, signal))
    for skipped in (0, 1):
        dump = wire[skipped * quantum:-quantum]
        frames, offset = recorded_window(dump, wire, quantum, 2, 5)
        assert offset == skipped
        np.testing.assert_array_equal(frames.ravel(), wire[2 * quantum:5 * quantum])
    broken = wire[quantum:].copy()
    broken[2 * quantum] += 3
    for dump, ref, start in (
        (signal[quantum:], signal, 2),  # lost voice at the start
        (wire[2 * quantum:], wire, 2),  # two lost packets
        (np.delete(wire, np.s_[2 * quantum:3 * quantum]), wire, 2),
        (broken, wire, 2),  # one changed sample
        (wire[quantum:5 * quantum - 1], wire, 2),  # last critical sample missing
        (wire[quantum:], wire, 0),  # missing packet is part of the window
    ):
        with pytest.raises(AssertionError):
            recorded_window(dump, ref, quantum, start, 5)


def peer_window(path, pcap, contract, first_packet, stop_packet, packet_count):
    """Prove wire continuity and require the complete stall span in the peer WAV."""
    with wave.open(str(path), 'rb') as audio:
        assert audio.getsampwidth() == 2 and audio.getnchannels() == 1
        rate = audio.getframerate()
        values = np.frombuffer(audio.readframes(audio.getnframes()), dtype='<i2').astype(float)
    quantum = rate // 50
    trace = subprocess.run(['tshark', '-r', '-', '-Y',
        f"udp.srcport == {contract['local_port']} && udp.dstport == {contract['remote_port']} && rtp",
        '-T', 'fields', '-e', 'rtp.p_type', '-e', 'rtp.payload',
        '-e', 'rtp.seq', '-e', 'rtp.timestamp', '-e', 'rtp.ssrc'],
        input=Path(pcap).read_bytes(), capture_output=True)
    stderr = trace.stderr.decode(errors='replace')
    Path(pcap).with_name('tshark-peer-window.stderr').write_text(stderr)
    assert trace.returncode == 0, stderr
    packets = [row.split('\t') for row in trace.stdout.decode().splitlines()]
    assert len(packets) == packet_count
    assert {int(row[0]) for row in packets} == {contract['payload_type']}
    assert contract['encoding'] in {'PCMU', 'PCMA'} and rate == 8000
    assert len({row[4] for row in packets}) == 1
    for index, row in enumerate(packets):
        assert int(row[2]) == (int(packets[0][2]) + index) % (1 << 16)
        assert int(row[3]) == (int(packets[0][3]) + index * quantum) % (1 << 32)
    payloads = [bytes.fromhex(row[1].replace(':', '')) for row in packets]
    assert all(len(payload) == quantum for payload in payloads)
    wire = b''.join(payloads)
    independent = subprocess.run(['ffmpeg', '-v', 'error', '-f',
        'mulaw' if contract['encoding'] == 'PCMU' else 'alaw', '-ar', str(rate), '-ac', '1',
        '-i', 'pipe:0', '-f', 's16le', 'pipe:1'], input=wire, capture_output=True, check=True).stdout
    reference = np.frombuffer(independent, dtype='<i2').astype(float)
    assert len(reference) == packet_count * quantum
    frames, offset = recorded_window(values, reference, quantum, first_packet, stop_packet)
    return rate, frames, offset


@pytest.mark.parametrize('trunks', [True], indirect=True)
@pytest.mark.parametrize('blocked_ms', [160, 200])
async def test_real_duplex_media_survives_renderer_stall_and_retires_its_generation(
    native_local_accounts, registered_phones, trunks, monkeypatch, hass_client_no_auth,
    hass_admin_user, hass_access_token, tmp_path, caplog, blocked_ms,
):
    caplog.set_level('WARNING', logger='aiohttp.access')
    caplog.set_level('WARNING', logger='homeassistant.components.websocket_api.http.connection')
    runtime = native_local_accounts
    source = runtime.runtime.endpoints.require('Reception')
    monkeypatch.setattr(browser_phone_matrix, 'TEST_CAPTURE_DIR', tmp_path)
    client = await native_browser_server(runtime, hass_client_no_auth)
    card = NativeCard()
    capture = None
    session = None
    connection = None
    report = {'source': 'production Chromium/native HA and independent registered Baresip',
        'blocked_ms': blocked_ms, 'microphone_hz': 650, 'peer_hz': 450,
        'physical_or_home_actions': False, 'passed': False}
    failure = None
    first_packets = None
    try:
        # Capture only the native SIP/RTP UDP path. Native HA authentication
        # and signed WebSocket URLs use TCP and never enter this evidence.
        capture_command = os.environ.get('VOIP_TEST_CAPTURE_COMMAND')
        if capture_command is None:
            # The isolated lane is already root in its user/network namespace.
            # Host sudo configuration has unmapped owners in that namespace.
            capture_command = 'tcpdump' if os.geteuid() == 0 else 'sudo -n tcpdump'
        # Immediate capture reserves space per packet. The default 256 KiB
        # snapshot leaves too few slots for duplex RTP during a scheduler stall.
        # 8 KiB fits the complete SIP, RTCP and G.711 datagrams in this call.
        capture = subprocess.Popen([
            *shlex.split(capture_command),
            '-i', 'lo', '-U', '--immediate-mode', '-s', '8192', '-Z', pwd.getpwuid(os.getuid()).pw_name,
            '-w', str(tmp_path / 'wire.pcap'), 'udp'],
            stdout=subprocess.DEVNULL, stderr=(tmp_path / 'tcpdump.log').open('wb'))
        await start_card(card, monkeypatch, client, tmp_path / 'chromium',
            hass_admin_user, hass_access_token, device_id=source.ha_device_id, microphone_hz=650)
        assert capture.poll() is None
        await card.command('dial', destination='transfer_a')
        state = await media_stats(card, lambda state: state['card']['audioReady']
            and state['card']['stats'].get('received', 0) >= 100)
        assert not state['errors']
        call_id = state['card']['callId']
        session = runtime.calls.get_session(call_id)
        assert session is not None and session.answer_committed
        generation = session.generation
        connection = runtime.calls.resource_for(call_id, 'relay')
        assert connection is not None and connection.connected
        await until(lambda: connection.snapshot()['right']['rtp_tx'] >= 100)
        # received is a network counter. Playback reports its cumulative
        # underruns once per second, so the latest value can predate warm-up.
        report['warmup_stats'] = state['card']['stats']
        baseline = await next_playback_report(card)
        assert baseline['card']['callId'] == call_id and not baseline['errors']
        report['browser_stats_before'] = baseline['card']['stats']
        before = deepcopy(connection.snapshot())
        assert before['right']['rtp_tx'] >= 100
        report['occurrence'] = {'call_id': call_id, 'generation': generation}
        report['before'] = before
        sip_leg = next(leg for leg in session.legs.values() if leg.endpoint_id == 'transfer_a')
        dialog = sip_leg.dialog.dialog
        report['peer_rtp_contract'] = {'local_port': dialog.local_rtp_port,
            'remote_port': dialog.remote_rtp_port, 'payload_type': dialog.send_format.payload_type,
            'encoding': dialog.send_format.encoding}
        await card.command('tap-playback')
        first_packet = connection.snapshot()['right']['rtp_tx']
        block = await card.command('block-main', milliseconds=blocked_ms)
        critical_stop_packet = connection.snapshot()['right']['rtp_tx']
        tap = await card.command('tap-stats', through=block['audioEnd'] + .08)
        after = deepcopy(connection.snapshot())
        stop_packet = after['right']['rtp_tx']
        # Require a report after recovery, even when both ends of a short
        # stall would normally read the same cached playback counters.
        final_state = await next_playback_report(card)
        report.update(block=block, after=after, delta=counter_delta(before, after),
            actual_playback_tap=tap, emitted_packet_range=[first_packet, critical_stop_packet],
            recovery_observation_packet_range=[first_packet, stop_packet],
            browser_stats_after=final_state['card']['stats'])
        assert final_state['card']['callId'] == call_id and session.generation == generation
        assert block['elapsedMs'] >= blocked_ms and block['audioEnd'] > block['audioStart']
        measured = [frame for frame in tap['frames']
            if frame['start'] >= block['audioStart'] and frame['end'] <= block['audioEnd']]
        report['playback_during_main_stall'] = measured
        report['failed_gate'] = 'production PCM connection must not conceal or discard input'
        assert not any(report['delta'].values()), report['delta']
        report['failed_gate'] = 'actual playback output must keep the independently generated peer tone'
        assert len(measured) >= blocked_ms // 20 - 2 and tap['overflow'] == 0
        assert all(frame['rms'] > 500 and frame['tone_ratio'] > .8 for frame in measured), measured
        assert final_state['card']['stats'].get('tx_dropped', 0) == state['card']['stats'].get('tx_dropped', 0)
        assert final_state['card']['stats']['frames_out'] > baseline['card']['stats']['frames_out']
        assert final_state['card']['stats']['underruns'] == baseline['card']['stats']['underruns']

        await card.command('hangup')
        await until(lambda: runtime.calls.get_session(call_id) is None)
        first_packets = connection.snapshot()['right']['rtp_tx']
        report['first_call_emitted_packets'] = first_packets
        await until(lambda: resources(runtime)['call_scoped_quiescent'])
        report['native_media_checks_passed'] = True
        report.pop('failed_gate', None)
    except BaseException as error:
        failure = error
        report['error_type'] = type(error).__name__
        raise
    finally:
        for current in tuple(runtime.calls.sessions.values()):
            from tests.terminal_test_inputs import legacy_intent_from
            from custom_components.voip_stack.pbx.call.termination import TerminationIntent
            barrier = runtime.calls.request_termination(current.call_id,
                legacy_intent_from(TerminationIntent, 'test_done'))
            if barrier is not None:
                await barrier
        await card.close()
        if capture is not None and capture.poll() is None:
            if os.geteuid() == 0:
                capture.send_signal(signal.SIGINT)
            else:
                subprocess.run(['sudo', '-n', 'kill', '-INT', str(capture.pid)], check=True)
            await asyncio.to_thread(capture.wait, 4)
        if connection is not None:
            first_packets = connection.snapshot()['right']['rtp_tx']
            report['first_call_emitted_packets'] = first_packets
        report['cleanup'] = resources(runtime)
        assert report['cleanup']['call_scoped_quiescent']
        if (tmp_path / 'wire.pcap').exists():
            accepted = subprocess.run(['capinfos', '-c', '-M', str(tmp_path / 'wire.pcap')], capture_output=True, text=True)
            counts, _, _ = tcpdump_statistics((tmp_path / 'tcpdump.log').read_text(errors='replace').splitlines())
            report['pcap'] = {'sha256': sha256((tmp_path / 'wire.pcap').read_bytes()).hexdigest(),
                'capinfos_exit': accepted.returncode, 'counts': counts}
            assert accepted.returncode == 0
        (tmp_path / 'MAIN-STALL.json').write_text(json.dumps(report, indent=2) + '\n')

    # Baresip finalizes its independent decoder's WAV on BYE, not on a poll.
    if failure is None:
        report['failed_gate'] = 'the packet capture must be lossless'
        try:
            assert report['pcap']['counts']['dropped_by_kernel'] == 0, report['pcap']
            report['failed_gate'] = 'independent Baresip WAV must retain each transmitted tone quantum'
            waves = list((tmp_path / 'transfer_a').glob('*-dec.wav'))
            assert waves
            decoded = max(waves, key=lambda path: path.stat().st_size)
            rate, frames, offset = peer_window(decoded, tmp_path / 'wire.pcap', report['peer_rtp_contract'],
                *report['emitted_packet_range'], first_packets)
            report['independent_peer_start_packet'] = offset
            report['independent_peer_wav'] = str(decoded)
            # Keep the actual failing quanta in the report, without changing
            # the signal gate or admitting a lower-amplitude fixture.
            report['independent_peer_frame_rms'] = [float(np.sqrt(np.mean(frame * frame))) for frame in frames]
            report['independent_peer_frame_rms_min'] = min(report['independent_peer_frame_rms'], default=0)
            report['independent_peer_frame_below_500'] = [index for index, rms in
                enumerate(report['independent_peer_frame_rms']) if rms <= 500]
            assert all(float(np.sqrt(np.mean(frame * frame))) > 500 for frame in frames)
            report['independent_decoded_rate'] = rate
            report['passed'] = True
            report.pop('failed_gate', None)
        except BaseException as error:
            report['error_type'] = type(error).__name__
            raise
        finally:
            (tmp_path / 'MAIN-STALL.json').write_text(json.dumps(report, indent=2) + '\n')
