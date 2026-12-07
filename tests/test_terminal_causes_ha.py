"""Real SIP outcomes project canonical causes, wire details and released calls."""

from tests.terminal_test_inputs import legacy_intent_from

import asyncio

import pytest

from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state

from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_browser_phone_policy_ha import browser_lab as browser_lab, originate

pytestmark = pytest.mark.ha


def observe(lab):
    events = []
    remove = lab.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(dict(event.data)))
    return events, remove


async def finished(lab, session, events, reason, *, detail="", status=0, response=""):
    await asyncio.wait_for(session.terminated.wait(), 3)
    await lab.hass.async_block_till_done()
    terminal = [event for event in events if event.get("call_id") == session.call_id
                and event.get("type") in {"ended", "missed", "failed"}]
    assert terminal
    assert all(event.get("reason") == event.get("terminal_reason") == reason for event in terminal)
    assert all(event.get("terminal_detail", "") == detail for event in terminal)
    assert reason in set(TerminalReason)
    state = _account_state(lab.hass, "browser")
    assert state["terminal_reason"] == reason and state["terminal_detail"] == detail
    if status:
        assert all(event["sip_status_code"] == status for event in terminal)
        assert state["sip_status_code"] == status
    if response:
        assert all(event["last_sip_reason"] == response for event in terminal)
        assert state["last_sip_reason"] == response
    assert_call_resources_released(lab)


@pytest.mark.parametrize("status,phrase,reason,detail", [
    (486, "Desk busy", "busy", ""),
    (603, "Declined at desk", "declined", ""),
    (488, "Media rejected", "media_incompatible", ""),
    (401, "Authentication required", "auth_required_unsupported", ""),
    (407, "Proxy authentication required", "proxy_auth_required_unsupported", ""),
    (408, "Remote timer expired", "timeout", "sip_408"),
    (487, "Remote transaction cancelled", "cancelled", ""),
    (500, "Remote service fault", "remote_failure", "sip_500"),
    (503, "Remote maintenance", "unavailable", "sip_503"),
])
async def test_remote_final_response_keeps_original_wire_result(browser_lab, monkeypatch, status, phrase, reason, detail):
    lab = browser_lab
    phone = lab.phones[0]
    phone.auto_answer = False
    events, remove = observe(lab)
    try:
        session = await originate(lab)

        def respond(request, address, code, body=b""):
            if code < 300:
                return original(request, address, code, body)
            headers = [(key, request.header(key)) for key in ("Via", "From", "Call-ID", "CSeq")]
            headers.append(("To", request.header("To") + ";tag=terminal-cause"))
            phone.transport.sendto(sip.build_response(code, phrase, headers, body), address)

        original = phone.respond
        monkeypatch.setattr(phone, "respond", respond)
        phone.final_status = status
        # Reject every attempt, including the single OPTIONS-profile fallback.
        phone.auto_answer = True
        phone.answer()
        await finished(lab, session, events, reason, detail=detail, status=status, response=phrase)
    finally:
        remove()


@pytest.mark.parametrize("raw,reason,detail", [
    ("no_answer", "no_answer", ""),
    ("timeout", "timeout", ""),
    ("transport_unreachable", "transport_unreachable", ""),
    ("cancelled", "cancelled", ""),
    ("voicemail_complete", "completed", "voicemail_complete"),
    ("video_handoff_restore_failed", "media_error", "video_handoff_restore_failed"),
    ("unexpected worker diagnostic", "protocol_error", "unexpected worker diagnostic"),
])
async def test_authoritative_cause_ignores_stale_phone_view_and_releases_candidate(browser_lab, raw, reason, detail):
    lab = browser_lab
    lab.phones[0].auto_answer = False
    events, remove = observe(lab)
    try:
        session = await originate(lab)
        # Features can no longer stage a competing terminal payload. A stale
        # delivered view must likewise never replace the owner's final cause.
        lab.runtime.browser_phone_states["browser"].update(reason="stale feature diagnostic",
            terminal_reason="stale feature diagnostic", terminal_detail="stale feature diagnostic")
        await EndpointTerminationHandler(lab.hass).terminate(session.call_id, legacy_intent_from(TerminationIntent, raw))
        await finished(lab, session, events, reason, detail=detail)
        assert any(request.method == "CANCEL" for request in lab.phones[0].requests)
    finally:
        remove()
