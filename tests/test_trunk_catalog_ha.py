"""Named trunk persistence, source classification and independent lifecycle."""

from dataclasses import replace
import asyncio
import hashlib
import re
from pathlib import Path
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.configuration.config import normalized_trunk_config, trunk_config
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.drivers.sip.sip_ingress import classify_trunk_invite
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime, sip_trunk, sip_trunks
from custom_components.voip_stack.ha.configuration.trunk_config import entry_trunk_configs, entry_default_trunk
from custom_components.voip_stack.ha.presentation.trunk_events import add_trunk_names, trunk_display_name
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.presentation.browser_phone_runtime import _set_sip_bridge_call_state
from custom_components.voip_stack.ha.sip.trunk_runtime import async_start_sip_trunk, async_stop_sip_trunk

from .test_invite_router_behavior import _invite

from .support.ha_frontend import prepare_frontend_dependency


pytestmark = pytest.mark.ha


@pytest.fixture(autouse=True)
def custom_integrations(enable_custom_integrations):
    import custom_components

    previous = custom_components.__path__
    custom_components.__path__ = [*previous, str(Path(__file__).parents[1] / "custom_components")]
    yield
    custom_components.__path__ = previous


@pytest.fixture
def catalog(hass):
    records = [ConfigSubentry(subentry_type="trunk", title=name, unique_id=f"trunk:{name}", data={
        "trunk_options_interval": 0, "trunk_id": name, "trunk_enabled": True, "trunk_register": False,
        "trunk_server": "192.0.2.1", "trunk_transport": "udp",
        "trunk_allowed_ips": [source], "trunk_inbound_default_target": target,
    }) for name, source, target in (("home", "192.0.2.1", "Kitchen"), ("work", "192.0.2.2", "Office"))]
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({"default_trunk_id": "home"}))
    entry.add_to_hass(hass)
    for record in records:
        hass.config_entries.async_add_subentry(entry, record)
    endpoints = EndpointRegistry()
    sip = CallRegistry(allow_dark_sessions=True)
    sip.activate()
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks
    entry.runtime_data = VoipStackRuntime(
        reconcile_trunks=lambda: async_reconcile_trunks(hass, entry),
        transport_config={**entry_transport_config(entry), "sip_port": 5060}, assist_config={}, trunk_config=normalized_trunk_config({"trunk_options_interval": 30, }),
        endpoints=endpoints, phones=PhoneAdapterRegistry(hass, endpoints), sip=sip,
        trunk_configs=entry_trunk_configs(entry), default_trunk_id=entry_default_trunk(entry, entry_trunk_configs(entry)),
    )
    return entry


async def test_each_trunk_keeps_config_and_client_when_another_stops(hass, catalog):
    assert trunk_config(hass)["trunk_inbound_default_target"] == "Kitchen"
    assert trunk_config(hass, "work")["trunk_inbound_default_target"] == "Office"
    assert await async_start_sip_trunk(hass, local_ip="127.0.0.1")
    try:
        clients = sip_trunks(hass)
        assert set(clients) == {"home", "work"}
        assert clients["home"] is sip_trunk(hass)
        assert clients["work"] is sip_trunk(hass, "work")
        await clients["home"].stop()
        assert not clients["home"].ready
        assert clients["work"].ready
        assert sip_trunk(hass) is clients["home"]
        assert sip_trunk(hass, "missing") is None
    finally:
        await async_stop_sip_trunk(hass)
    assert not sip_trunks(hass)


async def test_inbound_static_trunk_carries_its_own_identity(hass, catalog):
    await async_start_sip_trunk(hass, local_ip="127.0.0.1")
    try:
        invite = replace(_invite(), source_host="192.0.2.2", signaling_transport="UDP")
        selected = classify_trunk_invite(invite, enabled=True, trunk=None, trunks=sip_trunks(hass))
        assert selected.received_via_trunk and selected.trunk_id == "work"
        assert trunk_config(hass, selected.trunk_id)["trunk_inbound_default_target"] == "Office"
        stranger = classify_trunk_invite(replace(invite, source_host="198.51.100.7"),
                                        enabled=True, trunk=None, trunks=sip_trunks(hass))
        assert not stranger.received_via_trunk and not stranger.trunk_id
    finally:
        await async_stop_sip_trunk(hass)


def test_trunk_rename_does_not_change_identity_or_selection(hass, catalog):
    work = next(item for item in catalog.subentries.values() if item.data["trunk_id"] == "work")
    hass.config_entries.async_update_subentry(catalog, work, title="Office provider")
    assert set(entry_trunk_configs(catalog)) == {"home", "work"}
    assert entry_default_trunk(catalog, entry_trunk_configs(catalog)) == "home"
    assert trunk_display_name(hass, "work") == "Office provider"


def test_trunk_names_are_resolved_for_event_payloads(hass, catalog):
    assert trunk_display_name(hass, "home") == "home"
    assert trunk_display_name(hass, "") == ""
    assert trunk_display_name(hass, "missing") == ""

    payload = {"inbound_trunk_id": "home", "outbound_trunk_id": "work"}
    add_trunk_names(hass, payload)

    assert payload["inbound_trunk_name"] == "home"
    assert payload["outbound_trunk_name"] == "work"


def test_trunk_names_need_no_lookup_without_trunk_identities():
    payload = {"call_id": "call-1"}

    # A local call carries no trunk identity, so the config entry is never read.
    add_trunk_names(object(), payload)

    assert payload == {"call_id": "call-1"}


def test_trunk_names_resolve_when_both_directions_use_one_line(hass, catalog):
    payload = {"inbound_trunk_id": "home", "outbound_trunk_id": "home"}

    add_trunk_names(hass, payload)

    assert payload["inbound_trunk_name"] == "home"
    assert payload["outbound_trunk_name"] == "home"


def test_call_event_exposes_current_trunk_names(hass, catalog):
    sip = catalog.runtime_data.sip
    sip.upsert(
        "call-1",
        state="ringing",
        ingress="trunk",
        origin="trunk",
        inbound_trunk_id="home",
        route_kind="trunk", outbound_trunk_id="work",
    )
    events = []
    @callback
    def record_event(event):
        events.append(dict(event.data))

    remove = hass.bus.async_listen(CALL_EVENT, record_event)
    try:
        _set_sip_bridge_call_state(
            hass, "ringing", call_id="call-1", caller="Alice", callee="Casa"
        )

        assert events[-1]["inbound_trunk_name"] == "home"
        assert events[-1]["outbound_trunk_name"] == "work"

        work = next(item for item in catalog.subentries.values() if item.data["trunk_id"] == "work")
        hass.config_entries.async_update_subentry(catalog, work, title="Office provider")
        _set_sip_bridge_call_state(
            hass, "ringing", call_id="call-1", caller="Alice", callee="Casa"
        )
    finally:
        remove()

    assert events[-1]["outbound_trunk_id"] == "work"
    assert events[-1]["outbound_trunk_name"] == "Office provider"


@pytest.mark.parametrize("publisher", ["phone_state", "dtmf"])
async def test_other_call_publishers_expose_names_without_changing_trunk_ids(hass, catalog, publisher):
    from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT
    from custom_components.voip_stack.ha.presentation.dtmf_events import publish_dtmf_event
    from custom_components.voip_stack.ha.presentation.phone_state import PhoneStateObserver

    registry = catalog.runtime_data.sip
    session = registry.upsert("named-call", state="in_call", ingress="trunk", origin="trunk",
                              inbound_trunk_id="home", route_kind="trunk", outbound_trunk_id="work")
    if publisher == "phone_state":
        fields = PhoneStateObserver(hass)._call_fields(registry, session.committed_state)
    else:
        events = []

        @callback
        def observed(event):
            events.append(dict(event.data))

        remove = hass.bus.async_listen(SIP_DTMF_EVENT, observed)
        try:
            publish_dtmf_event(hass, registry, session, call_id=session.call_id,
                               dest_call_id="destination", caller="Alice", callee="Bob",
                               side="left", digit="1", transport="rfc4733")
            await hass.async_block_till_done()
            fields = events[-1]
        finally:
            remove()
    assert fields["inbound_trunk_id"] == "home"
    assert fields["outbound_trunk_id"] == "work"
    assert fields["inbound_trunk_name"] == "home"
    assert fields["outbound_trunk_name"] == "work"


async def test_public_named_trunk_destination_resolves_for_an_account(hass, catalog):
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import ha_router_decision
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteReason

    await async_start_sip_trunk(hass, local_ip="127.0.0.1")
    try:
        decision = ha_router_decision(hass, "trunk.work.202", [], source_endpoint_id="caller")
        assert decision.action is RouteAction.TRUNK and decision.trunk_id == "work"
        assert decision.target == "202" and decision.reason is RouteReason.EXPLICIT_ROUTE
    finally:
        await async_stop_sip_trunk(hass)


class Registrar(asyncio.DatagramProtocol):
    """Independent digest oracle with a real UDP REGISTER exchange."""
    def __init__(self):
        self.transport = None
        self.contacts = set()
        self.requests = []

    def connection_made(self, transport):
        self.transport = transport

    def binding_key(self, contact):
        return contact

    def datagram_received(self, raw, address):
        from custom_components.voip_stack.core import sip

        request = sip.parse_message(raw)
        self.requests.append(request)
        assert request.method == "REGISTER"
        headers = [(name, request.header(name)) for name in ("Via", "From", "To", "Call-ID", "CSeq")]
        auth = request.header("Authorization")
        if not auth:
            status, reason = 401, "Unauthorized"
            headers.append(("WWW-Authenticate", 'Digest realm="lab", nonce="fixed-nonce", algorithm=MD5, qop="auth"'))
        else:
            fields = {key: value.strip('"') for key, value in re.findall(r'(\w+)=("[^"]*"|[^, ]+)', auth)}
            def md5(value):
                return hashlib.md5(value.encode()).hexdigest()
            expected = md5(f'{md5("ha:lab:test-only")}:{fields["nonce"]}:{fields["nc"]}:{fields["cnonce"]}:auth:{md5("REGISTER:" + fields["uri"])}')
            status, reason = (200, "OK") if fields["response"] == expected else (403, "Forbidden")
            if status == 200:
                contact = request.header("Contact")
                binding = self.binding_key(contact)
                if request.header("Expires") == "0":
                    self.contacts.discard(binding)
                else:
                    self.contacts.add(binding)
                headers.extend([("Contact", contact), ("Expires", request.header("Expires"))])
                if "reg-id=" in contact:
                    headers.append(("Require", "outbound"))
        self.transport.sendto(sip.build_response(status, reason, headers), address)


@pytest.fixture
async def registrar(hass, socket_enabled):
    transport, peer = await hass.loop.create_datagram_endpoint(Registrar, local_addr=("127.0.0.1", 0))
    yield peer, transport.get_extra_info("sockname")[1]
    transport.close()


@pytest.fixture
async def tcp_registrar(hass, socket_enabled):
    class OutboundRegistrar(Registrar):
        def binding_key(self, contact):
            # RFC 5626 compares instance/reg-id, not the changing Contact URI.
            return (re.search(r'\+sip.instance="([^"]+)"', contact)[1],
                    int(re.search(r'reg-id=(\d+)', contact)[1]))

    peer = OutboundRegistrar()
    tasks, writers = set(), set()

    async def handle(reader, writer):
        task = asyncio.current_task()
        tasks.add(task)
        writers.add(writer)
        try:
            while True:
                raw = await reader.readuntil(b"\r\n\r\n")
                length = re.search(rb"(?im)^Content-Length:\s*(\d+)", raw)
                raw += await reader.readexactly(int(length[1]) if length else 0)
                peer.transport = SimpleNamespace(sendto=lambda data, _address: writer.write(data))
                peer.datagram_received(raw, writer.get_extra_info("peername"))
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()
            writers.discard(writer)
            tasks.discard(task)

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    yield peer, server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    for writer in tuple(writers):
        writer.close()
    await asyncio.gather(*tuple(tasks), return_exceptions=True)


async def test_native_flow_adopts_validated_registration_without_second_register(hass, catalog, registrar, monkeypatch):
    from custom_components.voip_stack.ha.configuration import trunk_flow
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks

    peer, port = registrar
    monkeypatch.setattr(trunk_flow, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    form = await hass.config_entries.subentries.async_init((catalog.entry_id, "trunk"), context={"source": "user"})
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "name": "Carrier", "trunk_enabled": True, "trunk_register": True, "make_default": False,
    })
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "trunk_server": "127.0.0.1", "trunk_port": port, "trunk_username": "ha", "trunk_password": "test-only", "trunk_inbound_default_target": "Kitchen",
    })
    assert result["type"] == "create_entry", result
    identity = result["data"]["trunk_id"]
    candidate = catalog.runtime_data.services.get(f"pending_trunk:{identity}")
    assert candidate is not None and candidate.ready
    assert len(peer.contacts) == 1
    count = len(peer.requests)
    try:
        await async_reconcile_trunks(hass, catalog)
        assert sip_trunk(hass, identity) is candidate
        assert len(peer.requests) == count
        assert ";line=" in candidate.contact_uri
        assert catalog.runtime_data.default_trunk_id == "home"
    finally:
        await async_stop_sip_trunk(hass)
    assert not peer.contacts


async def test_failed_reconfiguration_preserves_live_registration_and_saved_credentials(hass, catalog, registrar, monkeypatch):
    from custom_components.voip_stack.ha.configuration import trunk_flow
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks

    peer, port = registrar
    monkeypatch.setattr(trunk_flow, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    form = await hass.config_entries.subentries.async_init((catalog.entry_id, "trunk"), context={"source": "user"})
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "name": "Carrier", "trunk_enabled": True, "trunk_register": True, "make_default": False,
    })
    created = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "trunk_server": "127.0.0.1", "trunk_port": port, "trunk_username": "ha", "trunk_password": "test-only", "trunk_inbound_default_target": "Kitchen",
    })
    assert created["type"] == "create_entry"
    identity = created["data"]["trunk_id"]
    await async_reconcile_trunks(hass, catalog)
    original = sip_trunk(hass, identity)
    contacts = set(peer.contacts)
    record = next(item for item in catalog.subentries.values() if item.data["trunk_id"] == identity)
    try:
        form = await hass.config_entries.subentries.async_init((catalog.entry_id, "trunk"),
            context={"source": "reconfigure", "subentry_id": record.subentry_id})
        form = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
        values = form["data_schema"]({})
        values["trunk_password"] = "wrong-test-value"
        result = await hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert result["type"] == "form"
        assert result["errors"] == {"base": "trunk_registration_failed"}
        assert original.ready and sip_trunk(hass, identity) is original
        assert peer.contacts == contacts
        assert catalog.subentries[record.subentry_id].data["trunk_password"] == "test-only"
        hass.config_entries.subentries.async_abort(form["flow_id"])
    finally:
        await async_stop_sip_trunk(hass)
    assert not peer.contacts


async def test_tcp_reconfiguration_unregisters_only_the_old_outbound_flow(hass, catalog, tcp_registrar, monkeypatch):
    from custom_components.voip_stack.ha.configuration import trunk_flow
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks

    peer, port = tcp_registrar
    monkeypatch.setattr(trunk_flow, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    form = await hass.config_entries.subentries.async_init((catalog.entry_id, "trunk"), context={"source": "user"})
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "name": "TCP carrier", "trunk_enabled": True, "trunk_register": True, "make_default": False,
    })
    created = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "trunk_server": "127.0.0.1", "trunk_port": port, "trunk_transport": "tcp",
        "trunk_username": "ha", "trunk_password": "test-only", "trunk_inbound_default_target": "Kitchen",
    })
    assert created["type"] == "create_entry", created
    identity = created["data"]["trunk_id"]
    await async_reconcile_trunks(hass, catalog)
    original = sip_trunk(hass, identity)
    record = next(item for item in catalog.subentries.values() if item.data["trunk_id"] == identity)
    retained = {"legacy_trunk_id": "original-line", "vendor_settings": {"future": [1, 2]}}
    hass.config_entries.async_update_subentry(catalog, record, data={**record.data, **retained})
    try:
        form = await hass.config_entries.subentries.async_init((catalog.entry_id, "trunk"),
            context={"source": "reconfigure", "subentry_id": record.subentry_id})
        form = await hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({}))
        values = form["data_schema"]({})
        values["trunk_register_expires"] = 600
        result = await hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert result["type"] == "abort", result
        assert len(peer.contacts) == 2
        await async_reconcile_trunks(hass, catalog)
        replacement = sip_trunk(hass, identity)
        assert replacement is not original and replacement.ready and not original.ready
        assert replacement._instance_id == original._instance_id
        assert replacement.config.registration_id != original.config.registration_id
        assert peer.contacts == {(f"<{replacement._instance_id}>", replacement.config.registration_id)}
        assert catalog.subentries[record.subentry_id].data["trunk_registration_id"] == replacement.config.registration_id
        assert all(catalog.subentries[record.subentry_id].data[key] == value for key, value in retained.items())
    finally:
        await async_stop_sip_trunk(hass)
    assert not peer.contacts


async def test_failed_multi_trunk_update_keeps_every_previous_client(hass, catalog, monkeypatch):
    from custom_components.voip_stack.ha.sip import trunk_runtime

    await async_start_sip_trunk(hass, local_ip="127.0.0.1")
    previous = sip_trunks(hass)
    for record in tuple(catalog.subentries.values()):
        hass.config_entries.async_update_subentry(catalog, record, data={**record.data, "trunk_port": 5090})
    created = []
    factory = trunk_runtime.create_trunk_client

    def fail_second(hass, cfg, *, local_ip, trunk_id=""):
        if trunk_id == "work":
            raise OSError("synthetic trunk construction failure")
        client = factory(hass, cfg, local_ip=local_ip, trunk_id=trunk_id)
        created.append(client)
        return client

    monkeypatch.setattr(trunk_runtime, "create_trunk_client", fail_second)
    try:
        with pytest.raises(OSError, match="synthetic"):
            await trunk_runtime.async_reconcile_trunks(hass, catalog)
        assert sip_trunks(hass) == previous
        assert all(client.ready for client in previous.values())
        assert created and all(not client.ready for client in created)
    finally:
        await async_stop_sip_trunk(hass)


def test_legacy_trunk_migrates_once_without_losing_phone_settings(hass):
    from custom_components.voip_stack.ha.configuration.trunk_config import migrate_legacy_trunk

    entry = MockConfigEntry(domain="voip_stack", data={
        "trunk_enabled": True, "trunk_server": "provider.example", "trunk_username": "ha",
        "trunk_password": " test-only ", "esphome_phone_policies": {"esp": {"outbound_trunk_id": ""}},
        "external_call_blocked_endpoints": ["kitchen"],
    })
    entry.add_to_hass(hass)
    migrate_legacy_trunk(hass, entry)
    identity = entry.data["default_trunk_id"]
    assert entry_trunk_configs(entry)[identity]["trunk_password"] == " test-only "
    assert "trunk_password" not in entry.data
    assert entry.data["external_call_blocked_endpoints"] == ["kitchen"]
    assert "esp" in entry.data["esphome_phone_policies"]
    migrate_legacy_trunk(hass, entry)
    assert len(entry.subentries) == 1
    assert entry.data["default_trunk_id"] == identity


async def test_global_reconfiguration_preserves_named_trunks_and_phone_policies(hass, catalog):
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    hass.config_entries.async_update_entry(catalog, data={**catalog.data,
        "esphome_phone_policies": {"esp": {"outbound_trunk_id": "work"}},
    })
    original = dict(catalog.subentries)
    form = await hass.config_entries.flow.async_init("voip_stack",
        context={"source": "reconfigure", "entry_id": catalog.entry_id})
    form = await hass.config_entries.flow.async_configure(form["flow_id"], {"next_step_id": "user"})
    values = form["data_schema"]({})
    assert "trunk_enabled" not in values
    result = await hass.config_entries.flow.async_configure(form["flow_id"], values)
    assert result["type"] == "abort", result
    assert catalog.data["default_trunk_id"] == "home"
    assert catalog.data["esphome_phone_policies"]["esp"]["outbound_trunk_id"] == "work"
    assert dict(catalog.subentries) == original


async def test_native_trunk_readiness_updates_from_lifecycle_events_without_polling(hass, catalog):
    from custom_components.voip_stack.binary_sensor import async_setup_entry

    await async_start_sip_trunk(hass, local_ip="127.0.0.1")
    added = []
    await async_setup_entry(hass, catalog,
                            lambda entities, **_kwargs: added.extend(entities))
    sensors = {entity.identity: entity for entity in added}
    assert set(sensors) == {"home", "work"}
    assert all(entity.is_on and not entity.should_poll for entity in sensors.values())
    try:
        await sip_trunk(hass, "work").stop()
        await hass.async_block_till_done()
        assert sensors["home"].is_on
        assert not sensors["work"].is_on
        assert sensors["work"].extra_state_attributes["registration_enabled"] is False
    finally:
        await async_stop_sip_trunk(hass)


@pytest.mark.parametrize('with_listener', [True, False])
@pytest.mark.parametrize('make_default', [True, False])
async def test_native_flow_live_listener_adopts_new_trunk_and_creates_sensor(hass, catalog, registrar, monkeypatch, with_listener, make_default):
    from custom_components.voip_stack.ha.configuration import trunk_flow

    from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated
    from custom_components.voip_stack.binary_sensor import async_setup_entry
    from custom_components.voip_stack.ha.composition import mailbox as mailbox_observers
    monkeypatch.setattr(mailbox_observers, 'async_refresh_mailbox_state', AsyncMock())
    unsubscribe = catalog.add_update_listener(async_config_entry_updated) if with_listener else lambda: None
    added = []
    await async_setup_entry(hass, catalog, lambda entities, **kwargs: added.extend(entities))
    peer, port = registrar
    monkeypatch.setattr(trunk_flow, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    form = await hass.config_entries.subentries.async_init((catalog.entry_id, "trunk"), context={"source": "user"})
    form = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "name": "Carrier", "trunk_enabled": True, "trunk_register": True, "make_default": make_default,
    })
    result = await hass.config_entries.subentries.async_configure(form["flow_id"], {
        "trunk_server": "127.0.0.1", "trunk_port": port, "trunk_username": "ha", "trunk_password": "test-only", "trunk_inbound_default_target": "Kitchen",
    })
    assert result["type"] == "create_entry", result
    identity = result["data"]["trunk_id"]
    await hass.async_block_till_done()
    candidate = sip_trunk(hass, identity)
    assert candidate is not None and candidate.ready
    assert len(peer.contacts) == 1
    count = len(peer.requests)
    try:
        assert identity in {entity.identity for entity in added}
        assert sip_trunk(hass, identity) is candidate
        assert len(peer.requests) == count
        assert ";line=" in candidate.contact_uri
        assert catalog.runtime_data.default_trunk_id == (identity if make_default else "home")
    finally:
        unsubscribe()
        await async_stop_sip_trunk(hass)
    assert not peer.contacts


async def test_retired_global_codec_fields_do_not_replace_trunk_clients(hass, catalog):
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks

    assert await async_start_sip_trunk(hass, local_ip="127.0.0.1")
    previous = sip_trunks(hass)
    try:
        hass.config_entries.async_update_entry(catalog, data={**catalog.data,
            "audio_codecs": [{"codec": "PCMU", "enabled": True}, {"codec": "PCMA", "enabled": False}],
            "video_codecs": []})
        await async_reconcile_trunks(hass, catalog)
        current = sip_trunks(hass)
        assert current.keys() == previous.keys()
        assert all(current[key] is previous[key] and current[key].ready for key in current)
        assert all("trunk_audio_codecs" not in item.data for item in catalog.subentries.values())
    finally:
        await async_stop_sip_trunk(hass)


async def test_sensor_exists_while_saved_trunk_waits_for_runtime_adoption(hass, catalog):
    from custom_components.voip_stack.binary_sensor import async_setup_entry
    from homeassistant.helpers.dispatcher import async_dispatcher_send
    from custom_components.voip_stack.ha.configuration.trunk_config import TRUNK_UPDATE_SIGNAL
    record = ConfigSubentry(subentry_type='trunk',title='Pending carrier',unique_id='trunk:pending',
        data={'trunk_id':'pending','trunk_enabled':True,'trunk_register':True,'trunk_server':'example.invalid','trunk_transport':'udp'})
    hass.config_entries.async_add_subentry(catalog,record)
    added=[]
    await async_setup_entry(hass,catalog,lambda entities,**kwargs:added.extend(entities))
    sensor=next(entity for entity in added if entity.identity=='pending')
    assert sensor.available is False
    assert sensor.is_on is False
    catalog.runtime_data.trunk_configs=entry_trunk_configs(catalog)
    async_dispatcher_send(hass,TRUNK_UPDATE_SIGNAL,'pending')
    await hass.async_block_till_done()
    assert sensor.available is True
    assert sensor.is_on is False
    assert len([entity for entity in added if entity.identity=='pending'])==1


@pytest.mark.parametrize('remaining', [0, 1, 2])
async def test_removing_default_clears_saved_and_runtime_selection_without_failover(hass,catalog,monkeypatch,remaining):
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host",AsyncMock(return_value='127.0.0.1'))
    records=list(catalog.subentries.values())
    if remaining==0:
        hass.config_entries.async_remove_subentry(catalog,records[1].subentry_id)
    if remaining==2:
        hass.config_entries.async_add_subentry(catalog,ConfigSubentry(subentry_type='trunk',title='Other',
            unique_id='trunk:other',data={'trunk_id':'other','trunk_enabled':False}))
    hass.config_entries.async_remove_subentry(catalog,records[0].subentry_id)
    try:
        await async_reconcile_trunks(hass,catalog)
        assert catalog.data['default_trunk_id']==''
        assert catalog.runtime_data.default_trunk_id==''
        assert entry_default_trunk(catalog,entry_trunk_configs(catalog))==''
        assert not trunk_config(hass)['trunk_enabled']
    finally:
        await async_stop_sip_trunk(hass)


async def test_native_subentry_delete_notifies_runtime_and_repairs_selection(hass,catalog,monkeypatch):
    from custom_components.voip_stack.ha.composition.config_entry_runtime import async_config_entry_updated
    from custom_components.voip_stack.ha.composition import mailbox as mailbox_observers
    from homeassistant.helpers import issue_registry as ir
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host",AsyncMock(return_value='127.0.0.1'))
    monkeypatch.setattr(mailbox_observers,'async_refresh_mailbox_state',AsyncMock())
    unsubscribe=catalog.add_update_listener(async_config_entry_updated)
    record=next(s for s in catalog.subentries.values() if s.data['trunk_id']=='home')
    try:
        hass.config_entries.async_remove_subentry(catalog,record.subentry_id)
        await hass.async_block_till_done()
        assert catalog.data['default_trunk_id']==''
        assert catalog.runtime_data.default_trunk_id==''
        assert ir.async_get(hass).async_get_issue('voip_stack','default_trunk_missing') is not None
        hass.config_entries.async_update_entry(catalog,data={**catalog.data,'default_trunk_id':'work'})
        await hass.async_block_till_done()
        assert catalog.runtime_data.default_trunk_id=='work'
        assert ir.async_get(hass).async_get_issue('voip_stack','default_trunk_missing') is None
    finally:
        unsubscribe()
        await async_stop_sip_trunk(hass)


async def test_startup_heals_saved_deleted_default_without_selecting_survivor(hass,catalog):
    record=next(s for s in catalog.subentries.values() if s.data['trunk_id']=='home')
    hass.config_entries.async_remove_subentry(catalog,record.subentry_id)
    catalog.runtime_data.trunk_configs=entry_trunk_configs(catalog)
    try:
        await async_start_sip_trunk(hass,local_ip='127.0.0.1')
        assert catalog.data['default_trunk_id']==''
        assert catalog.runtime_data.default_trunk_id==''
        assert sip_trunk(hass) is None
        assert sip_trunk(hass,'work').ready
    finally:
        await async_stop_sip_trunk(hass)


@pytest.mark.parametrize("stored_empty_default", [False, True])
@pytest.mark.parametrize("make_default", [False, True])
async def test_native_first_trunk_offers_default_choice_and_persists_it(
    hass, catalog, registrar, monkeypatch, stored_empty_default, make_default,
):
    from custom_components.voip_stack.ha.configuration import trunk_flow
    from homeassistant.helpers import issue_registry as ir

    peer,port=registrar
    for record in tuple(catalog.subentries.values()):
        hass.config_entries.async_remove_subentry(catalog,record.subentry_id)
    hass.config_entries.async_update_entry(
        catalog, data={'default_trunk_id': ''} if stored_empty_default else {},
    )
    catalog.runtime_data.trunk_configs={}
    catalog.runtime_data.default_trunk_id=''
    monkeypatch.setattr(trunk_flow,'async_advertise_host',AsyncMock(return_value='127.0.0.1'))
    hass.config.components.update({'assist_pipeline','ffmpeg','http','lovelace','media_source','network'})
    prepare_frontend_dependency(hass)
    first=await hass.config_entries.subentries.async_init((catalog.entry_id,'trunk'),context={'source':'user'})
    assert 'make_default' in first['data_schema'].schema
    assert first['data_schema']({'name': 'First'})['make_default'] is True
    first=await hass.config_entries.subentries.async_configure(first['flow_id'],{
        'name':'First','trunk_enabled':True,'trunk_register':True,'make_default':make_default})
    result=await hass.config_entries.subentries.async_configure(first['flow_id'],{
        'trunk_server':'127.0.0.1','trunk_port':port,'trunk_username':'ha','trunk_inbound_default_target':'Kitchen','trunk_password':'test-only'})
    identity=result['data']['trunk_id']
    try:
        await hass.async_block_till_done()
        selected = identity if make_default else ''
        assert catalog.data['default_trunk_id']==selected
        assert catalog.runtime_data.default_trunk_id==selected
        assert entry_default_trunk(catalog, entry_trunk_configs(catalog)) == selected
        issue = ir.async_get(hass).async_get_issue('voip_stack', 'default_trunk_missing')
        assert (issue is None) is make_default
        assert sip_trunk(hass,identity).ready
        record=next(s for s in catalog.subentries.values() if s.data['trunk_id']==identity)
        edit=await hass.config_entries.subentries.async_init((catalog.entry_id,'trunk'),
            context={'source':'reconfigure','subentry_id':record.subentry_id})
        assert 'make_default' in edit['data_schema'].schema
        assert edit['data_schema']({'name': 'First'})['make_default'] is make_default
        hass.config_entries.subentries.async_abort(edit['flow_id'])
        second=await hass.config_entries.subentries.async_init((catalog.entry_id,'trunk'),context={'source':'user'})
        assert 'make_default' in second['data_schema'].schema
        assert second['data_schema']({'name':'Second'})['make_default'] is False
        hass.config_entries.subentries.async_abort(second['flow_id'])
        assert catalog.data['default_trunk_id']==selected
    finally:
        await async_stop_sip_trunk(hass)


@pytest.mark.parametrize("edited,sole", [("home", True), ("home", False), ("work", False)])
async def test_native_trunk_uncheck_clears_only_its_own_default(hass, catalog, monkeypatch, edited, sole):
    from custom_components.voip_stack.ha.configuration import trunk_flow

    if sole:
        work = next(item for item in catalog.subentries.values() if item.data['trunk_id'] == 'work')
        hass.config_entries.async_remove_subentry(catalog, work.subentry_id)
        catalog.runtime_data.trunk_configs = entry_trunk_configs(catalog)
    monkeypatch.setattr(trunk_flow, 'async_advertise_host', AsyncMock(return_value='127.0.0.1'))
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value='127.0.0.1'))
    hass.config.components.update({'assist_pipeline','ffmpeg','http','lovelace','media_source','network'})
    prepare_frontend_dependency(hass)
    await async_start_sip_trunk(hass, local_ip='127.0.0.1')
    record = next(item for item in catalog.subentries.values() if item.data['trunk_id'] == edited)
    try:
        form = await hass.config_entries.subentries.async_init(
            (catalog.entry_id, 'trunk'),
            context={'source': 'reconfigure', 'subentry_id': record.subentry_id},
        )
        assert 'make_default' in form['data_schema'].schema
        assert form['data_schema']({'name': edited})['make_default'] is (edited == 'home')
        form = await hass.config_entries.subentries.async_configure(form['flow_id'], {
            'name': record.title, 'trunk_enabled': True, 'trunk_register': False, 'make_default': False,
        })
        result = await hass.config_entries.subentries.async_configure(form['flow_id'], {
            key: record.data[key] for key in (
                'trunk_server', 'trunk_allowed_ips', 'trunk_inbound_default_target',
            )
        })
        assert result['type'] == 'abort' and result['reason'] == 'reconfigure_successful', result
        await hass.async_block_till_done()
        expected = '' if edited == 'home' else 'home'
        assert catalog.data['default_trunk_id'] == expected
        assert catalog.runtime_data.default_trunk_id == expected
        assert entry_default_trunk(catalog, entry_trunk_configs(catalog)) == expected
        assert sip_trunk(hass, edited).ready
        assert catalog.subentries[record.subentry_id].data['trunk_id'] == edited
    finally:
        await async_stop_sip_trunk(hass)


async def test_trunk_flow_persists_codec_choices_and_preserves_them_when_disabled(hass,catalog,registrar,monkeypatch):
    from custom_components.voip_stack.ha.configuration import trunk_flow
    peer,port=registrar
    monkeypatch.setattr(trunk_flow,'async_advertise_host',AsyncMock(return_value='127.0.0.1'))
    hass.config.components.update({'assist_pipeline','ffmpeg','http','lovelace','media_source','network'})
    prepare_frontend_dependency(hass)
    form=await hass.config_entries.subentries.async_init((catalog.entry_id,'trunk'),context={'source':'user'})
    form=await hass.config_entries.subentries.async_configure(form['flow_id'],{
        'name':'Limited codecs','trunk_enabled':True,'trunk_register':True,'make_default':False})
    media = next(value for key, value in form['data_schema'].schema.items() if key.schema == 'media')
    assert media.options['collapsed'] is True
    assert {'trunk_audio_codecs', 'trunk_video_codecs'} <= {key.schema for key in media.schema.schema}
    result=await hass.config_entries.subentries.async_configure(form['flow_id'],{
        'trunk_server':'127.0.0.1','trunk_port':port,'trunk_username':'ha','trunk_inbound_default_target':'Kitchen','trunk_password':'test-only',
        'trunk_audio_codecs':['PCMU'],'trunk_video_codecs':[],
        'trunk_outbound_media_address':'198.51.100.22'})
    assert result['type']=='create_entry'
    identity=result['data']['trunk_id']
    try:
        assert result['data']['trunk_audio_codecs']==['PCMU']
        assert result['data']['trunk_video_codecs']==[]
        await hass.async_block_till_done()
        assert sip_trunk(hass,identity).config.audio_codecs==('PCMU',)
        assert sip_trunk(hass,identity).config.video_codecs==()
        assert sip_trunk(hass,identity).config.outbound_media_address=='198.51.100.22'
        record=next(s for s in catalog.subentries.values() if s.data['trunk_id']==identity)
        form=await hass.config_entries.subentries.async_init((catalog.entry_id,'trunk'),context={'source':'reconfigure','subentry_id':record.subentry_id})
        result=await hass.config_entries.subentries.async_configure(form['flow_id'],{
            'name':'Limited codecs','trunk_enabled':False,'trunk_register':True,'make_default':False})
        assert result['type']=='abort'
        await hass.async_block_till_done()
        assert catalog.subentries[record.subentry_id].data['trunk_audio_codecs']==['PCMU']
        assert catalog.subentries[record.subentry_id].data['trunk_video_codecs']==[]
        assert catalog.subentries[record.subentry_id].data['trunk_outbound_media_address']=='198.51.100.22'
    finally:
        await async_stop_sip_trunk(hass)


def test_trunk_destination_picker_uses_real_phone_names(hass, catalog, monkeypatch):
    from custom_components.voip_stack.ha.configuration.trunk_form import _trunk_target_choices
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    monkeypatch.setattr(hass.config, 'location_name', 'Casa')
    runtime = catalog.runtime_data
    runtime.endpoints.register(PhoneEndpoint(endpoint_id='browser:initial', name='Casa', kind='browser', device_id='home-device'))
    runtime.endpoints.register(PhoneEndpoint(endpoint_id='browser:test', name='Test', kind='browser', device_id='test-device'))
    runtime.preferred_phone_device_id = 'home-device'
    choices, selected = _trunk_target_choices(hass, catalog, {'trunk_inbound_default_target': 'HA'})
    assert choices == ['Casa', 'Test']
    assert selected == 'Casa'
    assert _trunk_target_choices(hass, catalog, {'trunk_inbound_default_target': 'Test'})[1] == 'Test'
    assert _trunk_target_choices(hass, catalog, {'trunk_inbound_default_target': 'custom-route'})[1] == 'custom-route'
    runtime.endpoints.update('browser:initial', name='Renamed home')
    assert _trunk_target_choices(hass, catalog, {})[1] == 'Renamed home'
    runtime.preferred_phone_device_id = ''
    assert _trunk_target_choices(hass, catalog, {})[1] == ''


async def test_home_assistant_stop_unregisters_owned_trunk_binding(hass, catalog, registrar, caplog):
    import logging
    caplog.set_level(logging.INFO)
    row = next(item for item in catalog.subentries.values() if item.data["trunk_id"] == "home")
    hass.config_entries.async_update_subentry(catalog, row, title="Office provider")
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP
    from custom_components.voip_stack.ha.composition.integration import _register_runtime_shutdown
    peer, port = registrar
    runtime = catalog.runtime_data
    runtime.trunk_configs = {'home': normalized_trunk_config({"trunk_options_interval": 30,
        'trunk_enabled': True, 'trunk_register': True,
        'trunk_server': '127.0.0.1', 'trunk_port': port,
        'trunk_username': 'ha', 'trunk_password': 'test-only',
    })}
    assert await async_start_sip_trunk(hass, local_ip='127.0.0.1')
    client = sip_trunk(hass, 'home')
    try:
        assert await client.wait_for_registration(timeout=2)
        assert len(peer.contacts) == 1
        assert 'PBX Trunk registered: "Office provider"' in caplog.messages
        _register_runtime_shutdown(hass, catalog)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert not peer.contacts
        assert peer.requests[-1].header('Expires') == '0'
        assert not client.registered
        assert client.transport is None
        assert client._receive_task is None
        count = len(peer.requests)
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
        assert len(peer.requests) == count
    finally:
        await client.stop()


@pytest.mark.parametrize("address", ["0.0.0.0", "127.0.0.1", "224.0.0.1", "::1", "https://example.org", "192.0.2.1\r\na=sendrecv"])
async def test_trunk_rejects_invalid_outbound_media_address(hass, catalog, address):
    hass.config.components.update({'assist_pipeline', 'ffmpeg', 'http', 'lovelace', 'media_source', 'network'})
    prepare_frontend_dependency(hass)
    form = await hass.config_entries.subentries.async_init((catalog.entry_id, 'trunk'), context={'source': 'user'})
    form = await hass.config_entries.subentries.async_configure(form['flow_id'], {
        'name': 'Media address validation', 'trunk_enabled': True, 'trunk_register': True, 'make_default': False,
    })
    try:
        result = await hass.config_entries.subentries.async_configure(form['flow_id'], {
            'trunk_server': '127.0.0.1', 'trunk_username': 'ha', 'trunk_password': 'test-only',
            'trunk_inbound_default_target': 'Kitchen', 'trunk_outbound_media_address': address,
        })
        assert result['type'] == 'form'
        assert result['errors']['trunk_outbound_media_address'] == 'trunk_media_address_invalid'
    finally:
        hass.config_entries.subentries.async_abort(form['flow_id'])


@pytest.mark.parametrize("register", [False, True])
@pytest.mark.parametrize("make_default", [False, True])
async def test_native_first_trunk_keeps_client_ready_with_eager_entry_listener(
    hass, catalog, registrar, monkeypatch, register, make_default,
):
    from custom_components.voip_stack.ha.configuration import trunk_flow
    from custom_components.voip_stack.ha.sip.trunk_runtime import async_reconcile_trunks

    monkeypatch.setattr(trunk_flow, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    for subentry_id in tuple(catalog.subentries):
        hass.config_entries.async_remove_subentry(catalog, subentry_id)
    hass.config_entries.async_update_entry(catalog, data={})
    catalog.runtime_data.trunk_configs = {}
    catalog.runtime_data.default_trunk_id = ""
    unsubscribe = catalog.add_update_listener(async_reconcile_trunks)
    try:
        form = await hass.config_entries.subentries.async_init(
            (catalog.entry_id, "trunk"), context={"source": "user"})
        form = await hass.config_entries.subentries.async_configure(form["flow_id"], {
            "name": "First live trunk", "trunk_enabled": True, "trunk_register": register,
            "make_default": make_default,
        })
        result = await hass.config_entries.subentries.async_configure(form["flow_id"], {
            "trunk_server": "127.0.0.1",
            **({"trunk_username": "ha", "trunk_password": "test-only", "trunk_port": registrar[1]}
               if register else {"trunk_allowed_ips": ["127.0.0.1"]}),
            "trunk_inbound_default_target": "Kitchen",
            "advanced": {"trunk_options_interval": 30 if register else 0},
        })
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()
        identity = result["data"]["trunk_id"]
        client = sip_trunk(hass, identity)
        assert client is not None and client.ready
        assert catalog.runtime_data.services.get(f"pending_trunk:{identity}") is None
        assert catalog.data["default_trunk_id"] == (identity if make_default else "")
        assert catalog.runtime_data.default_trunk_id == (identity if make_default else "")
    finally:
        unsubscribe()
        await async_stop_sip_trunk(hass)


@pytest.mark.parametrize("route", ["direct", "automation", "parking", "queue", "group"])
async def test_line_preference_does_not_trigger_internal_calls(hass, catalog, route):
    from homeassistant.helpers.trigger import TriggerConfig
    from custom_components.voip_stack import trigger
    from custom_components.voip_stack.ha.presentation.call_occurrence import event_fields
    from custom_components.voip_stack.pbx.call.causes import TerminalReason

    registry = catalog.runtime_data.sip
    runs, events = [], []

    def run(variables, *_args):
        runs.append(variables["call"])
        done = hass.loop.create_future()
        done.set_result(None)
        return done

    @callback
    def capture(event):
        events.append(dict(event.data))

    remove = hass.bus.async_listen(CALL_EVENT, capture)
    subject = trigger.VoipCallTrigger(hass, TriggerConfig("voip_stack.call_connected",
        options={"outbound_trunk_id": "work"}))
    detach = await subject.async_attach_runner(run)
    try:
        for kind in (route, "trunk"):
            call_id = f"line-{kind}"
            session = registry.upsert(call_id, state="ringing", caller="Alice", callee="Bob",
                                      route_kind=kind, outbound_trunk_id="work")
            _set_sip_bridge_call_state(hass, "in_call", call_id=call_id, caller="Alice", callee="Bob")
            await hass.async_block_till_done()
            assert session.policy.outbound_trunk_id == "work"
            public = events[-1]
            await registry.terminate_call_wait(call_id, reason=TerminalReason.LOCAL_HANGUP)
            end = event_fields(registry, call_id, "ended")
            if kind == "trunk":
                assert public["outbound_trunk_id"] == end["outbound_trunk_id"] == "work"
                assert public["outbound_trunk_name"] == "work"
            else:
                assert "outbound_trunk_id" not in public and "outbound_trunk_name" not in public
                assert "outbound_trunk_id" not in end
        assert [event["call_id"] for event in runs] == ["line-trunk"]
    finally:
        detach()
        remove()


def test_route_window_filters_select_only_an_external_destination():
    from custom_components.voip_stack.ha.automation.automation_routing import (
        RouteRequest, matches_call, route_window_snapshot,
    )
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision

    request = RouteRequest("call", "Caller", "701", outbound_trunk_id="work")
    for action in (RouteAction.DIRECT, RouteAction.PARKING, RouteAction.AUTOMATION):
        decision = RouteDecision(action, target="701", trunk_id="work")
        fields = route_window_snapshot(request, decision)
        assert not matches_call(fields, {"outbound_trunk_id": "work"})
    selected = RouteDecision(RouteAction.TRUNK, target="external", trunk_id="home")
    fields = route_window_snapshot(request, selected)
    assert matches_call(fields, {"outbound_trunk_id": "home"})
    assert not matches_call(fields, {"outbound_trunk_id": "work"})


def test_incoming_line_is_not_an_outgoing_line_until_a_callee_uses_one(catalog):
    from custom_components.voip_stack.ha.presentation.call_occurrence import identity_fields
    from custom_components.voip_stack.pbx.call.phases import LegKind

    registry = catalog.runtime_data.sip
    session = registry.upsert("incoming", state="ringing", route_kind="direct",
        ingress="trunk", inbound_trunk_id="home", outbound_trunk_id="work")
    assert registry.observe_leg(session.call_id, "origin", role="trunk", kind=LegKind.TRUNK)
    session.legs["origin"].trunk_id = "home"
    fields = identity_fields(session)
    assert fields["inbound_trunk_id"] == "home"
    assert "outbound_trunk_id" not in fields
    assert registry.observe_leg(session.call_id, "forward", role="callee", kind=LegKind.TRUNK)
    session.legs["forward"].trunk_id = "home"
    assert identity_fields(session)["outbound_trunk_id"] == "home"
    assert session.policy.outbound_trunk_id == "work"
