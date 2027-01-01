"""HA and the ESP must agree on SIP addresses in both directions.

HA resolves a peer to a Request-URI user (SIP username, else extension, else
its text name). The ESP decides admission from that user and the registrar
that owns the line. Each side was green alone while real calls were rejected,
so this joins HA's actual URI builder to the ESP's actual registration engine.
"""

from pathlib import Path
import os
import subprocess

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.pbx.plan import peer as peer_module

ROOT = Path(__file__).resolve().parents[1]
VOIP = Path(os.environ.get("VOIP_STACK_REPO", ROOT.parent / "esphome-voip-stack"))
SOURCE = VOIP / "esphome/components/voip_stack"


def wire_user(**fields) -> str:
    """Return the Request-URI user exactly as HA serializes it for one ESP peer."""
    peer = peer_module.Peer(host="192.0.2.10", endpoint_kind="esphome", **fields)
    wire = str(peer_module.sip_uri_for_peer(peer, default_port=5060))
    assert sip.parse_sip_uri(wire).user == peer.request_uri_user
    return wire.split(":", 1)[1].rsplit("@", 1)[0]


HA_TARGETS = {
    "username-with-extension": wire_user(name="Kitchen Panel", extension="101", sip_uri_user="kitchen-panel"),
    "extension": wire_user(name="Kitchen Panel", extension="101"),
    "username": wire_user(name="Kitchen Panel", sip_uri_user="kitchen-panel"),
    "text-name": wire_user(name="Kitchen Panel"),
}


def test_ha_serializes_each_addressing_layer():
    assert HA_TARGETS == {"username-with-extension": "kitchen-panel", "extension": "101",
                         "username": "kitchen-panel", "text-name": "Kitchen%20Panel"}


@pytest.fixture(scope="module")
def esp_registration_engine(tmp_path_factory):
    folder = tmp_path_factory.mktemp("esp-registration-engine")
    defines = folder / "esphome/core/defines.h"
    defines.parent.mkdir(parents=True)
    defines.write_text("")
    binary = folder / "registration"
    built = subprocess.run([
        "g++", "-std=c++17", "-g", "-fsanitize=address,undefined", "-fno-omit-frame-pointer",
        "-DUSE_ESPHOME_VOIP_REGISTRATION", "-DUSE_VOIP_HA_AUTO_REGISTER", "-DVOIP_REGISTRATION_CAPACITY=2",
        "-I", str(folder), "-I", str(SOURCE), str(SOURCE / "sip_registration.cpp"),
        str(VOIP / "tests/fixtures/registration_engine.cpp"), "-lcrypto", "-o", str(binary),
    ], capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    return binary


@pytest.mark.parametrize("transport", ["udp", "tcp"])
@pytest.mark.parametrize("layer", sorted(HA_TARGETS))
def test_registered_esp_line_admits_every_ha_target(esp_registration_engine, transport, layer):
    result = subprocess.run([esp_registration_engine, "registrar-target", transport, HA_TARGETS[layer]],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"PASS registrar-target {transport}\n"


def test_esp_direct_line_selects_local_contacts_and_sends_other_targets_to_ha(tmp_path, monkeypatch):
    """Run the ESP's own call selection, destination identity and SIP URI builder."""
    monkeypatch.syspath_prepend(str(VOIP / "tests"))
    from test_correlated_call_behavior import correlated_fixture_source, write_consumer_includes

    write_consumer_includes(tmp_path)
    source = tmp_path / "dial.cpp"
    source.write_text(correlated_fixture_source() + r'''
#include <iostream>
int main(int argc, char **argv) {
  VoipStack phone;
  phone.phonebook_.clear();
  phone.ha_peer_name_ = "Casa";
  for (auto entry : {"Casa|Casa|192.0.2.10|5060|40000|sip_tcp",
                     "Cucina|Cucina|192.0.2.30|5060|40000|sip_udp",
                     "Studio|Studio|192.0.2.31|5060|40000|sip_tcp",
                     "WS3|WS3|192.0.2.47|5060|40000|sip_udp",
                     "Kitchen_Panel_v2|Kitchen Panel v2|192.0.2.34|5060|40000|sip_udp"})
    assert(phone.phonebook_.add_one(entry) == AddResult::Added);
  for (int i = 1; i < argc; ++i) {
    phone.call(argv[i]);
    assert(phone.invites == i);
    auto authority = phone.transport.ip + ":" + std::to_string(phone.get_current_contact_port());
    std::cout << phone.transport.ip << " " << (phone.get_current_contact_sip_transport_tcp() ? "tcp" : "udp")
              << " " << sip_target_uri(phone.identity.dest_route, authority) << "\n";
    phone.stop();
  }
}
''')
    binary = tmp_path / "dial"
    built = subprocess.run([
        "g++", "-std=c++17", "-Wall", "-Wextra", "-Werror", "-DUSE_ESP32",
        "-I", str(tmp_path), "-I", str(VOIP), "-I", str(SOURCE), str(source), "-o", str(binary),
    ], capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    direct = {
        "Casa": "192.0.2.10 tcp sip:Casa@192.0.2.10:5060",
        "Cucina": "192.0.2.30 udp sip:Cucina@192.0.2.30:5060",
        "Studio": "192.0.2.31 tcp sip:Studio@192.0.2.31:5060",
        "WS3": "192.0.2.47 udp sip:WS3@192.0.2.47:5060",
        "Kitchen_Panel_v2": "192.0.2.34 udp sip:Kitchen%20Panel%20v2@192.0.2.34:5060",
        "sip:Cucina@192.0.2.90": "192.0.2.90 udp sip:Cucina@192.0.2.90",
    }
    via_ha = ("Corridoio", "Nonna", "Elena", "Salotto", "200", "101", "RG Casa", "CG Casa",
              "Cucina@192.0.2.30", "Reception@Hotel", "Caffè 20%@Casa", "*42", "*123#")
    result = subprocess.run([binary, *direct, *via_ha], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    routes = result.stdout.splitlines()
    assert routes[:len(direct)] == list(direct.values())
    for dialed, route in zip(via_ha, routes[len(direct):], strict=True):
        host, transport, uri = route.split()
        assert (host, transport) == ("192.0.2.10", "tcp")
        assert sip.parse_sip_uri(uri) == sip.SipUri(dialed, "192.0.2.10", 5060)
