# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose live web contacts with the HA account projection."""


def bind_entry_documents(hass, runtime):
    """Compose live contacts with HA projections at the entry boundary."""
    from ..runtime.entry import runtime_data

    documents = runtime.browser_documents

    def changed(identities):
        if runtime_data(hass) is not runtime:
            return
        from ..directory.account_runtime import recompute_account_availability
        from ..presentation.browser_phone_runtime import _publish_account_state

        recompute_account_availability(hass, identities)
        if runtime.sip is None:
            # Account contact expiry still takes effect after SIP has stopped.
            # There is no active Call registry from which to publish a snapshot.
            return
        for identity in identities:
            if runtime.endpoints.get(identity) is not None:
                _publish_account_state(hass, endpoint_id=identity)

    documents.bind(hass.loop.call_later, changed)
    return documents
