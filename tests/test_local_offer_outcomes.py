"""One local-offer outcome contract for both original SIP dialog roles.

Both owners are UAC of the re-INVITE transaction, even when the original call
arrived at the listener. RFC3261 14.1 applies equally. A clean 488 is deliberately
a preservation control: optional media rejection must not end working audio.
"""

from enum import StrEnum

import pytest

from .support.local_offer_wire import observe_client_offer, observe_listener_offer


class ExpectedOutcome(StrEnum):
    STAGED = "accepted"
    UNCHANGED = "refused"
    RETRYABLE = "retryable"
    NOT_SENT = "not_sent"
    SUPERSEDED = "superseded"
    ENDED = "dialog_ended"


@pytest.mark.parametrize("owner", ["client", "listener"])
@pytest.mark.parametrize("mode,blocked_by", [
    ("not_sent", "busy"), ("not_sent_invalid", "invalid_offer"),
])
async def test_unsent_offer_exposes_its_specific_blocker_without_changing_the_dialog(owner, mode, blocked_by):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe(mode)
    assert result["outcome"] == "not_sent" and result["blocked_by"] == blocked_by
    assert not result["sent"] and not result["candidate"] and not result["prepared"]
    assert result["dialog_retained"] and result["previous_contract_retained"]
    assert "INVITE" not in result["wire_methods"] and "BYE" not in result["wire_methods"]


@pytest.mark.parametrize("owner", ["client", "listener"])
@pytest.mark.parametrize("response,expected", [
    ("accepted", ExpectedOutcome.STAGED),
    ("rejected488", ExpectedOutcome.UNCHANGED),
    ("glare491", ExpectedOutcome.RETRYABLE),
    ("not_sent", ExpectedOutcome.NOT_SENT),
    ("superseded", ExpectedOutcome.SUPERSEDED),
    ("lost481", ExpectedOutcome.ENDED),
    ("timeout408", ExpectedOutcome.ENDED),
    ("audio_rejected", ExpectedOutcome.ENDED),
    ("unoffered_codec", ExpectedOutcome.ENDED),
    ("empty_answer", ExpectedOutcome.ENDED),
    ("wrong_content_type", ExpectedOutcome.ENDED),
    ("timeout", ExpectedOutcome.ENDED),
])
async def test_local_offer_has_the_same_settled_outcome_for_each_dialog_owner(owner, response, expected):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe(response)
    methods = result["wire_methods"]
    assert result["outcome"] == expected.value
    if response in {"not_sent", "superseded"}:
        assert not result["sent"]
        assert "INVITE" not in methods
    else:
        assert result["sent"]
        assert "INVITE" in methods
        if response != "timeout":
            assert "ACK" in methods
    if expected is ExpectedOutcome.STAGED:
        # The old descriptor remains authoritative until explicit commit, while
        # the complete newly accepted audio contract is present in the candidate.
        assert result["candidate"]
        assert result["identity_rejected"]
        assert result["candidate_audio_port"] == 42000
        assert result["dialog_retained"] and result["prepared"]
        assert result["previous_contract_retained"]
        assert result["old_audio_port"] == 41000
        assert "BYE" not in methods
    elif expected in {ExpectedOutcome.UNCHANGED, ExpectedOutcome.RETRYABLE,
                      ExpectedOutcome.NOT_SENT, ExpectedOutcome.SUPERSEDED}:
        assert not result["candidate"] and not result["prepared"]
        assert result["dialog_retained"] and result["previous_contract_retained"]
        assert result["old_audio_port"] == 41000
        assert "BYE" not in methods
    else:
        assert not result["candidate"] and not result["prepared"]
        assert not result["dialog_retained"], (
            f"{owner}: {response} left an unusable or lost dialog active: {result}"
        )
        if response not in {"lost481", "timeout408"}:
            assert "BYE" in methods, result


@pytest.mark.parametrize("owner", ["client", "listener"])
async def test_compensation_returns_the_new_answer_staged_before_publication(owner):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe("accepted", compensate=True)
    assert result["compensated_port"] == 43000
    assert result["compensated_frame_ms"] == 40
    assert result["accepted_baseline_retained"]
    assert result["compensation_staged"]
    assert result["published_port"] == 43000
    assert result["wire_methods"].count("INVITE") == 2
    assert "BYE" not in result["wire_methods"]


@pytest.mark.parametrize("owner", ["client", "listener"])
async def test_cancellation_after_sending_offer_retires_the_uncertain_dialog(owner):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe("cancelled")
    assert result["outcome"] == "cancelled"
    assert result["sent"]
    assert not result["dialog_retained"]
    assert not result["candidate"] and not result["prepared"]
    assert "BYE" in result["wire_methods"]


@pytest.mark.parametrize("owner", ["client", "listener"])
@pytest.mark.parametrize("response", ["reliable_answer", "reliable_final_changed", "reliable_final_488",
                                      "reliable_duplicate", "reliable_out_of_order"])
async def test_reliable_provisional_answer_is_pracked_and_remains_authoritative(owner, response):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe(response)
    assert "PRACK" in result["wire_methods"], result
    assert result["outcome"] == ExpectedOutcome.STAGED.value
    assert result["candidate_audio_port"] == 42000
    assert result["dialog_retained"] and result["previous_contract_retained"]
    assert result["prepared"]
    assert "ACK" in result["wire_methods"]
    assert "BYE" not in result["wire_methods"]


@pytest.mark.parametrize("owner", ["client", "listener"])
async def test_prack_timeout_obeys_the_local_offer_deadline(owner):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe("reliable_prack_timeout")
    assert "PRACK" in result["wire_methods"]
    assert result["outcome"] == ExpectedOutcome.ENDED.value
    assert not result["dialog_retained"] and not result["candidate"]
    assert "BYE" in result["wire_methods"]


@pytest.mark.parametrize("owner", ["client", "listener"])
async def test_unusable_answer_is_acked_and_ended_at_the_accepted_refreshed_target(owner):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe("changed_contact_invalid")
    assert result["outcome"] == ExpectedOutcome.ENDED.value
    assert not result["dialog_retained"]
    targets = {method: uri for method, uri in result["wire_targets"]}
    assert targets["ACK"].startswith("sip:replacement@")
    assert targets["BYE"].startswith("sip:replacement@")


@pytest.mark.parametrize("owner", ["client", "listener"])
async def test_prack_keeps_the_established_dialog_route(owner):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe("reliable_routed")
    assert result["outcome"] == ExpectedOutcome.STAGED.value
    assert len(result["prack_routes"]) == 1
    assert "sip:proxy@127.0.0.1:" in result["prack_routes"][0]
    assert ";lr" in result["prack_routes"][0]


@pytest.mark.parametrize("owner", ["client", "listener"])
async def test_invalid_reliable_sequence_ends_uncertain_offer_with_typed_result(owner):
    observe = observe_client_offer if owner == "client" else observe_listener_offer
    result = await observe("reliable_invalid_rseq")
    assert result["outcome"] == ExpectedOutcome.ENDED.value
    assert not result["dialog_retained"] and not result["candidate"]
    assert "PRACK" not in result["wire_methods"]
    assert "BYE" in result["wire_methods"]
