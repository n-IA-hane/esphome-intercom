"""Shared live-document inputs for tests exercising the actual contact owner.

A simulated document is explicit and independent of a read subscription or a
saved card binding. Wire/browser tests should use the terminal WS protocol.
"""

from custom_components.voip_stack.pbx.account.browser_documents import BrowserDocuments


def connect_browser(runtime, endpoint_id, *, document_id=None, user_id="test-user", connection=None):
    """Install one real registry contact and return its exact cleanup token."""
    return runtime.browser_documents.acquire(
        endpoint_id, document_id or f"test-document-{endpoint_id}",
        connection if connection is not None else object(), user_id,
    )


def document_registry(counts=None):
    """Build the same contact registry for tests without HA composition."""
    documents = BrowserDocuments()
    for endpoint_id, count in (counts or {}).items():
        for index in range(count):
            documents.acquire(endpoint_id, f"test-document-{endpoint_id}-{index}", object(), "test-user")
    return documents
