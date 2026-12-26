"""Remote registration policy with a real integration lifetime and isolated DNS."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.ha.configuration import config
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
from custom_components.voip_stack.ha.sip import remote_address
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


@pytest.fixture
def remote_config(monkeypatch):
    original = config.entry_transport_config
    monkeypatch.setattr(config, "entry_transport_config", lambda entry: {
        **original(entry), "sip_public_host": "1.1.1.1", "sip_remote_phones": True,
        "sip_local_networks": ["100.64.10.0/24"],
    })


async def test_real_endpoint_composes_one_policy_for_listener_and_dialer(remote_config, lab):
    services = lab.runtime.services
    policy = services.get("sip_remote_address")
    await policy._task
    assert sip_endpoint_manager(lab.hass).advertised_ip is policy
    assert services.get("endpoint_dialer").advertised_ip is policy
    for host in ("127.0.0.1", "100.64.10.7", "192.168.3.8", "172.20.1.15", "10.1.1.2"):
        assert policy("192.168.0.10", host) == "192.168.0.10"
    assert policy("192.168.0.10", "9.9.9.9") == "1.1.1.1"


async def test_split_dns_refresh_expiry_and_recovery(hass, monkeypatch):
    now = [1000]
    monkeypatch.setattr(remote_address, "monotonic", lambda: now[0])
    hass.config.external_url = "https://pbx.example.org:8123/ignored"
    policy = remote_address.RemoteAddress(hass, {"sip_public_dns": "10.0.0.53"})
    class Answer(list):
        chaining_result = SimpleNamespace(minimum_ttl=60)
    def answer(value):
        return Answer([SimpleNamespace(address=value)])
    resolver = SimpleNamespace(resolve=AsyncMock(side_effect=[
        answer("1.1.1.1"), OSError(), answer("192.168.1.1"), answer("8.8.8.8")]))
    def make_resolver(server):
        assert server == "10.0.0.53"
        return resolver
    monkeypatch.setattr(remote_address, "_resolver", make_resolver)
    try:
        for tick, expected in [(1000,"1.1.1.1"),(1051,"1.1.1.1"),(1066,""),(1081,"8.8.8.8")]:
            now[0] = tick
            if policy._cancel:
                policy._cancel()
            policy.start()
            await policy._task
            assert policy("10.0.0.1", "9.9.9.9") == expected
            assert policy("10.0.0.1", "10.0.0.2") == "10.0.0.1"
        resolver.resolve.assert_called_with("pbx.example.org.", "A", lifetime=4, search=False)
    finally:
        await policy.async_close()
    assert policy._cancel is None
    assert not policy.ready


async def test_public_dns_uses_its_own_resolver(hass):
    resolver = await hass.async_add_executor_job(remote_address._resolver, "10.0.0.53")
    assert resolver.nameservers == ["10.0.0.53"]


async def test_register_lease_follows_source_network_across_reregistration(remote_config, lab, monkeypatch):
    from .test_automation_originate_ha import register_shared_phone
    policy = lab.runtime.services.get("sip_remote_address")
    await policy._task
    assert policy.is_remote("198.51.100.27")
    assert not policy.is_remote("100.64.10.7")
    assert not policy.is_remote("192.168.10.2")
    registrar = lab.runtime.services.get("registrar")
    # Change only the test network classification. The real listener must use
    # the observed source, independently of the Contact.
    for networks, expected in ((policy.networks, 600), ((), 120), (policy.networks, 600)):
        monkeypatch.setattr(policy, "networks", networks)
        await register_shared_phone(lab, 0, network=True, expires=600)
        binding, = registrar.registered_contacts("bedroom0")
        assert binding.expires_at - binding.registered_at == expected
    monkeypatch.setattr(policy, "expires", 0.0)
    assert not policy.ready and policy.is_remote("198.51.100.27")


async def test_public_dns_expiry_does_not_block_authenticated_register(remote_config, lab, monkeypatch):
    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.core.sip_auth import build_digest_authorization
    from .test_automation_originate_ha import PHONE_PASSWORD

    policy = lab.runtime.services.get("sip_remote_address")
    await policy._task
    monkeypatch.setattr(policy, "expires", 0.0)
    manager = sip_endpoint_manager(lab.hass)
    uri = "sip:pbx.example.org"
    addr = ("198.51.100.27", 30001)
    assert policy("127.0.0.1", addr[0]) == ""

    async def exchange(seq, auth=""):
        headers = [("Via", f"SIP/2.0/TCP 10.1.1.3:5060;branch=z9hG4bK-remote-{seq}"),
                   ("From", "<sip:bedroom0@pbx.example.org>;tag=a"),
                   ("To", "<sip:bedroom0@pbx.example.org>"),
                   ("Call-ID", "remote-refresh"), ("CSeq", f"{seq} REGISTER"),
                   ("Contact", "<sip:bedroom0@10.1.1.3:5060;transport=tcp>"), ("Expires", "600")]
        if auth:
            headers.append(("Authorization", auth))
        msg = sip.parse_message(sip.build_request("REGISTER", uri, headers))
        return await manager.on_register(msg, addr, "TCP")

    challenge = await exchange(1)
    assert challenge.status == 401
    auth = build_digest_authorization(challenge_header=dict(challenge.headers)["WWW-Authenticate"],
        username="bedroom0", password=PHONE_PASSWORD, method="REGISTER", uri=uri)
    result = await exchange(2, auth)
    assert result.status == 200 and ";expires=120" in dict(result.headers)["Contact"]


async def test_public_dns_families_expire_independently(hass, monkeypatch):
    now = [1000]
    monkeypatch.setattr(remote_address, "monotonic", lambda: now[0])
    policy = remote_address.RemoteAddress(hass, {"sip_ipv6_address": "fd00::2",
        "sip_remote_phones": True, "sip_public_host": "pbx.example.org",
        "sip_local_networks": ["2001:db8:1::/64"]})
    policy._dns = object()

    async def lookup(host, family):
        assert host == "pbx.example.org"
        if family == "AAAA" and now[0] > 1000:
            raise OSError
        return ([remote_address.ip_address("2606:4700:4700::1111")], 30) if family == "AAAA" else (
            [remote_address.ip_address("1.1.1.1")], 300)
    monkeypatch.setattr(policy, "_lookup", lookup)
    try:
        for tick in (1000, 1010, 1031):
            now[0] = tick
            if policy._cancel:
                policy._cancel()
            await policy._refresh()
            assert policy("10.0.0.2", "8.8.8.8") == "1.1.1.1"
            assert policy("10.0.0.2", "fd00::1") == "fd00::2"
            assert policy("10.0.0.2", "2001:db8:1::8") == "fd00::2"
            assert policy("10.0.0.2", "2001:db8:2::8") == ("2606:4700:4700::1111" if tick < 1030 else "")
    finally:
        await policy.async_close()
