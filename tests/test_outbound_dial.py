"""The common SIP candidate driver preserves final results and cancellation."""

import asyncio
import importlib.util
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest


PACKAGE = "voip_stack_outbound_dial_test"
ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"
package = ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
spec = importlib.util.spec_from_file_location(f"{PACKAGE}.outbound_dial", ROOT / "outbound_dial.py")
driver = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = driver
spec.loader.exec_module(driver)
parse_sip_uri = importlib.import_module(f"{PACKAGE}.core.sip").parse_sip_uri
fork = importlib.import_module(f"{PACKAGE}.dial_fork")
DialCandidate, DialForkController, DialDisposition = fork.DialCandidate, fork.DialForkController, fork.DialDisposition
sessions = importlib.import_module(f"{PACKAGE}.endpoint_session")
EndpointCallSession, TerminationIntent = sessions.EndpointCallSession, sessions.TerminationIntent


class Client:
    def __init__(self, *, first="ringing", final="in_call", status=200, gate=None):
        self.first, self.final, self.last_sip_status_code = first, final, status
        self.last_sip_reason = "Remote answer"
        self.dialog = None
        self.gate = gate
        self.started = asyncio.Event()
        self.waiting = asyncio.Event()
        self.cancelled = 0
        self.invite_args = None

    async def invite(self, **kwargs):
        self.invite_args = kwargs
        self.invite_sent_at = asyncio.get_running_loop().time()
        self.started.set()
        if self.first == "in_call":
            self.dialog = object()
        return self.first

    async def wait_for_final(self, timeout=None):
        self.waiting.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.final == "in_call":
            self.dialog = object()
        return self.final

    def request_cancel(self):
        self.cancelled += 1


def attempt(client):
    return SimpleNamespace(client=client, uri=parse_sip_uri("sip:desk@phone.example:5071;transport=tcp"),
                           member="Desk")


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["in_call", "ringing", "calling", "remote_ringing"])
async def test_fast_and_provisional_answers_preserve_one_dialog(first):
    client, states = Client(first=first), []
    result = await driver.async_dial_outbound_leg(attempt(client), on_state=states.append)
    assert result.answered and client.dialog is not None
    assert client.invite_args["target"] == "desk"
    assert client.invite_args["remote_sip_port"] == 5071
    assert states == (["calling", "in_call"] if first == "in_call"
                      else ["calling", "remote_ringing", "in_call"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("result", "status", "disposition"), [
    ("busy", 486, DialDisposition.BUSY),
    ("declined", 603, DialDisposition.DECLINED),
    ("media_incompatible", 488, DialDisposition.MEDIA_INCOMPATIBLE),
    ("auth_required_unsupported", 401, DialDisposition.AUTH_FAILED),
    ("sip_503", 503, DialDisposition.UNAVAILABLE),
])
async def test_failed_attempt_retains_remote_status_and_diagnostic(result, status, disposition):
    outcome = await driver.async_dial_outbound_leg(attempt(Client(first=result, status=status)))
    assert (outcome.disposition, outcome.status, outcome.reason, outcome.response_reason) == (
        disposition, status, result, "Remote answer")


@pytest.mark.asyncio
async def test_ringing_deadline_requests_cancel_and_reports_no_answer():
    client = Client(gate=asyncio.Event())
    result = await driver.async_dial_outbound_leg(attempt(client), ringing_timeout=.01)
    assert result.disposition is DialDisposition.TIMEOUT and result.reason == "no_answer"
    assert client.cancelled == 1 and client.dialog is None


@pytest.mark.asyncio
async def test_unlimited_ringing_waits_until_answer_and_keeps_answer_mode():
    gate = asyncio.Event()
    client = Client(gate=gate)
    task = asyncio.create_task(driver.async_dial_outbound_leg(attempt(client),
        ringing_timeout=None, answer_mode="Auto", audio_direction="recvonly"))
    await client.waiting.wait()
    assert not task.done() and not client.cancelled
    gate.set()
    assert (await task).answered
    assert client.invite_args["answer_mode"] == "Auto"
    assert client.invite_args["audio_direction"] == "recvonly"


@pytest.mark.asyncio
async def test_parent_termination_releases_pending_candidate_without_accepting_late_answer():
    client = Client(gate=asyncio.Event())
    session = EndpointCallSession("source", 1)
    closed, accepted = [], []

    async def dial():
        return await driver.async_dial_outbound_leg(attempt(client))

    async def close(mode):
        closed.append(mode)
        client.request_cancel()

    candidate = DialCandidate("destination", dial, close)
    task = asyncio.create_task(DialForkController(session, (candidate,)).run(
        lambda *_: accepted.append(True) or True))
    await client.waiting.wait()
    session.claim_termination(TerminationIntent("cancelled"))
    outcome = await asyncio.wait_for(task, 1)
    client.gate.set()
    assert not outcome.outcome.answered and outcome.winner is None
    assert closed and not accepted and client.dialog is None
