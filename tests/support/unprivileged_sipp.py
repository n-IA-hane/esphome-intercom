"""Independent SIPp processes using ordinary loopback UDP only.

This lane does not provide the raw-PCAP or namespace guarantees of the community
qualification runner. Its protocol traces and RTP echo are separate evidence.
"""

import asyncio
from contextlib import asynccontextmanager
import hashlib
from pathlib import Path
import shutil

import pytest


@asynccontextmanager
async def sipp_peer(directory, port, *, scenario=None, media_port=None):
    executable = shutil.which("sipp")
    if executable is None:
        pytest.skip("Independent SIPp is required for this loopback peer witness")
    directory.mkdir(parents=True, exist_ok=True)
    command = [executable, "-i", "127.0.0.1", "-p", str(port),
        "-timeout", "18s", "-timeout_error", "-nostdin",
        "-trace_msg", "-message_file", str(directory / "sip-messages.log"),
        "-trace_err", "-error_file", str(directory / "sip-errors.log"),
        "-trace_screen", "-screen_file", str(directory / "sip-screen.log")]
    if scenario is None:
        # A registered contact receives real OPTIONS availability probes. Each
        # probe and INVITE follows its own complete scenario, without a cap that
        # would stop accepting calls after the first OPTIONS.
        scenario = Path(__file__).parents[1] / "sipp/rtp-echo-with-options.xml"
        command.extend(("-sf", str(scenario)))
    else:
        command.extend(("-sf", str(scenario), "-m", "1"))
    if media_port is not None:
        command.extend(("-mi", "127.0.0.1", "-mp", str(media_port), "-rtp_echo"))
    with (directory / "console.log").open("wb") as console:
        process = await asyncio.create_subprocess_exec(*command, cwd=directory,
            stdout=console, stderr=asyncio.subprocess.STDOUT)
        try:
            await asyncio.sleep(.15)
            assert process.returncode is None, (directory / "console.log").read_text()
            yield process
        finally:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except TimeoutError:
                    process.kill()
                    await process.wait()


def trace_receipt(directory):
    path = Path(directory) / "sip-messages.log"
    text = path.read_text()
    return text, {"trace": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


async def register_sipp_account(directory, server_port, peer_port, username, password):
    """Use SIPp's own Digest implementation for one actual registrar Contact."""
    executable = shutil.which("sipp")
    if executable is None:
        pytest.skip("Independent SIPp is required for this registration witness")
    directory.mkdir(parents=True, exist_ok=True)
    options = directory / "options.xml"
    options.write_text('''<?xml version="1.0"?><scenario name="Independent OPTIONS">
<recv request="OPTIONS"/><send><![CDATA[
SIP/2.0 200 OK
[last_Via:]
[last_From:]
[last_To:];tag=sipp-options
[last_Call-ID:]
[last_CSeq:]
Content-Length: 0

]]></send></scenario>''')
    request = """REGISTER sip:[remote_ip]:[remote_port] SIP/2.0
Via: SIP/2.0/[transport] [local_ip]:[local_port];branch=[branch];rport
From: <sip:{username}@[remote_ip]>;tag=sipp-register
To: <sip:{username}@[remote_ip]>
Call-ID: [call_id]
CSeq: {sequence} REGISTER
Contact: <sip:{username}@[local_ip]:[local_port];transport=udp>
Expires: 60
User-Agent: SIPp independent loopback witness
{authorization}Content-Length: 0

"""
    first = request.format(username=username, sequence=1, authorization="")
    second = request.format(username=username, sequence=2,
        authorization=f"[authentication username={username} password={password}]\n")
    scenario = directory / "register.xml"
    scenario.write_text('<?xml version="1.0"?><scenario name="Independent Digest REGISTER">'
        + '<send><![CDATA[' + first + ']]></send><recv response="401" auth="true"/>'
        + '<send><![CDATA[' + second + ']]></send><recv response="200"/>'
        + '<pause milliseconds="1000"/></scenario>')
    with (directory / "console.log").open("wb") as console:
        process = await asyncio.create_subprocess_exec(executable, f"127.0.0.1:{server_port}",
            "-sf", str(scenario), "-i", "127.0.0.1", "-p", str(peer_port),
            "-m", "1", "-timeout", "5s", "-timeout_error", "-nostdin",
            "-oocsf", str(options), "-trace_msg", "-message_file", str(directory / "sip-messages.log"),
            cwd=directory, stdout=console, stderr=asyncio.subprocess.STDOUT)
        try:
            assert await asyncio.wait_for(process.wait(), 6) == 0, (directory / "console.log").read_text()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    trace, receipt = trace_receipt(directory)
    assert "401 Unauthorized" in trace and "Authorization: Digest" in trace and "SIP/2.0 200 OK" in trace
    return receipt
