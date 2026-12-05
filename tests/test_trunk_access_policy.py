"""Behavioral policy tests independent of Home Assistant and live SIP sockets."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest


from custom_components.voip_stack.drivers.sip import trunk_identity
from custom_components.voip_stack.ha.sip import trunk_access
from custom_components.voip_stack.pbx.plan import trunk_policy as policy
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry


def _runtime(sessions, config=None):
    """Use the real unstarted owner for exact session and protocol leg lookups."""
    calls = CallRegistry(allow_dark_sessions=True)
    for call_id, metadata in sessions.items():
        calls.upsert(call_id, state="in_call", owner="bridge", **metadata)
    return SimpleNamespace(transport_config=config or {}, sip=calls)


def _session(**facts):
    return _runtime({"subject": facts}).sip.get_session("subject")


def test_no_restrictions_preserves_default_access():
    session = _session(source_endpoint_id="restricted")
    assert policy.external_call_denied({}, "restricted", session=session) == ""
    assert policy.external_call_denied({policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: []}, "restricted") == ""


@pytest.mark.parametrize(("requested", "inherited", "phone", "expected"), [
    ("work", "parent", "desk", "work"),
    ("", "parent", "desk", ""),
    (None, "parent", "desk", "parent"),
    (None, "", "desk", "desk"),
    (None, "", "", "home"),
])
def test_trunk_selection_preserves_the_first_explicit_identity(requested, inherited, phone, expected):
    assert policy.outbound_trunk_identity(
        requested=requested, inherited=inherited, phone_preference=phone, default="home"
    ) == expected


def test_static_trunk_source_overlap_requires_same_transport():
    first = {"trunk_enabled": True, "trunk_register": False, "trunk_transport": "udp",
             "trunk_allowed_ips": ["192.0.2.0/24", "2001:db8::/64"]}
    second = {**first, "trunk_allowed_ips": ["192.0.2.10"]}
    with pytest.raises(ValueError, match="non-overlapping"):
        trunk_identity.validate_static_trunk_sources({"one": first, "two": second})
    trunk_identity.validate_static_trunk_sources({"one": first, "two": {**second, "trunk_transport": "tcp"}})
    trunk_identity.validate_static_trunk_sources({"one": first, "two": {**second, "trunk_enabled": False}})
    with pytest.raises(ValueError, match="non-overlapping"):
        trunk_identity.validate_static_trunk_sources({"one": first, "two": {**second, "trunk_allowed_ips": ["2001:db8::1"]}})


def test_inbound_trunk_identity_uses_owned_flow_or_unique_trusted_source():
    clients = {identity: SimpleNamespace(ready=True, accepts_inbound_source=lambda *_args: True)
               for identity in ("home", "work")}
    with pytest.raises(ValueError, match="multiple trunks"):
        trunk_identity.identify_inbound_trunk(clients, "192.0.2.10", 5060, "UDP")
    assert trunk_identity.identify_inbound_trunk(clients, "192.0.2.10", 5060, "UDP", flow_trunk_id="work") == "work"
    clients["work"].ready = False
    assert trunk_identity.identify_inbound_trunk(clients, "192.0.2.10", 5060, "UDP", flow_trunk_id="work") == ""
    assert trunk_identity.identify_inbound_trunk(clients, "192.0.2.10", 5060, "UDP") == "home"


@pytest.mark.parametrize("key", ["source_endpoint_id", "dest_endpoint_id", "endpoint_id"])
def test_authoritative_endpoint_identity_preserves_restriction(key):
    config = {policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["stable-phone"]}
    session = _session(**{key: "stable-phone", "caller": "New display name"})
    assert policy.external_call_denied(config, "allowed-phone", session=session) == "stable-phone"


@pytest.mark.parametrize("key", ["caller", "callee", "name", "extension", "username", "sip_from"])
def test_display_text_and_sip_headers_are_not_endpoint_permissions(key):
    config = {policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["stable-phone"]}
    session = _session(**{key: "stable-phone", "source_endpoint_id": "allowed"})
    assert policy.external_call_denied(config, session=session) == ""


def test_explicit_actor_and_parent_call_restrictions_are_both_checked():
    sessions = {
        "child": {"source_endpoint_id": "group-phone", "source_call_id": "parent"},
        "parent": {"source_endpoint_id": "original-phone"},
    }
    runtime = _runtime(sessions,
        {policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["original-phone", "acting-phone"]},
    )
    with patch.object(runtime.sip, "get_session", wraps=runtime.sip.get_session) as lookup:
        assert trunk_access.call_external_call_denied(runtime, "child", "acting-phone") == "acting-phone"
        lookup.assert_not_called()
        assert trunk_access.call_external_call_denied(runtime, "child", "allowed-phone") == "original-phone"
    assert [call.args[0] for call in lookup.call_args_list] == ["child", "parent"]


def test_parent_cycles_terminate_and_restrictions_are_read_on_every_attempt():
    sessions = {
        "a": {"source_call_id": "b"},
        "b": {"source_call_id": "a", "dest_endpoint_id": "phone"},
    }
    runtime = _runtime(sessions)
    assert trunk_access.call_external_call_denied(runtime, "a") == ""
    runtime.transport_config[policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS] = ["phone"]
    assert trunk_access.call_external_call_denied(runtime, "a") == "phone"
    runtime.transport_config[policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS] = []
    assert trunk_access.call_external_call_denied(runtime, "a") == ""


def test_long_forwarding_chain_preserves_original_phone_restriction():
    sessions = {
        str(index): {"source_call_id": str(index + 1)}
        for index in range(12)
    }
    sessions["12"] = {"source_endpoint_id": "original-phone"}
    runtime = _runtime(sessions, {policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["original-phone"]})
    assert trunk_access.call_external_call_denied(runtime, "0") == "original-phone"


def test_forwarded_call_retains_registration_only_origin_without_other_blocked_endpoints():
    sessions = {"inner": {"source_call_id": "original"},
                "original": {"registration_only_caller": "legacy"}}
    runtime = _runtime(sessions)
    assert trunk_access.call_external_call_denied(runtime, "inner") == "legacy"
    assert trunk_access.call_external_call_denied(runtime, "original") == "legacy"
    assert trunk_access.call_external_call_denied(runtime, "unrelated") == ""


@pytest.mark.parametrize("uri,config,target,expected", [
    ("sip:123@provider.example", {"trunk_server": "provider.example"}, None, True),
    ("sip:123@voice.example", {"trunk_server": "registrar.example", "trunk_domain": "voice.example"}, None, True),
    ("sip:123@VOICE.EXAMPLE.:5070", {"trunk_server": "registrar.example", "trunk_domain": "voice.example", "trunk_port": 5070}, None, True),
    ("sip:123@voice.example:5071", {"trunk_server": "registrar.example", "trunk_domain": "voice.example", "trunk_port": 5070}, None, False),
    ("sip:123@voice.example.other.example", {"trunk_server": "registrar.example", "trunk_domain": "voice.example"}, None, False),
    ("sip:123@PROVIDER.EXAMPLE.:5070;transport=tcp", {"trunk_server": "provider.example", "trunk_port": 5070}, None, True),
    ("sip:123@provider.example:5060", {"trunk_server": "provider.example", "trunk_port": 5070}, None, False),
    ("sip:123@proxy.example:5080", {"trunk_server": "provider.example", "trunk_outbound_proxy": "sip:proxy.example:5080;transport=tcp"}, None, True),
    ("sip:123@198.51.100.7:5090", {"trunk_server": "provider.example"}, ("198.51.100.7", 5090), True),
    ("sip:123@198.51.100.7", {"trunk_server": "provider.example"}, ("198.51.100.7", 5090), False),
    ("sip:desk@192.0.2.20", {"trunk_server": "provider.example"}, None, False),
    ("sip:123@provider.example.attacker.example", {"trunk_server": "provider.example"}, None, False),
    ("sip:provider.example@other.example", {"trunk_server": "provider.example"}, None, False),
    ("sip:123@[2001:db8::1]:5070", {"trunk_server": "[2001:db8::1]", "trunk_port": 5070}, None, True),
    ("sips:123@provider.example", {"trunk_server": "provider.example", "trunk_port": 5061}, None, True),
    ("sips:123@provider.example", {"trunk_server": "sips:provider.example"}, None, True),
    ("sips:123@proxy.example", {"trunk_server": "provider.example", "trunk_outbound_proxy": "sips:proxy.example"}, None, True),
    ("sips:123@proxy.example:5060", {"trunk_server": "provider.example", "trunk_outbound_proxy": "sips:proxy.example:5060"}, None, True),
    ("sip:123@[2001:0db8:0:0:0:0:0:1]", {"trunk_server": "[2001:db8::1]"}, None, True),
    ("sip:123@[2001:db8::1]", {"trunk_server": "provider.example"}, ("2001:0db8:0:0:0:0:0:1", 5060), True),
    ("invalid uri", {"trunk_server": "provider.example"}, None, False),
    ("sip:123@provider.example", {}, None, False),
])
def test_trunk_recognition_uses_routing_authority_not_caller_text(uri, config, target, expected):
    assert trunk_identity.is_trunk_uri(uri, config, target) is expected
