"""The common SIP candidate driver preserves final results and cancellation."""

from tests.terminal_test_inputs import legacy_intent_from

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
spec = importlib.util.spec_from_file_location(f"{PACKAGE}.drivers.sip.outbound_dial", ROOT / "drivers/sip/outbound_dial.py")
driver = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = driver
spec.loader.exec_module(driver)
parse_sip_uri = importlib.import_module(f"{PACKAGE}.core.sip").parse_sip_uri
fork = importlib.import_module(f"{PACKAGE}.pbx.dial.dial_fork")
DialCandidate, DialForkController, DialDisposition = fork.DialCandidate, fork.DialForkController, fork.DialDisposition
sessions = importlib.import_module(f"{PACKAGE}.pbx.call.session")
CallSession, TerminationIntent = sessions.CallSession, sessions.TerminationIntent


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
        self.final_waits = 0

    async def invite(self, **kwargs):
        self.invite_args = kwargs
        self.invite_sent_at = asyncio.get_running_loop().time()
        self.started.set()
        if self.first == "in_call":
            self.dialog = object()
        return self.first

    async def wait_for_final(self, timeout=None):
        self.final_waits += 1
        self.waiting.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.final == "in_call":
            self.dialog = object()
        return self.final

    def request_cancel(self):
        self.cancelled += 1


def attempt(client):
    return SimpleNamespace(
        client=client,
        uri=parse_sip_uri("sip:desk@phone.example:5071;transport=tcp"),
        member="Desk",
        target_display_name=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("selected_name", "explicit_name", "expected_name"),
    [
        (None, None, "Desk"),
        ("Casa", None, "Casa"),
        ("Casa", "Reception", "Reception"),
        ("Casa", "", ""),
    ],
)
async def test_candidate_display_name_preserves_selection_and_explicit_override(
    selected_name, explicit_name, expected_name
):
    """Presentation cannot replace the selected account or its SIP destination."""
    client = Client(first="in_call")
    leg = attempt(client)
    leg.target_display_name = selected_name

    result = await driver.async_dial_outbound_leg(leg, display_name=explicit_name)

    assert result.answered and client.dialog is not None
    assert client.invite_args["target_display_name"] == expected_name
    assert client.invite_args["target"] == "desk"
    assert client.invite_args["request_uri"] == str(leg.uri)
    assert client.invite_args["remote_sip_port"] == 5071
    assert leg.member == "Desk"
    assert client.final_waits == 0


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
@pytest.mark.parametrize("first", ["ringing", "progress"])
async def test_ringing_deadline_requests_cancel_and_reports_no_answer(first):
    client = Client(first=first, gate=asyncio.Event())
    result = await driver.async_dial_outbound_leg(attempt(client), ringing_timeout=.01)
    assert result.disposition is DialDisposition.TIMEOUT and result.reason == "no_answer"
    assert client.cancelled == 1 and client.dialog is None


@pytest.mark.parametrize(("provisional", "cause"), [
    (0, "transport_unreachable"), (100, "unavailable"), (180, "no_answer"), (183, "no_answer"),
])
def test_offer_expiry_uses_invite_progress_without_fabricating_a_final_response(provisional, cause):
    # A retry may have left an earlier authentication challenge in the diagnostics.
    client = Client(status=407)
    client.invite_progress_status = provisional
    result = driver.expired_invite(client)
    assert result.terminal_reason.value == cause
    assert result.disposition is (DialDisposition.TIMEOUT if provisional > 100 else DialDisposition.UNAVAILABLE)
    assert not hasattr(result, "status")


@pytest.mark.asyncio
@pytest.mark.parametrize("ringing_timeout", [None, 0])
async def test_unlimited_ringing_waits_until_answer_and_keeps_answer_mode(ringing_timeout):
    gate = asyncio.Event()
    client = Client(gate=gate)
    task = asyncio.create_task(driver.async_dial_outbound_leg(attempt(client),
        ringing_timeout=ringing_timeout, answer_mode="Auto", audio_direction="recvonly"))
    await client.waiting.wait()
    assert not task.done() and not client.cancelled
    gate.set()
    assert (await task).answered
    assert client.invite_args["answer_mode"] == "Auto"
    assert client.invite_args["audio_direction"] == "recvonly"


@pytest.mark.asyncio
async def test_parent_termination_releases_pending_candidate_without_accepting_late_answer():
    client = Client(gate=asyncio.Event())
    session = CallSession("source", 1)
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
    session.claim_termination(legacy_intent_from(TerminationIntent, "cancelled"))
    outcome = await asyncio.wait_for(task, 1)
    client.gate.set()
    assert not outcome.outcome.answered and outcome.winner is None
    assert closed and not accepted and client.dialog is None


@pytest.mark.asyncio
async def test_staged_attempt_publishes_progress_before_final_observation():
    """The browser/inbound owner can publish while the final answer is withheld."""
    gate, events = asyncio.Event(), []
    client = Client(gate=gate)
    leg = attempt(client)
    dial = await driver.async_start_outbound_dial(client=client, uri=leg.uri,
        member=leg.member, on_state=events.append)
    assert dial.initial_result == "ringing"
    assert not client.waiting.is_set() and client.dialog is None
    events.append("media_descriptor")
    waiter = asyncio.create_task(dial.wait())
    await client.waiting.wait()
    assert not waiter.done()
    events.append("browser_ready")
    gate.set()
    assert (await waiter).answered
    assert events == ["calling", "remote_ringing", "media_descriptor", "browser_ready", "in_call"]


@pytest.mark.asyncio
async def test_back_to_back_180_and_200_still_publish_progress_first():
    events = []
    class FastPeer(Client):
        async def invite(self, **kwargs):
            await super().invite(**kwargs)
            self.dialog = object()
            return "ringing"
    client = FastPeer()
    leg = attempt(client)
    dial = await driver.async_start_outbound_dial(client=client, uri=leg.uri,
        member=leg.member, on_state=events.append)
    events.append("published")
    assert (await dial.wait()).answered
    assert events == ["calling", "remote_ringing", "published", "in_call"]
    assert client.final_waits == 0


@pytest.mark.asyncio
async def test_final_response_has_one_observer_and_one_diagnostic_snapshot():
    gate, client = asyncio.Event(), Client(final="sip_503", status=503)
    client.gate = gate
    dial = driver.OutboundDial(client, "ringing")
    first, second = asyncio.create_task(dial.wait()), asyncio.create_task(dial.wait())
    await client.waiting.wait()
    gate.set()
    a, b = await asyncio.gather(first, second)
    assert a is b and client.final_waits == 1
    assert a.status == 503 and a.response_reason == "Remote answer"
    assert a.terminal_reason.value == "unavailable" and a.detail == "sip_503"
    client.last_sip_status_code, client.last_sip_reason = 200, "Unrelated transaction"
    assert await dial.wait() is a
    assert a.status == 503 and a.response_reason == "Remote answer"


@pytest.mark.asyncio
async def test_immediate_failure_captures_wire_diagnostics_before_publication():
    client = Client(first="sip_503", status=503)
    leg = attempt(client)
    dial = await driver.async_start_outbound_dial(client=client, uri=leg.uri, member=leg.member)
    client.last_sip_status_code, client.last_sip_reason = 200, "Unrelated transaction"
    outcome = await dial.wait()
    assert (outcome.status, outcome.response_reason) == (503, "Remote answer")
    assert client.final_waits == 0


@pytest.mark.asyncio
async def test_paging_budget_is_spent_from_invite_not_first_progress():
    class SlowProgress(Client):
        async def invite(self, **kwargs):
            value = await super().invite(**kwargs)
            self.invite_sent_at -= 1
            return value
    client = SlowProgress(gate=asyncio.Event())
    outcome = await driver.async_dial_outbound_leg(attempt(client),
        ringing_timeout=.01, deadline_from_invite=True)
    assert outcome.reason == "no_answer" and client.cancelled == 1


@pytest.mark.asyncio
async def test_answer_already_accepted_wins_expired_application_deadline():
    client = Client()
    dial = driver.OutboundDial(client, "ringing",
        ringing_deadline=asyncio.get_running_loop().time() - 1)
    client.dialog = object()
    assert (await dial.wait()).answered
    assert client.cancelled == client.final_waits == 0


@pytest.mark.asyncio
async def test_answer_committed_during_timeout_cancellation_wins():
    class RacingPeer(Client):
        async def wait_for_final(self, timeout=None):
            self.waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.dialog = object()
                raise
    client = RacingPeer()
    result = await driver.async_dial_outbound_leg(attempt(client), ringing_timeout=.001)
    assert result.answered and client.cancelled == 0


@pytest.mark.asyncio
async def test_cancelling_staged_wait_cancels_the_physical_attempt():
    client = Client(gate=asyncio.Event())
    dial = driver.OutboundDial(client, "ringing")
    task = asyncio.create_task(dial.wait())
    await client.waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    client.gate.set()
    assert client.cancelled == 1 and client.dialog is None
    assert dial._task.done()


@pytest.mark.asyncio
async def test_progress_callback_failure_does_not_leave_an_unowned_attempt():
    client = Client(gate=asyncio.Event())
    def fail_publication(state):
        if state == "remote_ringing":
            raise RuntimeError("publication revoked")
    with pytest.raises(RuntimeError, match="publication revoked"):
        await driver.async_dial_outbound_leg(attempt(client), on_state=fail_publication)
    assert client.cancelled == 1 and not client.waiting.is_set()


@pytest.mark.asyncio
async def test_unsent_transport_failure_has_no_invite_based_deadline():
    class Unreachable(Client):
        async def invite(self, **kwargs):
            self.invite_sent_at = None
            return "transport_unreachable"
    client = Unreachable(status=0)
    outcome = await driver.async_dial_outbound_leg(attempt(client),
        ringing_timeout=1, deadline_from_invite=True)
    assert outcome.terminal_reason.value == "transport_unreachable"
    assert client.final_waits == 0


@pytest.mark.asyncio
async def test_final_protocol_error_is_normalized_and_requests_cleanup():
    class BrokenPeer(Client):
        async def wait_for_final(self, timeout=None):
            raise OSError("read failure")
    client = BrokenPeer(status=0)
    outcome = await driver.OutboundDial(client, "ringing").wait()
    assert outcome.terminal_reason.value == "protocol_error"
    assert outcome.disposition is DialDisposition.PROTOCOL_ERROR
    assert outcome.detail == "error" and client.cancelled == 1
