"""Presence identity and expiry contract without any call/media machinery."""

import pytest

from custom_components.voip_stack.pbx.account.browser_documents import (
    BrowserDocuments,
    DOCUMENT_LEASE_SECONDS,
    DOCUMENT_RENEW_SECONDS,
)


def test_aliases_share_document_and_reconnect_cleanup_cannot_withdraw_successor():
    now = [0.0]
    documents = BrowserDocuments(clock=lambda: now[0])
    old_connection, new_connection = object(), object()
    first = documents.acquire("account", "document", old_connection, "user")
    alias = documents.acquire("account", "document", old_connection, "user")
    assert documents.count("account") == 1 and alias.token is first.token
    second_document = documents.acquire("account", "second", old_connection, "user")
    assert documents.count("account") == 2
    replacement = documents.acquire("account", "document", new_connection, "user")
    assert replacement.token is not first.token
    assert not documents.withdraw(first)
    assert not documents.is_current(first)
    assert documents.is_current(replacement)
    assert documents.renew("document", old_connection, "user") == ()
    assert documents.withdraw(second_document)
    assert documents.count("account") == 1
    assert documents.withdraw(replacement)
    assert not documents.counts


def test_epoch_reset_on_same_ha_connection_revokes_old_cleanup_and_renewal():
    documents = BrowserDocuments()
    connection = object()
    old = documents.acquire(
        "account", "document", connection, "user", connection_epoch=2
    )
    current = documents.acquire(
        "account", "document", connection, "user", connection_epoch=3
    )
    assert not documents.withdraw(old)
    assert documents.renew("document", connection, "user", connection_epoch=2) == ()
    with pytest.raises(ValueError, match="superseded"):
        documents.acquire("account", "document", connection, "user", connection_epoch=1)
    assert documents.is_current(current)


def test_expiry_does_not_resurrect_through_renew_and_notifies_only_affected_accounts():
    now = [10.0]
    documents = BrowserDocuments(clock=lambda: now[0])
    changes, timers = [], []

    class Timer:
        cancelled = False

        def cancel(self):
            self.cancelled = True

    def schedule(delay, callback):
        timer = Timer()
        timers.append((delay, callback, timer))
        return timer

    documents.bind(schedule, changes.append)
    connection = object()
    documents.acquire("first", "document", connection, "user", lease_seconds=5)
    documents.acquire("second", "document", connection, "user", lease_seconds=10)
    now[0] = 15
    assert documents.count("first") == 0
    assert documents.expire() == {"first"}
    assert changes[-1] == {"first"}
    assert documents.renew("document", connection, "user") == ("second",)
    assert documents.count("first") == 0
    assert sum(not timer.cancelled for _, _, timer in timers) == 1
    documents.close()
    assert not documents.counts
    assert all(timer.cancelled for _, _, timer in timers)


def test_account_rename_preserves_connection_and_original_cleanup_identity():
    documents = BrowserDocuments()
    contact = documents.acquire("old", "document", object(), "user")
    records = documents.snapshot()
    documents.rekey_accounts({"old": "new"})
    assert documents.count("old") == 0 and documents.count("new") == 1
    assert documents.withdraw(contact)
    documents.restore(records)
    documents.acquire("new", "document", object(), "user")
    with pytest.raises(ValueError, match="collides"):
        documents.rekey_accounts({"old": "new"}, apply=False)
    assert documents.count("old") == documents.count("new") == 1


def test_presence_does_not_carry_permission_or_media_state_and_counts_are_read_only():
    documents = BrowserDocuments()
    connection = object()
    record = documents.acquire("account", "document", connection, "limited-user")
    assert documents.is_current(record)
    with pytest.raises(ValueError, match="another authenticated user"):
        documents.acquire("account", "document", object(), "different-user")
    assert documents.renew("document", connection, "different-user") == ()
    with pytest.raises(TypeError):
        documents.counts["account"] = 8
    assert documents.count("account") == 1


def test_alias_subscription_cleanup_keeps_other_handle_and_never_touches_reconnect():
    documents = BrowserDocuments()
    connection = object()
    device = documents.subscribe("account", "document", connection, "user")
    endpoint = documents.subscribe("account", "document", connection, "user")
    assert documents.count("account") == 1
    assert not documents.unsubscribe(device)
    assert documents.is_current(endpoint.contact)
    assert not documents.unsubscribe(device)
    successor = documents.subscribe("account", "document", object(), "user")
    assert not documents.unsubscribe(endpoint)
    assert documents.is_current(successor.contact)
    assert documents.unsubscribe(successor)
    assert documents.count("account") == 0


def test_delayed_renewal_frozen_document_expiry_and_explicit_reacquisition():
    now = [0.0]
    documents = BrowserDocuments(clock=lambda: now[0])
    connection = object()
    initial = documents.subscribe("account", "document", connection, "user")
    # One delayed renewal at 40 seconds remains inside the approved 60-second lease.
    now[0] = 40
    assert documents.renew("document", connection, "user") == ("account",)
    now[0] = 99.9
    assert documents.is_current(initial.contact)
    # Frozen JavaScript cannot renew; an otherwise alive socket does not
    # manufacture a responsive document after the independently owned lease.
    now[0] = 100
    assert documents.expire() == {"account"}
    assert documents.renew("document", connection, "user") == ()
    resumed = documents.subscribe("account", "document", connection, "user")
    assert resumed.contact.token is not initial.contact.token
    assert not documents.unsubscribe(initial)
    assert documents.is_current(resumed.contact)


def test_approved_presence_defaults_and_exact_expiry_after_last_valid_renewal():
    assert DOCUMENT_LEASE_SECONDS == 60.0
    assert DOCUMENT_RENEW_SECONDS == 20.0
    now = [0.0]
    documents = BrowserDocuments(clock=lambda: now[0])
    connection = object()
    first = documents.subscribe("first", "document", connection, "limited-user")
    second = documents.subscribe("second", "document", connection, "limited-user")
    independent = documents.subscribe(
        "first", "another-document", connection, "limited-user"
    )
    assert (
        first.contact.expires_at
        == second.contact.expires_at
        == independent.contact.expires_at
        == 60.0
    )
    now[0] = 20.0
    assert documents.renew("document", connection, "limited-user") == (
        "first",
        "second",
    )
    assert {
        row.expires_at for row in documents.snapshot() if row.document_id == "document"
    } == {80.0}
    now[0] = 59.999
    assert documents.count("first") == 2 and documents.count("second") == 1
    now[0] = 60.0
    assert documents.expire() == {"first"}
    assert documents.count("first") == documents.count("second") == 1
    now[0] = 79.999
    assert documents.is_current(first.contact) and documents.is_current(second.contact)
    now[0] = 80.0
    assert documents.expire() == {"first", "second"}
    assert documents.renew("document", connection, "limited-user") == ()
    assert not documents.counts
    documents.close()


def test_approved_presence_lease_does_not_delay_disconnect_or_revive_old_epoch():
    now = [0.0]
    documents = BrowserDocuments(clock=lambda: now[0])
    connection = object()
    old = documents.subscribe(
        "account", "document", connection, "user", connection_epoch=1
    )
    now[0] = 10.0
    assert documents.unsubscribe(old)
    assert documents.count("account") == 0
    current = documents.subscribe(
        "account", "document", connection, "user", connection_epoch=2
    )
    assert current.contact.expires_at == 70.0
    now[0] = 20.0
    assert documents.renew("document", connection, "user", connection_epoch=1) == ()
    assert not documents.unsubscribe(old)
    assert documents.snapshot() == (current.contact,)
    assert documents.is_current(current.contact)
    assert documents.unsubscribe(current)
    assert not documents.counts
    documents.close()
