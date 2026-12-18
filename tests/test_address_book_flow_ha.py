"""The address_book subentry flow: connection, collections, options."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.config_entries import ConfigSubentry
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.contacts.source import (
    AddressBookRef,
    SourceError,
    SourceInfo,
)

from .support.ha_frontend import prepare_frontend_dependency

pytestmark = pytest.mark.ha

DOMAIN = "voip_stack"
SECRET = "hunter2-secret"
USER = "alice-login"
URL = "https://dav.example.org/"
HOME = AddressBookRef("https://dav.example.org/dav/home/", "Home")
WORK = AddressBookRef("https://dav.example.org/dav/work/", "Work")


@pytest.fixture(autouse=True)
def _enable_custom_integrations(enable_custom_integrations):
    import custom_components

    previous = custom_components.__path__
    custom_components.__path__ = [*previous, str(Path(__file__).parents[1] / "custom_components")]
    yield
    custom_components.__path__ = previous


class FakeAdapter:
    def __init__(self, info=None, error=None):
        self.info = info or SourceInfo((HOME,))
        self.error = error
        self.calls = 0

    async def async_validate(self):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.info


@pytest.fixture
def adapter(monkeypatch):
    """One fake adapter that every flow validation resolves to."""
    from custom_components.voip_stack.ha.contacts import address_book_flow

    holder = FakeAdapter()
    built = []

    def build(hass, data):
        built.append(dict(data))
        return holder

    monkeypatch.setattr(address_book_flow, "build_adapter", build)
    holder.built = built
    return holder


@pytest.fixture
def entry(hass):
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config

    hass.config.components.update({"assist_pipeline", "http", "lovelace", "network"})
    prepare_frontend_dependency(hass)
    hass.http = MagicMock()
    hass.http.async_register_static_paths = AsyncMock()
    config = MockConfigEntry(domain=DOMAIN, data=initialize_duration_config({}), version=7, minor_version=7)
    config.add_to_hass(hass)
    return config


UNIQUE = f"address_book:https://dav.example.org|{USER}"


def connection(**fields):
    return {"url": URL, "username": USER, "password": SECRET, "verify_tls": True, "allow_http": False, **fields}


async def start(hass, entry):
    return await hass.config_entries.subentries.async_init((entry.entry_id, "address_book"),
                                                           context={"source": "user"})


async def test_flow_creates_address_book_with_defaults(hass, entry, adapter):
    form = await start(hass, entry)
    assert form["type"] == "form" and form["step_id"] == "user"
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    # One collection: the collections step is skipped.
    assert form["type"] == "form" and form["step_id"] == "options"
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    assert result["type"] == "create_entry"
    (row,) = entry.subentries.values()
    assert row.subentry_type == "address_book"
    assert row.unique_id == UNIQUE
    # A single address book names the source; the title never carries credentials.
    assert row.title == "Home"
    assert SECRET not in row.title and USER not in row.title
    assert dict(row.data) == {
        "provider": "carddav", "url": URL, "username": USER, "password": SECRET,
        "collections": [HOME.url], "verify_tls": True, "allow_http": False,
        "interval_minutes": 60, "enabled": True, "share_mode": "caller_id_only",
        "share_categories": [], "precedence": 0,
    }


async def test_second_source_gets_the_next_precedence(hass, entry, adapter):
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="address_book", title="Other", unique_id="address_book:x|y",
        data={"precedence": 4, "share_mode": "all"}))
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    created = next(row for row in entry.subentries.values() if row.unique_id == UNIQUE)
    assert result["type"] == "create_entry" and created.data["precedence"] == 5


async def test_several_collections_ask_which_to_sync(hass, entry, adapter):
    adapter.info = SourceInfo((HOME, WORK))
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    assert form["step_id"] == "collections"
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], {"collections": [WORK.url]})
    assert form["step_id"] == "options"
    options = form["data_schema"]({"interval_minutes": 15, "share_mode": "categories",
                                   "share_categories": ["family"], "enabled": False})
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], options)
    assert result["type"] == "create_entry"
    (row,) = entry.subentries.values()
    assert row.data["collections"] == [WORK.url]
    assert (row.data["interval_minutes"], row.data["share_mode"], row.data["share_categories"],
            row.data["enabled"]) == (15, "categories", ["family"], False)
    assert row.title == "Work"


async def test_title_is_the_host_when_several_address_books_are_synced(hass, entry, adapter):
    adapter.info = SourceInfo((HOME, WORK))
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    form = await hass.config_entries.subentries.async_configure(
        form["flow_id"], {"collections": [HOME.url, WORK.url]})
    await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    (row,) = entry.subentries.values()
    assert row.data["collections"] == [HOME.url, WORK.url] and row.title == "dav.example.org"


async def test_collections_step_needs_a_selection(hass, entry, adapter):
    adapter.info = SourceInfo((HOME, WORK))
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    again = await hass.config_entries.subentries.async_configure(form["flow_id"], {"collections": []})
    assert again["type"] == "form" and again["step_id"] == "collections"
    assert again["errors"] == {"base": "no_collection_selected"}


@pytest.mark.parametrize("minutes", [4, 1441])
async def test_interval_is_bounded(hass, entry, adapter, minutes):
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    with pytest.raises(Exception):
        form["data_schema"]({"interval_minutes": minutes})


async def test_flow_rejects_http_without_opt_in(hass, entry, adapter):
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(
        form["flow_id"], connection(url="http://dav.example.org/"))
    assert form["type"] == "form" and form["step_id"] == "user"
    assert form["errors"] == {"base": "http_not_allowed"}
    assert adapter.calls == 0
    ok = await hass.config_entries.subentries.async_configure(
        form["flow_id"], connection(url="http://dav.example.org/", allow_http=True))
    assert ok["step_id"] == "options"


@pytest.mark.parametrize("error,key", [
    (SourceError("auth"), "invalid_auth"),
    (SourceError("tls"), "tls_error"),
    (SourceError("unreachable"), "cannot_connect"),
    (SourceError("protocol"), "cannot_connect"),
    (RuntimeError("boom"), "cannot_connect"),
])
async def test_flow_maps_validation_errors(hass, entry, adapter, error, key):
    adapter.error = error
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    assert form["type"] == "form" and form["step_id"] == "user"
    assert form["errors"] == {"base": key}


async def test_flow_invalid_auth(hass, entry, adapter):
    adapter.error = SourceError("auth")
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    assert form["errors"] == {"base": "invalid_auth"}


async def test_unexpected_error_is_logged_without_secrets(hass, entry, adapter, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    adapter.error = RuntimeError("boom")
    form = await start(hass, entry)
    await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    assert SECRET not in caplog.text


async def test_duplicate_source_is_refused(hass, entry, adapter):
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="address_book", title="dav.example.org", unique_id=UNIQUE,
        data={"precedence": 0}))
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection())
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    assert result["type"] == "abort" and result["reason"] == "already_configured"


def existing(hass, entry, **data):
    base = {"provider": "carddav", "url": URL, "username": USER, "password": SECRET,
            "collections": [HOME.url], "verify_tls": True, "allow_http": False, "interval_minutes": 30,
            "enabled": True, "share_mode": "all", "share_categories": ["x"], "precedence": 3}
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="address_book", title="dav.example.org", unique_id=UNIQUE,
        data={**base, **data}))
    return next(iter(entry.subentries.values()))


async def reconfigure(hass, entry, row):
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "address_book"), context={"source": "reconfigure", "subentry_id": row.subentry_id})


async def test_reconfigure_keeps_password_and_precedence(hass, entry, adapter):
    row = existing(hass, entry)
    form = await reconfigure(hass, entry, row)
    assert form["step_id"] == "user"
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection(password=""))
    assert form["step_id"] == "options"
    assert adapter.built[-1]["password"] == SECRET
    result = await hass.config_entries.subentries.async_configure(
        form["flow_id"], form["data_schema"]({"interval_minutes": 120}))
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    saved = entry.subentries[row.subentry_id]
    assert saved.data["password"] == SECRET
    assert saved.data["precedence"] == 3
    assert saved.data["interval_minutes"] == 120
    assert saved.data["share_mode"] == "all" and saved.data["share_categories"] == ["x"]


async def test_reconfigure_changes_the_unique_id_with_the_login(hass, entry, adapter):
    row = existing(hass, entry)
    form = await reconfigure(hass, entry, row)
    form = await hass.config_entries.subentries.async_configure(
        form["flow_id"], connection(username="bob", password="new-secret"))
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    assert result["type"] == "abort"
    saved = entry.subentries[row.subentry_id]
    assert saved.unique_id == "address_book:https://dav.example.org|bob"
    assert saved.data["password"] == "new-secret"


async def test_reconfigure_collections_follow_the_server_when_one_remains(hass, entry, adapter):
    adapter.info = SourceInfo((WORK,))
    row = existing(hass, entry)
    form = await reconfigure(hass, entry, row)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection(password=""))
    await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    assert entry.subentries[row.subentry_id].data["collections"] == [WORK.url]


def test_flow_is_registered_for_address_books():
    from custom_components.voip_stack.config_flow import VoipStackConfigFlow
    from custom_components.voip_stack.ha.contacts.address_book_flow import AddressBookSubentryFlowHandler

    types = VoipStackConfigFlow.async_get_supported_subentry_types(MagicMock(data={}, subentries={}))
    assert types["address_book"] is AddressBookSubentryFlowHandler


def test_every_translation_has_the_address_book_strings():
    import json

    root = Path(__file__).parents[1] / "custom_components" / "voip_stack"
    def shape(value):
        if isinstance(value, dict):
            return {key: shape(item) for key, item in value.items()}
        return None

    base = json.loads((root / "strings.json").read_text())["config_subentries"]["address_book"]
    for name in ("ar", "en", "cs", "de", "it", "pt-BR"):
        data = json.loads((root / "translations" / f"{name}.json").read_text())
        assert shape(data["config_subentries"]["address_book"]) == shape(base)
        assert "address_book_share_mode" in data["selector"]


# -- password and identity hardening -------------------------------------------


@pytest.mark.parametrize("fields", [
    {"url": "https://other.example.net/"},
    {"url": "https://dav.example.org:8443/"},
    {"url": "http://dav.example.org/", "allow_http": True},
    {"username": "bob"},
], ids=["host", "port", "scheme", "username"])
async def test_reconfigure_blank_password_is_refused_for_another_server_or_login(hass, entry, adapter, fields):
    row = existing(hass, entry)
    form = await reconfigure(hass, entry, row)
    result = await hass.config_entries.subentries.async_configure(
        form["flow_id"], connection(password="", **fields))
    assert result["type"] == "form" and result["step_id"] == "user"
    assert result["errors"] == {"base": "password_required"}
    # The saved password never reached an adapter, and nothing was validated.
    assert adapter.built == [] and adapter.calls == 0
    assert entry.subentries[row.subentry_id].data["password"] == SECRET


async def test_reconfigure_blank_password_is_kept_for_the_same_origin_and_login(hass, entry, adapter):
    row = existing(hass, entry)
    form = await reconfigure(hass, entry, row)
    form = await hass.config_entries.subentries.async_configure(
        form["flow_id"], connection(url="https://DAV.example.org:443/other/", password=""))
    assert form["step_id"] == "options"
    assert adapter.built[-1]["password"] == SECRET


async def test_reconfigure_with_a_new_server_accepts_a_typed_password(hass, entry, adapter):
    row = existing(hass, entry)
    form = await reconfigure(hass, entry, row)
    form = await hass.config_entries.subentries.async_configure(
        form["flow_id"], connection(url="https://other.example.net/", password="typed"))
    assert form["step_id"] == "options" and adapter.built[-1]["password"] == "typed"


@pytest.mark.parametrize("spelling", ["https://DAV.Example.org:443/dav/", "https://dav.example.org/dav"])
async def test_equivalent_urls_are_the_same_source(hass, entry, adapter, spelling):
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="address_book", title="x", unique_id=f"address_book:https://dav.example.org/dav|{USER}",
        data={"precedence": 0}))
    form = await start(hass, entry)
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], connection(url=spelling))
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
    assert result["type"] == "abort" and result["reason"] == "already_configured"


def test_url_normalization():
    from custom_components.voip_stack.ha.contacts.address_book_flow import normalized_url

    assert normalized_url("https://X.example.org/dav/") == normalized_url("https://x.example.org:443/dav")
    assert normalized_url("http://x.example.org:80/") == "http://x.example.org"
    assert normalized_url("https://x.example.org:8443/a/") == "https://x.example.org:8443/a"
    assert normalized_url("https://x.example.org/a") != normalized_url("https://x.example.org/b")


def test_origin_of_is_shared_by_the_driver_and_the_flow():
    from custom_components.voip_stack.drivers.contacts.carddav import CardDavAdapter
    from custom_components.voip_stack.ha.contacts import address_book_flow
    from custom_components.voip_stack.pbx.contacts.source import SourceError, origin_of

    assert origin_of("https://DAV.Example.org:443/a") == "https://dav.example.org"
    assert origin_of("http://[::1]:8080/") == "http://[::1]:8080"
    assert CardDavAdapter._origin_of("https://X.example.org:8443/") == origin_of("https://x.example.org:8443/")
    with pytest.raises(SourceError):
        origin_of("https://user:pw@dav.example.org/")
    assert address_book_flow.origin_of is origin_of


def test_contact_helpers_live_in_one_module():
    from custom_components.voip_stack.ha.contacts import address_book_flow, runtime, websocket

    assert address_book_flow.precedence_of is runtime.precedence_of is websocket.precedence_of
    assert address_book_flow.SHARE_MODES is runtime.SHARE_MODES
    assert runtime.precedence_of({"precedence": 4}) == 4
    assert runtime.precedence_of({"precedence": True}) == 0 and runtime.precedence_of({}) == 0


async def test_reconfigure_blank_password_is_refused_when_the_url_carries_a_login(hass, entry, adapter):
    row = existing(hass, entry)
    form = await reconfigure(hass, entry, row)
    result = await hass.config_entries.subentries.async_configure(
        form["flow_id"], connection(url="https://mallory@dav.example.org/", password=""))
    assert result["errors"] == {"base": "password_required"}
    assert adapter.built == []
