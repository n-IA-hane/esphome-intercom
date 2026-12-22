"""Both asynchronous entry paths publish progress before the shared final result.

The listener, routing, registry, outgoing driver and lifecycle are production
objects. A UDP peer controls the final answer independently of those owners.
"""

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
import socket

import pytest

from custom_components.voip_stack.drivers.sip import outbound_dial
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_trunk import SipTrunkClient
from custom_components.voip_stack.ha.configuration.trunk_client import trunk_client_config

from .test_browser_phone_policy_ha import browser_lab as browser_lab, originate
from .test_bridge_failure_status_ha import ObservedCallerProtocol
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.005)


@pytest.fixture
def observe_attempt(monkeypatch):
    started, completed = [], []
    original = outbound_dial.OutboundDial.wait

    async def observe(dial):
        started.append(dial)
        result = await original(dial)
        completed.append((dial, result))
        return result

    monkeypatch.setattr(outbound_dial.OutboundDial, "wait", observe)
    return started, completed


@pytest.mark.parametrize("end", ["answer", "busy", "cancel"])
async def test_browser_origination_returns_before_shared_attempt_completes(
    browser_lab, observe_attempt, end
):
    lab = browser_lab
    phone = lab.phones[0]
    phone.auto_answer = False
    started, completed = observe_attempt
    session = await originate(lab)
    token = session.token
    try:
        await wait_until(lambda: bool(started))
        dial, = started
        native = sip_calls.client_leg_for(lab.calls, dial.client, call_id=session.call_id)
        assert native is not None and session.legs[native.leg_id] is native
        assert native.sip_call_id == dial.client.dialog_ids.call_id
        assert sip_calls.sip_client_for(lab.calls, native.sip_call_id) is dial.client
        assert dial.initial_result == "ringing" and dial.client.dialog is None
        assert session.state == "remote_ringing" and not session.answer_committed
        assert not completed, "The public call action must return before final answer"
        if end == "cancel":
            await lab.calls.request_termination(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP))
            await wait_until(lambda: any(message.method == "CANCEL" for message in phone.requests))
        else:
            phone.final_status = 486 if end == "busy" else 200
            phone.answer()
            await wait_until(lambda: bool(completed))
            assert len(completed) == 1 and completed[0][0] is dial
            outcome = completed[0][1]
            if end == "answer":
                await wait_until(lambda: session.state == "in_call")
                assert outcome.answered and session.token == token
                assert dial.client.dialog is not None
            else:
                await wait_until(lambda: not session.live)
                assert outcome.terminal_reason is TerminalReason.BUSY
                assert outcome.status == 486 and session.terminal_reason == "busy"
    finally:
        if session.live:
            await lab.calls.request_termination(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP))
    await wait_until(lambda: not lab.calls.sessions)
    assert not lab.calls.sessions


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("end,progress_code", [
    ("answer", None), ("busy", None), ("cancel", None),
    ("cancel", 181), ("cancel", 182), ("cancel", 183),
])
async def test_inbound_bridge_returns_180_before_shared_attempt_completes(
    trunks, observe_attempt, end, progress_code, monkeypatch
):
    lab = trunks
    phone = lab.phones[0]
    phone.auto_answer = False
    respond = phone.respond
    if progress_code:
        def deferred_ringing(request, address, status, body=b""):
            if status != 180:
                return respond(request, address, status, body)
            headers = [(name, request.header(name)) for name in ("Via", "From", "Call-ID", "CSeq")]
            headers.append(("To", request.header("To") + ";tag=bedroom"))
            reason = {181: "Call Is Being Forwarded", 182: "Queued", 183: "Session Progress"}[progress_code]
            phone.transport.sendto(sip.build_response(progress_code, reason, headers), address)
        monkeypatch.setattr(phone, "respond", deferred_ringing)
    port = phone.transport.get_extra_info("sockname")[1]
    uri = f"sip:independent@127.0.0.1:{port}"
    lab.roster.append(await phone.static_entry(lab, uri, user="independent"))
    lab.runtime.directory.replace(lab.roster)
    listener = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    config = normalized_trunk_config({
        "trunk_enabled": True, "trunk_register": False, "trunk_options_interval": 0,
        "trunk_server": "127.0.0.42", "trunk_allowed_ips": ["127.0.0.42/32"],
        "trunk_inbound_default_target": uri,
    })
    provider = SipTrunkClient(config=trunk_client_config(config), local_ip=listener[0],
        local_sip_port=listener[1], trunk_id="attempt-provider")
    lab.runtime.trunk_configs["attempt-provider"] = config
    _integration_services(lab.hass).adopt("trunk:attempt-provider", provider, closer=provider.stop)
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.42", 0))
    caller = SipCallClient(local_ip="127.0.0.42", local_name="Independent caller",
        local_uri_user="caller", local_sip_port=0, local_rtp_port=audio.getsockname()[1],
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    started, completed = observe_attempt
    try:
        caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(
            lambda: ObservedCallerProtocol(caller.queue), local_addr=("127.0.0.42", 0))
        caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
        progress = await caller.invite(target="450", remote_host=listener[0],
            remote_sip_port=listener[1], timeout=3)
        assert progress == ("progress" if progress_code else "ringing")
        await wait_until(lambda: bool(started))
        dial, = started
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        assert session is not None and session.live
        token = session.token
        assert sip_calls.sip_client_for(lab.calls, dial.client.dialog_ids.call_id) is dial.client
        if progress_code:
            assert dial.initial_result == "calling"
            assert [r.status_code for r in caller.protocol.invite_responses if r.status_code > 100] == [progress_code]
            assert session.state != "remote_ringing"
            for _ in range(2):
                respond(phone.last_request, phone.remote, 180)
            await wait_until(lambda: caller.last_sip_status_code == 180)
            assert session.state == "remote_ringing"
        else:
            assert dial.initial_result == "ringing"
        assert dial.client.dialog is None
        assert not session.answer_committed and not completed
        assert any(response.status_code == 180 for response in caller.protocol.invite_responses)
        assert not any(response.status_code >= 200 for response in caller.protocol.invite_responses)
        if end == "cancel":
            caller.request_cancel()
            assert await caller.wait_for_final(timeout=3) == "cancelled"
            assert sum(r.status_code == 180 for r in caller.protocol.invite_responses) == 1
            await wait_until(lambda: any(message.method == "CANCEL" for message in phone.requests))
        else:
            phone.final_status = 486 if end == "busy" else 200
            phone.answer()
            final = await caller.wait_for_final(timeout=3)
            await wait_until(lambda: bool(completed))
            assert len(completed) == 1 and completed[0][0] is dial
            outcome = completed[0][1]
            if end == "answer":
                assert final == "in_call" and outcome.answered and session.token == token
                await caller.terminate()
            else:
                assert final == "busy" and outcome.terminal_reason is TerminalReason.BUSY
                assert outcome.status == 486 and caller.last_sip_status_code == 486
        await wait_until(lambda: not lab.calls.sessions)
    finally:
        for session in list(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP))
        await caller.close()
        audio.close()
    assert not lab.calls.sessions
