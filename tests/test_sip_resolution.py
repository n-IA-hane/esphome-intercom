"""RFC 3263 server discovery contracts."""

from __future__ import annotations

import random
import sys
from types import SimpleNamespace
import types

import pytest

from .voip_phase1_support import sip, sip_resolution

NaptrRecord = sip_resolution.NaptrRecord
SipServerResolver = sip_resolution.SipServerResolver
SrvRecord = sip_resolution.SrvRecord


@pytest.mark.asyncio
async def test_naptr_srv_priority_weight_and_dual_stack_are_one_route() -> None:
    queries: list[tuple[str, str]] = []

    async def dns_query(name: str, kind: str):
        queries.append((name, kind))
        records = {
            ("pbx.example", "NAPTR"): (
                NaptrRecord(10, 10, "SIP+D2T", "_sip._tcp.pbx.example."),
                NaptrRecord(20, 10, "SIP+D2U", "_sip._udp.pbx.example."),
            ),
            ("_sip._tcp.pbx.example", "SRV"): (
                SrvRecord(10, 0, 5070, "primary.example."),
                SrvRecord(20, 0, 5080, "backup.example."),
            ),
            ("_sip._udp.pbx.example", "SRV"): (),
        }.get((name.rstrip("."), kind), ())
        return records, 60

    async def addresses(host: str, _port: int, _transport: str):
        return {
            "primary.example": ("192.0.2.10", "2001:db8::10"),
            "backup.example": ("192.0.2.11",),
        }[host]

    resolver = SipServerResolver(
        dns_query=dns_query,
        address_query=addresses,
        random_source=random.Random(1),
    )
    targets = await resolver.resolve(sip.parse_sip_uri("sip:pbx.example"))

    assert [(item.host, item.port, item.transport) for item in targets] == [
        ("primary.example", 5070, "TCP"),
        ("backup.example", 5080, "TCP"),
    ]
    assert targets[0].addresses == ("192.0.2.10", "2001:db8::10")
    assert queries.count(("pbx.example", "NAPTR")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [("first",), ("second",), ("first", "second")])
async def test_published_server_without_an_address_leaves_the_others_usable(missing) -> None:
    async def dns_query(name: str, kind: str):
        found = (name, kind) == ("_sip._udp.pbx.example", "SRV")
        return ((SrvRecord(10, 0, 5070, "first.example."),
                 SrvRecord(20, 0, 5080, "second.example.")) if found else ()), 60

    async def addresses(host: str, _port: int, _transport: str):
        if host.split(".")[0] in missing or host == "pbx.example":
            raise OSError(f"{host} has no address")
        return ("192.0.2.10",)

    resolver = SipServerResolver(dns_query=dns_query, address_query=addresses)
    uri = sip.parse_sip_uri("sip:pbx.example")
    if len(missing) == 2:
        with pytest.raises(OSError, match="second.example has no address"):
            await resolver.resolve(uri, transport="UDP")
        return
    target, = await resolver.resolve(uri, transport="UDP")
    assert target.host == ("second.example" if missing == ("first",) else "first.example")


@pytest.mark.asyncio
async def test_explicit_port_bypasses_naptr_and_srv() -> None:
    async def unexpected_dns(_name: str, _kind: str):
        raise AssertionError("explicit port must bypass NAPTR and SRV")

    async def addresses(host: str, port: int, transport: str):
        assert (host, port, transport) == ("pbx.example", 5090, "TCP")
        return ("192.0.2.20",)

    target = (
        await SipServerResolver(
            dns_query=unexpected_dns,
            address_query=addresses,
        ).resolve(
            sip.parse_sip_uri("sip:pbx.example:5090;transport=tcp")
        )
    )[0]

    assert target.addresses == ("192.0.2.20",)


@pytest.mark.asyncio
async def test_sips_never_downgrades_transport() -> None:
    resolver = SipServerResolver(
        dns_query=lambda _name, _kind: _empty_dns(),
        address_query=lambda host, port, transport: _address(host, port, transport),
    )

    with pytest.raises(sip.SipError, match="cannot downgrade"):
        await resolver.resolve(
            sip.parse_sip_uri("sips:pbx.example;transport=udp")
        )
    target = (await resolver.resolve(sip.parse_sip_uri("sips:pbx.example")))[0]
    assert (target.port, target.transport) == (5061, "TLS")


@pytest.mark.asyncio
async def test_system_resolver_configuration_runs_off_event_loop_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed: list[object] = []
    queries: list[tuple[str, str, bool]] = []

    class Answer(list):
        rrset = SimpleNamespace(ttl=30)

    class Resolver:
        async def resolve(self, name: str, kind: str, *, search: bool):
            queries.append((name, kind, search))
            return Answer()

    offloaded: list[str] = []

    async def offload(factory, *args):
        offloaded.append(factory.__name__)
        if factory is sip_resolution.importlib.import_module:
            return sys.modules[args[0]]
        if factory is not Resolver:
            return None
        resolver = factory()
        constructed.append(resolver)
        return resolver

    dns = types.ModuleType("dns")
    asyncresolver = types.ModuleType("dns.asyncresolver")
    asyncresolver.Resolver = Resolver
    dns.asyncresolver = asyncresolver
    monkeypatch.setitem(sys.modules, "dns", dns)
    monkeypatch.setitem(sys.modules, "dns.asyncresolver", asyncresolver)
    monkeypatch.setattr(SipServerResolver, "_load_dns_record_types", staticmethod(lambda: None))
    monkeypatch.setattr(sip_resolution.asyncio, "to_thread", offload)
    resolver = SipServerResolver()

    first = await resolver._query_dns("pbx.example", "SRV")
    second = await resolver._query_dns("pbx.example", "SRV")

    assert first == second == ((), 30.0)
    assert len(constructed) == 1
    assert offloaded == ["import_module", "<lambda>", "Resolver"]
    assert queries == [
        ("pbx.example", "SRV", False),
        ("pbx.example", "SRV", False),
    ]


@pytest.mark.asyncio
async def test_explicit_dnspython_default_resolver_is_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queries: list[tuple[str, str, bool]] = []

    class Answer(list):
        rrset = SimpleNamespace(ttl=30)

    class Resolver:
        async def resolve(self, name: str, kind: str, *, search: bool):
            queries.append((name, kind, search))
            return Answer()

    dns = types.ModuleType("dns")
    asyncresolver = types.ModuleType("dns.asyncresolver")
    asyncresolver.default_resolver = Resolver()
    asyncresolver.Resolver = lambda: (_ for _ in ()).throw(
        AssertionError("configured resolver must not be replaced")
    )
    dns.asyncresolver = asyncresolver
    monkeypatch.setitem(sys.modules, "dns", dns)
    monkeypatch.setitem(sys.modules, "dns.asyncresolver", asyncresolver)
    monkeypatch.setattr(SipServerResolver, "_load_dns_record_types", staticmethod(lambda: None))

    assert await SipServerResolver()._query_dns("voip.test", "NAPTR") == ((), 30.0)
    assert queries == [("voip.test", "NAPTR", False)]


async def _empty_dns() -> tuple[tuple[object, ...], float]:
    return (), 30


def test_dns_record_preload_loads_all_lazy_parsers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded: list[bool] = []
    dns = types.ModuleType("dns")
    rdata = types.ModuleType("dns.rdata")
    rdata.load_all_types = lambda: loaded.append(True)  # type: ignore[attr-defined]
    dns.rdata = rdata  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dns", dns)
    monkeypatch.setitem(sys.modules, "dns.rdata", rdata)

    SipServerResolver._load_dns_record_types()

    assert loaded == [True]


async def _address(host: str, _port: int, _transport: str) -> tuple[str, ...]:
    return (host,)
