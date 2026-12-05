"""The canonical RFC scenarios against independent SIPp without raw sockets."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import json
from pathlib import Path

import pytest

from tests.support.unprivileged_sipp import sipp_peer, trace_receipt
from tests.test_native_browser_authorization_chromium_ha import (
    native_local_accounts as native_local_accounts, lab as lab,
)
from tests.test_browser_logical_availability_ha import resources
from .native_document_test_inputs import begin_call, drain_tasks, register_documents, until


pytestmark = pytest.mark.ha
SCENARIOS = Path(__file__).parent / "sipp"


@pytest.mark.parametrize("name,scenario,delay,required", [
    ("reliable_provisional", "reliable-provisional.xml", .4, ("PRACK sip:", "RAck: 41 1 INVITE")),
    ("session_refresh", "session-refresh.xml", 2.8, ("UPDATE sip:", "Session-Expires: 4;refresher=uac")),
    ("session_expiry", "session-expiry.xml", None, ("Session-Expires: 4;refresher=uas", "BYE sip:")),
    ("remote_fork_late_2xx", "remote-fork-late-2xx.xml", .8, ("tag=fork-a", "tag=fork-b", "BYE sip:")),
])
async def test_canonical_RFC_scenario_with_independent_loopback_SIPp(
    native_local_accounts, tmp_path, unused_udp_port_factory, hass_admin_user,
    name, scenario, delay, required,
):
    runtime = native_local_accounts
    source = runtime.runtime.endpoints.require("Reception")
    document_id = "rfc-witness-document"
    context = await register_documents(runtime, (source,), hass_admin_user, (document_id,))
    tasks = []
    peer_port = unused_udp_port_factory()
    evidence = {"peer": "independent SIPp", "transport": "ordinary loopback UDP",
        "scope": "SIP dialog behavior; no browser, raw PCAP, namespaces or physical devices",
        "scenario": scenario, "passed": False}
    try:
        async with sipp_peer(tmp_path, peer_port, scenario=SCENARIOS / scenario) as peer:
            session, _document, command = await begin_call(runtime, source,
                f"sip:qualification@127.0.0.1:{peer_port}", document_id, context, tasks)
            await command
            await until(lambda: session.answer_committed)
            if delay is not None:
                await asyncio.sleep(delay)
                await runtime.hass.services.async_call("voip_stack", "hangup", {
                    "device_id": source.ha_device_id,
                }, blocking=True, context=context)
            assert await asyncio.wait_for(peer.wait(), 10) == 0, (tmp_path / "console.log").read_text()
            trace, receipt = trace_receipt(tmp_path)
            for value in required:
                assert value in trace, (value, trace)
            assert "INVITE sip:" in trace and "ACK sip:" in trace
            async with asyncio.timeout(4):
                while runtime.calls.sessions or not resources(runtime)["call_scoped_quiescent"]:
                    await asyncio.sleep(.01)
            evidence.update(receipt, passed=True, cleanup=resources(runtime),
                            peer_exit=peer.returncode, peer_pid=peer.pid)
    finally:
        for session in list(runtime.calls.sessions.values()):
            await runtime.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(runtime.calls.terminate_call_wait, "test_done"))
        await drain_tasks(tasks)
        (tmp_path / f"SIPP_{name.upper()}.json").write_text(json.dumps(evidence, indent=2) + "\n")
