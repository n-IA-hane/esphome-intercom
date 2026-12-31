# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Add or edit one CardDAV address book as an ``address_book`` subentry."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol

from homeassistant.config_entries import ConfigSubentry, ConfigSubentryFlow
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from ...pbx.contacts.source import AddressBookRef, SourceError, origin_of
from .runtime import ADDRESS_BOOK_SUBENTRY, SHARE_MODES, precedence_of
from .sync import (
    DEFAULT_INTERVAL_MINUTES,
    MAX_INTERVAL_MINUTES,
    MIN_INTERVAL_MINUTES,
    build_adapter,
)

_LOGGER = logging.getLogger(__name__)

_ERRORS = {"auth": "invalid_auth", "tls": "tls_error"}


def _origin(url: str) -> str:
    """Where credentials are sent, as the adapter sees it; empty when the URL has no valid origin."""
    try:
        return origin_of(url.strip())
    except SourceError:
        return ""


def normalized_url(url: str) -> str:
    """The URL as it identifies a source: lowercase scheme and host, no default port, one slash less."""
    parts = urlsplit(url.strip())
    path = parts.path[:-1] if parts.path.endswith("/") else parts.path
    return f"{_origin(url)}{path}" + (f"?{parts.query}" if parts.query else "")


class AddressBookSubentryFlowHandler(ConfigSubentryFlow):
    """Connection, then the address books to sync, then sync and sharing options."""

    _current: ConfigSubentry | None = None
    _connection: dict[str, Any]
    _found: tuple[AddressBookRef, ...] = ()
    _collections: list[str]

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        return await self._connect(user_input)

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None):
        self._current = self._get_reconfigure_subentry()
        return await self._connect(user_input)

    # -- step 1: connection -------------------------------------------------

    async def _connect(self, user_input: dict[str, Any] | None):
        previous = dict(self._current.data) if self._current is not None else {}
        errors: dict[str, str] = {}
        values = {**previous, **(user_input or {})}
        if user_input is not None:
            url = str(user_input.get("url", "")).strip()
            username = str(user_input.get("username", "")).strip()
            password = user_input.get("password") or ""
            error = None
            if not password and previous:
                # A blank password keeps the saved one only for the same server and login.
                origin = _origin(url)
                if (origin and origin == _origin(str(previous.get("url", "")))
                        and username == previous.get("username")
                        and (user_input.get("verify_tls", True) or not previous.get("verify_tls", True))):
                    password = previous.get("password", "")
                else:
                    error = "password_required"
            candidate = {
                "url": url,
                "username": username,
                "password": password,
                "verify_tls": bool(user_input.get("verify_tls", True)),
                "allow_http": bool(user_input.get("allow_http", False)),
            }
            found: tuple[AddressBookRef, ...] = ()
            if error is None:
                error, found = await self._validate(candidate)
            if error is None:
                self._connection = candidate
                self._found = found
                if len(found) > 1:
                    return await self.async_step_collections()
                self._collections = [found[0].url]
                return await self.async_step_options()
            errors["base"] = error
        return self.async_show_form(
            step_id="user",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("url", default=values.get("url", "")): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.URL)
                    ),
                    vol.Optional("username", default=values.get("username", "")): TextSelector(),
                    vol.Optional("password", default=""): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Required("verify_tls", default=values.get("verify_tls", True)): BooleanSelector(),
                    vol.Required("allow_http", default=values.get("allow_http", False)): BooleanSelector(),
                }
            ),
        )

    async def _validate(self, candidate: dict[str, Any]) -> tuple[str | None, tuple[AddressBookRef, ...]]:
        origin = _origin(candidate["url"])
        if not origin:
            return "cannot_connect", ()
        if origin.startswith("http://") and not candidate["allow_http"]:
            return "http_not_allowed", ()
        try:
            info = await build_adapter(self.hass, candidate).async_validate()
        except SourceError as err:
            return _ERRORS.get(err.kind, "cannot_connect"), ()
        except Exception as err:
            # The class name only: exception text can echo what the server sent.
            _LOGGER.debug("Address book validation failed: %s", type(err).__name__)
            return "cannot_connect", ()
        if not info.collections:
            return "cannot_connect", ()
        return None, tuple(info.collections)

    # -- step 2: which address books ----------------------------------------

    async def async_step_collections(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        known = {ref.url for ref in self._found}
        if user_input is not None:
            chosen = [url for url in user_input.get("collections", []) if url in known]
            if chosen:
                self._collections = chosen
                return await self.async_step_options()
            errors["base"] = "no_collection_selected"
        saved = [url for url in (self._current.data.get("collections", []) if self._current else []) if url in known]
        return self.async_show_form(
            step_id="collections",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("collections", default=saved or [self._found[0].url]): SelectSelector(
                        SelectSelectorConfig(
                            options=[SelectOptionDict(value=ref.url, label=ref.name or ref.url) for ref in self._found],
                            multiple=True,
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                }
            ),
        )

    # -- step 3: sync and sharing options -----------------------------------

    async def async_step_options(self, user_input: dict[str, Any] | None = None):
        previous = dict(self._current.data) if self._current is not None else {}
        if user_input is not None:
            data = {
                "provider": "carddav",
                **self._connection,
                "collections": list(self._collections),
                "interval_minutes": int(user_input.get("interval_minutes", DEFAULT_INTERVAL_MINUTES)),
                "enabled": bool(user_input.get("enabled", True)),
                "share_mode": user_input.get("share_mode", "caller_id_only"),
                "share_categories": [str(c).strip() for c in user_input.get("share_categories", []) if str(c).strip()],
                "precedence": precedence_of(previous) if self._current is not None else self._next_precedence(),
            }
            unique_id = f"address_book:{normalized_url(data['url'])}|{data['username']}"
            title = self._title(data)
            if self._current is not None:
                return self.async_update_and_abort(
                    self._get_entry(), self._current, unique_id=unique_id, title=title, data=data,
                    reason="reconfigure_successful",
                )
            return self.async_create_entry(title=title, data=data, unique_id=unique_id)
        return self.async_show_form(
            step_id="options",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        "interval_minutes", default=previous.get("interval_minutes", DEFAULT_INTERVAL_MINUTES)
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_INTERVAL_MINUTES,
                            max=MAX_INTERVAL_MINUTES,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="min",
                        )
                    ),
                    vol.Required("share_mode", default=previous.get("share_mode", "caller_id_only")): SelectSelector(
                        SelectSelectorConfig(
                            options=list(SHARE_MODES),
                            mode=SelectSelectorMode.DROPDOWN,
                            translation_key="address_book_share_mode",
                        )
                    ),
                    vol.Optional("share_categories", default=list(previous.get("share_categories", []))): SelectSelector(
                        SelectSelectorConfig(options=[], multiple=True, custom_value=True)
                    ),
                    vol.Required("enabled", default=previous.get("enabled", True)): BooleanSelector(),
                }
            ),
        )

    def _next_precedence(self) -> int:
        rows = [
            precedence_of(row.data)
            for row in self._get_entry().subentries.values()
            if row.subentry_type == ADDRESS_BOOK_SUBENTRY
        ]
        return max(rows) + 1 if rows else 0

    def _title(self, data: dict[str, Any]) -> str:
        """The address book's display name, else the server's host. Never credentials."""
        if len(data["collections"]) == 1:
            name = next((ref.name for ref in self._found if ref.url == data["collections"][0]), "")
            if name.strip():
                return name.strip()
        return urlsplit(data["url"]).hostname or "Address book"
