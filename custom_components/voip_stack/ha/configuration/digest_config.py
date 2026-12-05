"""Explicit Digest policy and deterministic migration of pre-7.8 settings."""

from ...core.sip_auth import AccountDigestMode, ClientDigestMode

CONF_ACCOUNT_DIGEST_MODE = "digest_mode"
CONF_TRUNK_DIGEST_MODE = "trunk_digest_mode"
DIGEST_MINOR_VERSION = 8


def prepare_legacy_digest_modes(hass, entry) -> None:
    """Record the old behavior before older migrations create native records.

    Presence is provenance: accounts created by the new forms already carry
    their explicit mode, even when their parent entry has not migrated yet.
    No account is automatically opted into RFC 2069 authentication.
    """
    from .trunk_config import _legacy_trunk_is_empty

    updates = []
    for row in entry.subentries.values():
        if row.subentry_type == "phone":
            key, default, mode = CONF_ACCOUNT_DIGEST_MODE, AccountDigestMode.MD5_AUTH, AccountDigestMode
        elif row.subentry_type == "trunk":
            key, default, mode = CONF_TRUNK_DIGEST_MODE, ClientDigestMode.LEGACY_WHEN_UNOFFERED, ClientDigestMode
        else:
            continue
        value = mode(row.data.get(key, default)).value
        if key not in row.data:
            updates.append((row, {**row.data, key: value}))
    data = dict(entry.data)
    if "sip_accounts" in data:
        data["sip_accounts"] = [
            {**raw, CONF_ACCOUNT_DIGEST_MODE: AccountDigestMode(raw.get(
                CONF_ACCOUNT_DIGEST_MODE, AccountDigestMode.MD5_AUTH)).value}
            for raw in data["sip_accounts"]
        ]
    if ("trunk_enabled" in data and not _legacy_trunk_is_empty(data)
            and CONF_TRUNK_DIGEST_MODE not in data):
        data[CONF_TRUNK_DIGEST_MODE] = ClientDigestMode.LEGACY_WHEN_UNOFFERED.value
    # Validate all values before the first Config Registry mutation.
    if CONF_TRUNK_DIGEST_MODE in data:
        ClientDigestMode(data[CONF_TRUNK_DIGEST_MODE])
    for row, replacement in updates:
        hass.config_entries.async_update_subentry(entry, row, data=replacement)
    if data != entry.data:
        hass.config_entries.async_update_entry(entry, data=data)


def finish_digest_migration(hass, entry) -> None:
    """Verify stored postconditions before advancing the migration marker."""
    for row in entry.subentries.values():
        if row.subentry_type == "phone" and row.data.get("kind") != "esphome":
            AccountDigestMode(row.data[CONF_ACCOUNT_DIGEST_MODE])
        elif row.subentry_type == "trunk":
            ClientDigestMode(row.data[CONF_TRUNK_DIGEST_MODE])
    if entry.minor_version < DIGEST_MINOR_VERSION:
        hass.config_entries.async_update_entry(entry, minor_version=DIGEST_MINOR_VERSION)
