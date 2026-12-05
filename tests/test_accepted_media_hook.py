"""Required accepted publication is synchronous and distinct from observers."""

import pytest

from custom_components.voip_stack.core.sip_dialog import (
    AcceptedMediaCommitResult, AcceptedMediaSuperseded,
    commit_accepted_media, notify_media_commit,
)


def test_required_publication_precedes_observation_and_keeps_exact_contract():
    contract = object()
    events = []
    result = commit_accepted_media(lambda actual: events.append(("required", actual)), contract)
    assert result is AcceptedMediaCommitResult.COMMITTED
    notify_media_commit(lambda actual: events.append(("observer", actual)), contract)
    assert events == [("required", contract), ("observer", contract)]


def test_only_explicit_owner_supersession_is_a_nonfailure_result():
    def superseded(_actual):
        raise AcceptedMediaSuperseded("The captured participation moved")

    assert commit_accepted_media(superseded, object()) is AcceptedMediaCommitResult.SUPERSEDED


def test_real_required_publication_failure_is_not_an_observer_error():
    failure = OSError("required media publication failed")

    def failed(_actual):
        raise failure

    with pytest.raises(OSError, match="required media publication") as raised:
        commit_accepted_media(failed, object())
    assert raised.value is failure


def test_async_required_callback_is_rejected_before_it_can_run():
    called = []

    async def invalid(actual):
        called.append(actual)

    with pytest.raises(TypeError, match="must be synchronous"):
        commit_accepted_media(invalid, object())
    assert not called


def test_generic_awaitable_required_result_is_also_rejected():
    class InvalidAwaitable:
        def __await__(self):
            raise AssertionError("Required publication cannot be scheduled later")
            yield

    with pytest.raises(TypeError, match="must be synchronous"):
        commit_accepted_media(lambda _actual: InvalidAwaitable(), object())


def test_observer_failure_cannot_change_a_successful_required_result(caplog):
    def observer(_actual):
        raise ValueError("controlled observer failure")

    contract = object()
    result = commit_accepted_media(None, contract)
    notify_media_commit(observer, contract)
    assert result is AcceptedMediaCommitResult.COMMITTED
    assert "Committed SIP media observer failed" in caplog.text
