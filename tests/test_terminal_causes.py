"""Public call causes do not confuse diagnostics with transport failure."""

import importlib
from pathlib import Path
import sys
from types import ModuleType

import pytest


PACKAGE = "voip_stack_terminal_causes_test"
package = ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack")]
sys.modules[PACKAGE] = package
outcomes = importlib.import_module(f"{PACKAGE}.drivers.sip.outcomes")
causes = importlib.import_module(f"{PACKAGE}.pbx.call.causes")
session_module = importlib.import_module(f"{PACKAGE}.pbx.call.session")
terminal = importlib.import_module(f"{PACKAGE}.drivers.sip.termination")


def test_unknown_diagnostic_is_protocol_error_and_keeps_original_detail():
    intent = terminal.parse_sip_terminal("decoder callback lost its owner").intent
    assert intent.reason == "protocol_error"
    assert intent.detail == "decoder callback lost its owner"
    assert intent.state == "transport_unreachable"  # Existing UI state vocabulary.
    assert outcomes.sip_terminal_reason("unrecognized result", "transport_unreachable") == "protocol_error"


@pytest.mark.parametrize("reason,state", [
    ("busy", "busy"), ("declined", "declined"), ("dnd", "declined"),
    ("timeout", "transport_unreachable"), ("no_answer", "idle"),
    ("auth_required_unsupported", "auth_required_unsupported"),
    ("proxy_auth_required_unsupported", "auth_required_unsupported"),
    ("media_incompatible", "media_incompatible"),
    ("transport_unreachable", "transport_unreachable"), ("cancelled", "cancelled"),
    ("local_hangup", "idle"), ("remote_hangup", "idle"), ("forwarded", "idle"),
])
def test_known_terminal_semantics_remain_distinct(reason, state):
    intent = terminal.parse_sip_terminal(reason).intent
    assert intent.reason == reason and intent.state == state
    assert intent.detail == ""
    assert outcomes.sip_terminal_reason(reason) == reason


@pytest.mark.parametrize("wire,cause", [
    (401, "auth_required_unsupported"), (407, "proxy_auth_required_unsupported"),
    (403, "forbidden"), (404, "not_found"), (408, "timeout"),
    (480, "unavailable"), (485, "ambiguous_destination"), (486, "busy"),
    (487, "cancelled"), (488, "media_incompatible"),
    (500, "remote_failure"), (503, "unavailable"), (504, "timeout"),
    (600, "busy"), (603, "declined"), (606, "media_incompatible"),
])
def test_wire_response_survives_canonical_reason(wire, cause):
    outcome = terminal.parse_sip_terminal(f"sip_{wire}", phrase="Original remote phrase")
    intent = outcome.intent
    assert intent.reason == cause
    assert intent.detail == f"sip_{wire}"
    assert outcome.observation.status == wire and outcome.observation.phrase == "Original remote phrase"
    assert outcomes.sip_terminal_reason(f"sip_{wire}") == cause
    fields = outcomes.terminal_reason_fields(f"sip_{wire}")
    assert (fields["sip_status_code"], fields["terminal_reason"]) == (wire, cause)


@pytest.mark.parametrize("detail,cause", [
    ("voicemail_complete", "completed"), ("paging_complete", "completed"),
    ("queue_agent_complete", "completed"), ("runtime_shutdown", "runtime_shutdown"),
    ("paging_ended", "unavailable"), ("removed", "cancelled"),
    ("phone_removed", "phone_removed"), ("parking_timeout", "timeout"),
    ("queue_timeout", "timeout"), ("queue_no_agents", "unavailable"),
    ("replacement_failed", "transfer_failed"), ("transfer_rolled_back", "transfer_failed"),
    ("video_handoff_restore_failed", "media_error"), ("source_connection_failed", "media_error"),
    ("automation_action_failed", "application_failed"), ("fallback_failed", "route_failed"),
    ("external_calls_disabled", "forbidden"), ("target_disabled", "unavailable"),
    ("ambiguous_extension", "ambiguous_destination"), ("invalid_dtmf", "invalid_input"),
])
def test_feature_diagnostic_does_not_expand_public_cause_namespace(detail, cause):
    intent = terminal.parse_sip_terminal(detail).intent
    assert intent.reason == cause
    assert intent.detail == (detail if cause != detail else "")
    assert intent.reason in set(causes.TerminalReason)


@pytest.mark.parametrize("detail,cause", [
    ("voicemail_menu_complete", "completed"),
    ("voicemail_menu_timeout", "timeout"),
    ("voicemail_menu_failed", "application_failed"),
    ("shutdown", "runtime_shutdown"),
])
@pytest.mark.parametrize("status,phrase", [(0, ""), (180, "Ringing")])
def test_known_application_outcome_keeps_diagnostic_without_inventing_sip_final(detail, cause, status, phrase):
    outcome = terminal.parse_sip_terminal(detail, status=status, phrase=phrase)
    intent = outcome.intent
    assert intent.reason == cause and intent.detail == detail
    assert outcome.observation.status == status and outcome.observation.phrase == phrase
    fields = outcomes.terminal_reason_fields(detail, sip_status=status)
    assert fields["reason"] == fields["terminal_reason"] == cause
    assert fields["terminal_detail"] == detail
    if status:
        assert fields["sip_status_code"] == status
    else:
        assert "sip_status_code" not in fields


@pytest.mark.parametrize("detail", ["unregistered_menu_complete", "unregistered_menu_timeout", "unregistered_menu_failed"])
def test_unknown_application_suffix_does_not_create_an_implicit_cause_mapping(detail):
    intent = terminal.parse_sip_terminal(detail).intent
    assert intent.reason == "protocol_error" and intent.detail == detail
    assert terminal.parse_sip_terminal(detail).observation.status == 0


@pytest.mark.asyncio
async def test_claimed_termination_keeps_cause_detail_and_original_response_during_cleanup():
    seen = []
    session = session_module.CallSession("cause-call", 1,
        termination_observer=lambda _session, intent: seen.append(intent))
    original = terminal.parse_sip_terminal("sip_503", phrase="Server restarting")
    preparation = terminal.prepare_termination(session, original.intent, observation=original.observation)
    session.claim_termination(original.intent, preparation=preparation)
    await session.terminate(terminal.parse_sip_terminal("sip_503").intent)
    assert session.terminal_reason == "unavailable"
    assert seen[0] is original.intent
    assert seen[0].reason == "unavailable" and seen[0].detail == "sip_503"
    observed = terminal.observed_termination(session)
    assert observed.status == 503 and observed.phrase == "Server restarting"
    assert session.termination_preparation is preparation
