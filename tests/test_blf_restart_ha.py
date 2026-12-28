"""A powered SIP phone keeps its BLF dialogs while the HA entry restarts."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
from pathlib import Path
from xml.etree import ElementTree

from homeassistant.config_entries import ConfigSubentry
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.sip_auth import build_digest_authorization
from custom_components.voip_stack.ha.composition.endpoint_runtime import async_start_sip_endpoint
from custom_components.voip_stack.ha.composition.integration import _async_stop_runtime
from custom_components.voip_stack.ha.composition.queue.queue_manager import async_setup_queues
from custom_components.voip_stack.ha.configuration.config import entry_transport_config
from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory

from .test_mwi_unregister_ha import MwiPeer, TcpMwiPeer
from .test_physical_phone_sync_ha import (
    HOST, LINE, custom_integration_path as custom_integration_path, desk as desk,
    edit, fetch, hass_config_dir as hass_config_dir, hass_storage as hass_storage,
    phone_lab as phone_lab, register,
)
from .test_udp_outbound_flow_ha import PASSWORD, sip_listener_port

pytestmark = pytest.mark.ha
_USER = "418"
_EXTENSIONS = tuple(str(i) for i in range(400, 411))
_TARGETS = (*_EXTENSIONS, "queue-login+support")


@pytest.fixture
def pbx(hass, socket_enabled):
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({
        "initial_phone_created": True, "sip_registrar_enabled": True, "advertise_host": "127.0.0.1",
        "sip_port": sip_listener_port(), "registrar_min_expires": 1,
    }))
    entry.add_to_hass(hass)
    for user in (_USER, *_EXTENSIONS):
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="phone", title=user, unique_id="phone:" + user,
            data={"kind": "sip_account", "name": user, "username": user, "extension": user,
                  "password": PASSWORD, "username_source": "user"}))
    queue = normalize_group_data({"kind": "queue", "name": "Support", "members": [_USER]})
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title=queue["name"], unique_id="group:" + queue["group_id"], data=queue))
    return entry


@asynccontextmanager
async def _running(hass, entry):
    """Rebuild the owners on each boot. Only the HA entry and its Store survive."""
    endpoints = EndpointRegistry()
    runtime = entry.runtime_data = VoipStackRuntime(transport_config=entry_transport_config(entry),
        assist_config={}, trunk_config={}, endpoints=endpoints, phones=PhoneAdapterRegistry(hass, endpoints),
        directory=PhoneDirectory())
    sync_registry_from_entry(hass, entry)
    await async_setup_queues(hass, entry)
    try:
        assert await async_start_sip_endpoint(hass)
        yield runtime
    finally:
        await _async_stop_runtime(hass, runtime)
        assert runtime.sip is None


class _Desk:
    """Drive REGISTER and SUBSCRIBE from one independently owned SIP socket."""

    def __init__(self, peer, listener, transport):
        self.peer = peer
        self.listener = listener
        self.transport = transport
        self.received = []
        self.replies = asyncio.Queue()
        self.register_cseq = 0

    async def read(self):
        while True:
            msg, source = await self.peer.messages.get()
            if msg.method in {"OPTIONS", "NOTIFY"}:
                self.peer.acknowledge(msg, source)
                if msg.method == "NOTIFY":
                    self.received.append(msg)
            elif msg.is_response:
                self.replies.put_nowait(msg)

    async def request(self, method, uri, call_id, seq, *, target, tag="", extra=(), contact="", body=b""):
        host = f"127.0.0.1:{self.peer.port}"
        contact = contact or f"sip:{_USER}@{host};transport={self.transport.lower()}"
        headers = [("Via", f"SIP/2.0/{self.transport} {host};branch={sip.make_branch()};rport"),
            ("From", f"<sip:{_USER}@127.0.0.1>;tag=desk-{call_id}"),
            ("To", f"<sip:{target}@127.0.0.1>" + (f";tag={tag}" if tag else "")),
            ("Call-ID", call_id), ("CSeq", f"{seq} {method}"),
            ("Contact", f"<{contact}>"), *extra]
        self.peer.transport.sendto(sip.build_request(method, uri, headers, body), self.listener)
        msg = await asyncio.wait_for(self.replies.get(), 2)
        assert msg.header("CSeq") == f"{seq} {method}" and msg.header("Call-ID") == call_id
        return msg

    async def register(self, *, expires=300):
        uri = f"sip:127.0.0.1:{self.listener[1]}"
        call_id = "desk-" + self.transport.lower()
        seq = self.register_cseq + 1
        self.register_cseq = seq + 1
        extra = (("Expires", str(expires)),)
        challenge = await self.request("REGISTER", uri, call_id, seq, target=_USER, extra=extra)
        assert challenge.status_code == 401
        auth = build_digest_authorization(challenge_header=challenge.header("WWW-Authenticate"),
            username=_USER, password=PASSWORD, method="REGISTER", uri=uri)
        reply = await self.request("REGISTER", uri, call_id, seq + 1, target=_USER,
                                   extra=(*extra, ("Authorization", auth)))
        assert reply.status_code == 200

    async def subscribe(self, target, *, seq=1, tag="", expires=60, uri="", extra=(), contact=""):
        return await self.request("SUBSCRIBE", uri or f"sip:{target}@127.0.0.1", f"watch-{target}", seq,
            target=target, tag=tag, contact=contact, extra=(("Event", "dialog"), ("Accept", "application/dialog-info+xml"),
                                          ("Expires", str(expires)), *extra))

    async def notifications(self, count):
        try:
            async with asyncio.timeout(2):
                while len(self.received) < count:
                    await asyncio.sleep(.005)
        except TimeoutError:
            raise AssertionError(f"Expected {count} NOTIFY requests, received {len(self.received)}") from None
        observed, self.received = self.received, []
        assert len(observed) == count
        return {msg.header("Call-ID"): msg for msg in observed}


@asynccontextmanager
async def _phone(hass, entry, transport="UDP", *, port=0):
    target = ("127.0.0.1", entry.data["sip_port"])
    if transport == "TCP":
        peer = await TcpMwiPeer().connect(target)
    else:
        _, peer = await hass.loop.create_datagram_endpoint(MwiPeer, local_addr=("127.0.0.1", port))
    desk = _Desk(peer, target, transport)
    reading = asyncio.create_task(desk.read())
    try:
        yield desk
    finally:
        reading.cancel()
        await asyncio.gather(reading, return_exceptions=True)
        peer.transport.close()
        if transport == "TCP":
            await peer.wait_closed()


def _continued(before, after, *, entity=None):
    assert after.header("Event") == "dialog"
    assert after.header("Call-ID") == before.header("Call-ID")
    for side in ("From", "To"):
        tag = sip.extract_tag(before.header(side))
        assert tag and sip.extract_tag(after.header(side)) == tag
    assert sip.parse_cseq(after.header("CSeq")).number > sip.parse_cseq(before.header("CSeq")).number
    previous, current = (ElementTree.fromstring(msg.body) for msg in (before, after))
    assert current.attrib["entity"] == (entity or previous.attrib["entity"]) and current.attrib["state"] == "full"
    assert int(current.attrib["version"]) > int(previous.attrib["version"])
    state, params = sip._split_semicolon_params(after.header("Subscription-State"))
    assert state == "active"
    return int(dict(params)["expires"])


async def test_udp_phone_gets_current_blf_and_queue_before_its_first_refresh(hass, pbx):
    async with _phone(hass, pbx) as desk:
        async with _running(hass, pbx) as old:
            await desk.register()
            old.queues.set_agent_state("Support", _USER, "available")
            tags = {}
            for target in _TARGETS:
                response = await desk.subscribe(target)
                assert response.status_code == 200
                tags[target] = sip.extract_tag(response.header("To"))
            before = await desk.notifications(len(_TARGETS))
            assert set(before) == {"watch-" + target for target in _TARGETS}
            # One subscription has already advanced its CSeq and document version.
            target = _EXTENSIONS[0]
            contact = sip.contact_target_uri(before["watch-" + target])
            assert ";transport=udp" in contact and ";gr=" in contact
            assert (await desk.subscribe(target, seq=2, tag=tags[target], uri=contact)).status_code == 200
            previous = await desk.notifications(1)
            _continued(before["watch-" + target], previous["watch-" + target], entity=contact)
            before.update(previous)
            await hass.async_block_till_done()
            store = old.services.get("registrar_leases").store
            queue = "watch-queue-login+support"
            assert ElementTree.fromstring(before[queue].body).find(".//{*}state") is None

        assert await hass.async_add_executor_job(Path(store.path).is_file)
        assert not desk.received, "A continuing subscription must not receive a terminal NOTIFY"
        await asyncio.sleep(1.05)
        async with _running(hass, pbx) as new:
            assert new.services.get("sip_application") is not old.services.get("sip_application")
            assert new.services.get("registrar").registration_matches_source(_USER, "127.0.0.1", desk.peer.port, "UDP")
            after = await desk.notifications(len(_TARGETS))
            assert before.keys() == after.keys()
            for key, message in after.items():
                assert 0 < _continued(before[key], message) < 60
            # A restored subscription must still observe new agent activity.
            new.queues.set_agent_state("Support", _USER, "logged_out")
            changed = await desk.notifications(1)
            assert _continued(after[queue], changed[queue]) > 0
            assert ElementTree.fromstring(changed[queue].body).findtext(".//{*}state") == "confirmed"
            refreshed = await desk.subscribe(target, seq=3, tag=tags[target],
                                             uri=sip.contact_target_uri(after["watch-" + target]))
            assert refreshed.status_code == 200 and sip.extract_tag(refreshed.header("To")) == tags[target]
            renewed = await desk.notifications(1)
            assert _continued(after["watch-" + target], renewed["watch-" + target]) > 0


@pytest.mark.parametrize("reason", [
    "credentials", "expired", "registration-expired", "unregistered", "rebound", "listener-port", "other-target",
])
async def test_invalid_blf_lease_cannot_return_after_restart(hass, pbx, reason):
    target = _EXTENSIONS[0]
    async with _phone(hass, pbx) as desk:
        async with _running(hass, pbx):
            await desk.register(expires=1 if reason == "registration-expired" else 300)
            reply = await desk.subscribe(target, expires=1 if reason == "expired" else 60)
            assert reply.status_code == 200
            tag = sip.extract_tag(reply.header("To"))
            original = (await desk.notifications(1))["watch-" + target]
            if reason in {"unregistered", "rebound"}:
                await desk.register(expires=0)
                if reason == "rebound":
                    await desk.register()
        if reason in {"expired", "registration-expired"}:
            await asyncio.sleep(1.1)
        if reason == "credentials":
            account = next(row for row in pbx.subentries.values() if row.data.get("username") == _USER)
            hass.config_entries.async_update_subentry(pbx, account, data={**account.data, "password": "changed-fixture"})
        if reason == "listener-port":
            port = sip_listener_port()
            while port == desk.listener[1]:
                port = sip_listener_port()
            hass.config_entries.async_update_entry(pbx, data={**pbx.data, "sip_port": port})
            desk.listener = ("127.0.0.1", port)
        if reason == "other-target":
            # The same dialed extension has been reassigned to a different account.
            account = next(row for row in pbx.subentries.values() if row.data.get("username") == target)
            hass.config_entries.async_remove_subentry(pbx, account.subentry_id)
            hass.config_entries.async_add_subentry(pbx, ConfigSubentry(
                subentry_type="phone", title="Replacement", unique_id="phone:replacement",
                data={"kind": "sip_account", "name": "Replacement", "extension": target,
                      "username": "replacement", "password": PASSWORD, "username_source": "user"}))
        async with _running(hass, pbx) as new:
            if reason == "expired":
                # RFC 6665 section 4.2.1.4: a missed terminal NOTIFY lets a
                # desk renew a dead dialog instead of starting a fresh watch.
                ended = (await desk.notifications(1))["watch-" + target]
                assert ended.header("Subscription-State") == "terminated;reason=timeout"
                for side in ("From", "To"):
                    assert sip.extract_tag(ended.header(side)) == sip.extract_tag(original.header(side))
                assert sip.parse_cseq(ended.header("CSeq")).number > sip.parse_cseq(original.header("CSeq")).number
                assert not list(ElementTree.fromstring(ended.body))
            await hass.async_block_till_done()
            valid_contact = reason in {"expired", "rebound", "listener-port", "other-target"}
            assert bool(new.services.get("registrar").registered_contacts(_USER)) == valid_contact
            assert not new.services.get("sip_application").subscriptions and not desk.received
            response = await desk.subscribe(target, seq=2, tag=tag)
            assert response.status_code in {403, 481}
            if reason == "expired":
                fresh = await desk.subscribe(target, seq=3)
                assert fresh.status_code == 200 and sip.extract_tag(fresh.header("To")) != tag
                resumed = (await desk.notifications(1))["watch-" + target]
                assert resumed.header("Subscription-State").startswith("active;")


async def test_restart_consumes_only_direct_blf_state_and_never_stores_request_headers(hass, pbx):
    async with _phone(hass, pbx) as desk:
        async with _running(hass, pbx) as old:
            await desk.register()
            target = _EXTENSIONS[0]
            extra = (("Authorization", "Digest discard-auth"), ("X-Private", "discard-private"),
                     ("User-Agent", "discard-subscription-agent"))
            assert (await desk.subscribe(target, extra=extra)).status_code == 200
            route = ("Record-Route", f"<sip:127.0.0.1:{desk.peer.port};lr>")
            assert (await desk.subscribe(_EXTENSIONS[1], extra=(route,))).status_code == 200
            assert (await desk.request("SUBSCRIBE", "sip:400@127.0.0.1", "presence-only", 1,
                target=target, extra=(("Event", "presence"), ("Expires", "60")))).status_code == 200
            await desk.notifications(3)
            store = old.services.get("registrar_leases").store
            # A normal REGISTER renewal retains its authenticated flow generation.
            await desk.register()
        saved = json.dumps(await store.async_load())
        assert all(field not in saved for field in (
            PASSWORD, "Authorization", "discard-", "watch-401", "presence-only", "SUBSCRIBE sip:", "SIP/2.0/",
        ))
        assert "watch-400" in saved
        async with _running(hass, pbx) as current:
            observed = await desk.notifications(1)
            assert set(observed) == {"watch-400"}
            # A crash now must leave no checkpoint with the pre-restart counters.
            data = await current.services.get("registrar_leases").store.async_load()
            assert "watch-400" not in json.dumps(data) and "dialog_restart" not in data
            assert len(current.services.get("sip_application").subscriptions) == 1


@pytest.mark.parametrize("damage", ["schema", "sequence", "version", "foreign-contact", "corrupt-tag"])
async def test_unusable_dialog_checkpoint_keeps_the_registration_but_never_notifies(hass, pbx, damage):
    async with _phone(hass, pbx) as desk:
        async with _running(hass, pbx) as old:
            await desk.register()
            assert (await desk.subscribe(_EXTENSIONS[0])).status_code == 200
            await desk.notifications(1)
            store = old.services.get("registrar_leases").store
        data = await store.async_load()
        record, = data["bindings"][0]["dialogs"]
        if damage == "schema":
            data["dialog_restart"].pop("version")
        elif damage == "sequence":
            record.pop("next_cseq")
        elif damage == "version":
            record.pop("next_version")
        elif damage == "foreign-contact":
            record["contact"] = f"sip:{_USER}@127.0.0.2:{desk.peer.port}"
        else:
            record["local_tag"] = "tag\r\nX-Untrusted: value"
        await store.async_save(data)
        async with _running(hass, pbx) as new:
            await hass.async_block_till_done()
            assert new.services.get("registrar").registered_contacts(_USER)
            assert not new.services.get("sip_application").subscriptions and not desk.received


async def test_unconfirmed_checkpoint_removal_does_not_replay_notify_sequence(hass, pbx, monkeypatch):
    """HA Store can report a failed write only through its logger."""
    from homeassistant.helpers.storage import Store

    async with _phone(hass, pbx) as desk:
        async with _running(hass, pbx) as old:
            await desk.register()
            assert (await desk.subscribe(_EXTENSIONS[0])).status_code == 200
            await desk.notifications(1)
            path = old.services.get("registrar_leases").store.path
        save = Store.async_save

        async def lose_write(store, data):
            if store.path != path:
                await save(store, data)

        monkeypatch.setattr(Store, "async_save", lose_write)
        async with _running(hass, pbx) as new:
            await hass.async_block_till_done()
            assert new.services.get("registrar").registered_contacts(_USER)
            assert not new.services.get("sip_application").subscriptions and not desk.received


async def test_recovered_blf_uses_the_verified_desk_profile_as_soon_as_it_loads(desk):
    """The physical phone catalog loads after the registrar and its BLF owner."""
    from custom_components.voip_stack.ha.composition.sip_events import compose_sip_application
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint

    lab = desk
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="target", username="target",
        extension="418", name="Target", kind=EndpointKind.SIP_ACCOUNT))
    await edit(lab, lines=LINE)
    await register(lab, await fetch(lab))
    binding, = lab.registrar.registered_contacts("first")
    documents = asyncio.Queue()

    async def send(_request, _address, result):
        documents.put_nowait(ElementTree.fromstring(result.follow_up.body))
        return sip.SipMessage(status_code=200, reason="OK")

    request = sip.parse_message(sip.build_request("SUBSCRIBE", "sip:418@192.168.10.1", [
        ("Via", f"SIP/2.0/UDP {HOST}:5062;branch=z9hG4bK-early;rport"),
        ("From", "<sip:first@192.168.10.1>;tag=desk"), ("To", "<sip:418@192.168.10.1>"),
        ("Contact", f"<sip:first@{HOST}:5062>"), ("Call-ID", "watch-418"), ("CSeq", "1 SUBSCRIBE"),
        ("Event", "dialog"), ("Expires", "60"),
    ]))
    previous = compose_sip_application(lab.hass, lab.registrar)
    try:
        result = await previous.handle(request, (HOST, 5062), "UDP", send)
        assert result.status == 200
        result.follow_up_scheduler()
        assert (await asyncio.wait_for(documents.get(), 1)).findtext(".//{*}state") == "terminated"
        lease, = previous.suspend_dialogs()[binding.capability_generation]
    finally:
        await previous.stop()
    await lab.manager.async_close()
    lab.runtime.physical_phones = None
    methods = compose_sip_application(lab.hass, lab.registrar)
    lab.runtime.services.attach("sip_application", methods, closer=methods.stop)
    manager = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    try:
        await methods.restore_dialogs([(binding, lease)], send)
        assert (await asyncio.wait_for(documents.get(), 1)).find(".//{*}state") is None
        lab.runtime.physical_phones = manager
        await manager.async_start()
        await lab.hass.async_block_till_done()
        idle = await asyncio.wait_for(documents.get(), 1)
        assert idle.findtext(".//{*}state") == "terminated" and idle.attrib["version"] == "2"
        assert documents.empty() and not lab.notify
    finally:
        await manager.async_close()
        lab.runtime.services.release("sip_application", methods)
        await methods.stop()


async def test_tcp_subscription_cannot_be_restored_to_the_same_address_on_udp(hass, pbx):
    async with AsyncExitStack() as phones:
        async with _running(hass, pbx):
            desk = await phones.enter_async_context(_phone(hass, pbx, "TCP"))
            # A matching UDP lease on the same host and port must not give
            # another transport authority over a TCP phone's subscription.
            udp = await phones.enter_async_context(_phone(hass, pbx, port=desk.peer.port))
            await udp.register()
            await desk.register()
            response = await desk.subscribe(_EXTENSIONS[0])
            assert response.status_code == 200
            await desk.notifications(1)
            tag = sip.extract_tag(response.header("To"))
        async with _running(hass, pbx) as new:
            await hass.async_block_till_done()
            registrar = new.services.get("registrar")
            assert registrar.registration_matches_source(_USER, "127.0.0.1", udp.peer.port, "UDP")
            assert not registrar.registration_matches_source(_USER, "127.0.0.1", udp.peer.port, "TCP")
            assert not new.services.get("sip_application").subscriptions
            assert not udp.received
            assert (await udp.subscribe(_EXTENSIONS[0], seq=2, tag=tag)).status_code == 481
