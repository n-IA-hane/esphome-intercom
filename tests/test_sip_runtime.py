"""Behavioral tests for shared SIP runtime helpers."""

from __future__ import annotations

from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from tests.terminal_test_inputs import legacy_intent_from

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import types
import unittest


ROOT = Path(__file__).resolve().parents[1]
# Keep this legacy hass.data adapter out of the shared integration namespace.
PKG_NAME = "voip_stack_sip_runtime_test"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load_module(name: str):
    if PKG_NAME not in sys.modules:
        package = types.ModuleType(PKG_NAME)
        package.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = package
    full_name = f"{PKG_NAME}.{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, PKG_DIR.joinpath(*name.split(".")).with_suffix(".py"))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {full_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


DOMAIN = _load_module("ha.configuration.const").DOMAIN
runtime_data = types.ModuleType(f"{PKG_NAME}.ha.runtime.entry")
RuntimeServices = _load_module("ha.runtime.services").RuntimeServices
runtime_data.integration_services = lambda hass: hass.data.setdefault(DOMAIN, {}).setdefault("services", RuntimeServices())
runtime_data.call_projection = lambda hass: hass.data.get(DOMAIN, {}).get(
    "call_registry"
)
runtime_data.endpoint_directory = lambda hass: hass.data.get(DOMAIN, {}).get(
    "endpoint_registry",
    SimpleNamespace(get=lambda _endpoint_id: None),
)
runtime_data.sip_endpoint_manager = lambda hass: hass.data.get(DOMAIN, {}).get(
    "sip_endpoint"
)
runtime_data.sip_registrar = lambda hass: hass.data.get(DOMAIN, {}).get(
    "sip_registrar"
)
runtime_data.sip_trunk = lambda hass: hass.data.get(DOMAIN, {}).get("sip_trunk")
runtime_data.sip_trunks = lambda hass: {"": runtime_data.sip_trunk(hass)} if runtime_data.sip_trunk(hass) is not None else {}
runtime_data.runtime_data = lambda hass: hass.runtime
sys.modules[runtime_data.__name__] = runtime_data
sys.modules.pop(f"{PKG_NAME}.ha.sip.signaling", None)
sip_runtime = _load_module("ha.sip.signaling")
enable_reused_tcp_connection = sip_runtime.enable_reused_tcp_connection
send_bye = sip_runtime.send_bye
send_final_response = sip_runtime.send_final_response
sip_servers = sip_runtime.sip_servers
uri_transport = sip_runtime.uri_transport


class _Hass(SimpleNamespace):
    """Explicit adapter inventory for the real signaling service selector."""

    def __init__(self, *, data):
        services = RuntimeServices()
        values = data.get(DOMAIN, {})
        for source, target in (("sip_endpoint", "udp_listener"), ("sip_trunk", "trunk"),
                               ("sip_registrar", "registrar")):
            if (value := values.get(source)) is not None:
                services.attach(target, value)
        super().__init__(data=data, runtime=SimpleNamespace(services=services, trunk_configs={}))


class _CallRegistry:
    """Explicit session and signaling-owner facts supplied by each unit fixture."""

    def __init__(self, *, sessions):
        model = _load_module('pbx.call.session')
        self.sessions = {}
        for identity, values in sessions.items():
            session = model.CallSession(identity, getattr(values, "generation", 1))
            facts = dict(getattr(values, "metadata", {}))
            participant_names = ("endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id")
            session.update_participants(**{name: facts.pop(name) for name in participant_names if name in facts})
            session.update_metadata(**facts)
            session.callee = getattr(values, "callee", "")
            session.answer_committed = bool(getattr(values, "answer_committed", False))
            self.sessions[identity] = session
        self.bridge_links = {}

    def get_session(self, call_id, *, generation=None):
        session = self.sessions.get(call_id)
        return session if session is not None and (generation is None or session.generation == generation) else None

    def resolve_session_id(self, call_id):
        return call_id

    def bridge_link_for(self, call_id):
        return self.bridge_links.get(call_id, "")


class _Server:
    def __init__(self, *, owns: str = "") -> None:
        self.owns = owns
        self.final_calls: list[tuple] = []
        self.bye_calls: list[str] = []
        self.active_dialogs = {}
        self.pending_invites = {}

    def send_final_response(self, call_id, status, reason, **kwargs):
        self.final_calls.append((call_id, status, reason, kwargs))
        return call_id == self.owns

    def send_bye(self, call_id):
        self.bye_calls.append(call_id)
        return call_id == self.owns

    async def async_send_bye(self, call_id):
        if call_id not in self.active_dialogs:
            return False
        self.active_dialogs.pop(call_id)
        return self.send_bye(call_id)


class _TcpServer:
    def __init__(self) -> None:
        self.opened: list[tuple[tuple[str, int], str]] = []
        self.closed: list[tuple[tuple[str, int], str]] = []
        self.send = object()
        self.responses = object()

    def open_reused_dialog(self, addr, call_id):
        self.opened.append((addr, call_id))
        return self.send, self.responses

    def close_reused_dialog(self, addr, call_id):
        self.closed.append((addr, call_id))


class SipRuntimeTest(unittest.IsolatedAsyncioTestCase):
    def _terminal_call(self, owner):
        sessions = _load_module('pbx.call.session')
        session = sessions.CallSession("call-1", 1)
        session.add_leg(sessions.CallLeg("call-1", sessions.LegKind.SIP, sip_call_id="call-1"))
        hass = _Hass(data={DOMAIN: {"sip_endpoint": owner}})
        return session, hass

    async def test_terminal_signaling_selects_exactly_one_sip_action(self) -> None:
        owner = _Server(owns="call-1")
        owner.active_dialogs["call-1"] = object()
        session, hass = self._terminal_call(owner)
        intent = legacy_intent_from(sip_runtime.TerminationIntent, "local_hangup")
        prepared = sip_runtime.prepare_sip_termination(hass, session, intent)
        await session.terminate(intent, preparation=prepared)
        self.assertEqual(owner.bye_calls, ["call-1"])
        self.assertEqual(owner.final_calls, [])

    async def test_terminal_signaling_falls_back_to_final_response(self) -> None:
        owner = _Server(owns="call-1")
        owner.pending_invites["call-1"] = object()
        session, hass = self._terminal_call(owner)
        intent = legacy_intent_from(sip_runtime.TerminationIntent, "busy")
        prepared = sip_runtime.prepare_sip_termination(hass, session, intent)
        await session.terminate(intent, preparation=prepared)
        self.assertEqual(owner.final_calls[0][:3], ("call-1", 486, "Busy Here"))
        self.assertFalse(owner.bye_calls)

    async def test_remote_termination_does_not_echo_signaling(self) -> None:
        owner = _Server(owns="call-1")
        session, hass = self._terminal_call(owner)
        # The listener has already removed the exact peer-ended dialog.
        intent = legacy_intent_from(sip_runtime.TerminationIntent, "remote_hangup")
        prepared = sip_runtime.prepare_sip_termination(hass, session, intent)
        await session.terminate(intent, preparation=prepared)
        self.assertEqual(owner.bye_calls, [])
        self.assertEqual(owner.final_calls, [])

    def test_server_discovery_prefers_manager_and_includes_trunk(self) -> None:
        manager = object()
        legacy_udp = object()
        legacy_tcp = object()
        trunk_endpoint = object()
        hass = _Hass(
            data={
                DOMAIN: {
                    "sip_endpoint": manager,
                    "sip_server": legacy_udp,
                    "sip_tcp_server": legacy_tcp,
                    "sip_trunk": SimpleNamespace(inbound_endpoint=trunk_endpoint),
                }
            }
        )

        self.assertEqual(sip_servers(hass), [manager, trunk_endpoint])

    def test_final_response_and_bye_stop_at_dialog_owner(self) -> None:
        owner = _Server(owns="call-1")
        registry = _CallRegistry(
            sessions={
                "call-1": SimpleNamespace(
                    generation=1,
                    answer_committed=True,
                    metadata={},
                    callee="",
                )
            },
        )
        hass = _Hass(
            data={DOMAIN: {"sip_endpoint": owner, "call_registry": registry}}
        )

        self.assertTrue(
            send_final_response(
                hass,
                "call-1",
                200,
                "OK",
                answer_sdp="v=0",
                expected_generation=1,
            )
        )
        self.assertTrue(send_bye(hass, "call-1"))
        self.assertEqual(len(owner.final_calls), 1)
        self.assertEqual(len(owner.bye_calls), 1)

    def test_success_response_requires_current_answer_commit(self) -> None:
        owner = _Server(owns="call-1")
        registry = _CallRegistry(
            sessions={
                "call-1": SimpleNamespace(
                    generation=2,
                    answer_committed=False,
                )
            },
        )
        hass = _Hass(
            data={DOMAIN: {"sip_endpoint": owner, "call_registry": registry}}
        )

        self.assertFalse(
            send_final_response(
                hass,
                "call-1",
                200,
                "OK",
                expected_generation=1,
            )
        )
        self.assertEqual(owner.final_calls, [])

    def test_success_response_resolves_answering_endpoint_identity(self) -> None:
        owner = _Server(owns="call-identity")
        session = SimpleNamespace(
            metadata={"dest_endpoint_id": "kitchen"},
            callee="427",
            generation=2,
            answer_committed=True,
        )
        call_registry = _CallRegistry(
            sessions={"call-identity": session},
        )
        endpoint = SimpleNamespace(name="Cucina", sip_uri_user="428")
        endpoint_registry = SimpleNamespace(
            get=lambda endpoint_id: endpoint if endpoint_id == "kitchen" else None
        )
        hass = _Hass(
            data={
                DOMAIN: {
                    "sip_endpoint": owner,
                    "call_registry": call_registry,
                    "endpoint_registry": endpoint_registry,
                }
            }
        )

        self.assertTrue(
            send_final_response(
                hass,
                "call-identity",
                200,
                "OK",
                answer_sdp="v=0",
                expected_generation=2,
            )
        )
        kwargs = owner.final_calls[-1][3]
        self.assertEqual(kwargs["connected_identity_name"], "Cucina")
        self.assertEqual(kwargs["connected_identity_user"], "428")

    def test_failure_response_does_not_publish_connected_identity(self) -> None:
        owner = _Server(owns="call-failure")
        hass = _Hass(
            data={
                DOMAIN: {
                    "sip_endpoint": owner,
                    "call_registry": _CallRegistry(
                        sessions={
                            "call-failure": SimpleNamespace(
                                metadata={"connected_party": "Cucina"},
                                callee="427",
                            )
                        },
                    ),
                }
            }
        )

        self.assertTrue(
            send_final_response(hass, "call-failure", 486, "Busy Here")
        )
        kwargs = owner.final_calls[-1][3]
        self.assertEqual(kwargs["connected_identity_name"], "")
        self.assertEqual(kwargs["connected_identity_user"], "")

    def test_application_answer_identity_does_not_reflect_the_caller(self) -> None:
        for application_user, application_name in (
            ("voicemail.kitchen", "Kitchen mailbox"),
            ("*97", "My mailbox"),
            ("announcements", "Announcements"),
        ):
            with self.subTest(application=application_user):
                owner = _Server(owns="application-call")
                session = SimpleNamespace(
                    metadata={
                        "endpoint_id": "caller",
                        "source_endpoint_id": "caller",
                        "dest_endpoint_id": "",
                        "target_endpoint_id": "",
                        "sip_uri": f"sip:{application_user}@pbx.example.test",
                    },
                    callee=application_name,
                    generation=3,
                    answer_committed=True,
                )
                caller = SimpleNamespace(name="Calling phone", sip_uri_user="2600")
                hass = _Hass(data={DOMAIN: {
                    "sip_endpoint": owner,
                    "call_registry": _CallRegistry(
                        sessions={"application-call": session},
                    ),
                    "endpoint_registry": SimpleNamespace(
                        get=lambda endpoint_id: caller if endpoint_id == "caller" else None,
                    ),
                }})

                self.assertTrue(send_final_response(
                    hass, "application-call", 200, "OK", expected_generation=3,
                ))
                kwargs = owner.final_calls[-1][3]
                self.assertEqual(kwargs["connected_identity_name"], application_name)
                self.assertEqual(kwargs["connected_identity_user"], application_user)

    def test_explicit_answer_identity_is_preserved_after_call_rearrangement(self) -> None:
        for identity_key in ("dest_endpoint_id", "target_endpoint_id", "endpoint_id"):
            with self.subTest(identity_key=identity_key):
                # An explicit destination remains authoritative even when it
                # has replaced the original source after call rearrangement.
                source_id = "caller" if identity_key == "endpoint_id" else "kitchen"
                session = SimpleNamespace(
                    metadata={identity_key: "kitchen", "source_endpoint_id": source_id},
                    callee="Previous destination",
                )
                kitchen = SimpleNamespace(name="Cucina", sip_uri_user="428")
                hass = _Hass(data={DOMAIN: {
                    "call_registry": _CallRegistry(
                        sessions={"rearranged-call": session},
                    ),
                    "endpoint_registry": SimpleNamespace(
                        get=lambda endpoint_id: kitchen if endpoint_id == "kitchen" else None,
                    ),
                }})
                self.assertEqual(
                    sip_runtime._connected_identity_for_call(hass, "rearranged-call"),
                    ("Cucina", "428"),
                )

    def test_uri_transport_defaults_to_udp(self) -> None:
        self.assertEqual(uri_transport(SimpleNamespace(params=())), "UDP")
        self.assertEqual(
            uri_transport(SimpleNamespace(params=(("transport", "tcp"),))),
            "TCP",
        )

    def test_registered_udp_flow_uses_selected_registrar_owner(self) -> None:
        selected = object()
        calls = []
        registrar = SimpleNamespace(
            select_outbound_flow=lambda username, uri, *, allow_ordinary=False: (
                calls.append((username, uri, allow_ordinary)) or selected
            )
        )
        hass = _Hass(data={DOMAIN: {"sip_registrar": registrar}})
        uri = SimpleNamespace(params=())

        self.assertIs(
            sip_runtime.select_registered_outbound_flow(
                hass, uri, entry=RosterEntry("registered-phone")
            ),
            selected,
        )
        self.assertEqual(calls, [("registered-phone", uri, True)])
        self.assertIsNone(sip_runtime.select_registered_outbound_flow(
            _Hass(data={DOMAIN: {}}), uri,
            entry=RosterEntry("registered-phone"),
        ))

    def test_tcp_contact_reuses_registered_flow_and_releases_dialog(self) -> None:
        tcp_server = _TcpServer()
        hass = _Hass(
            data={DOMAIN: {"sip_endpoint": SimpleNamespace(tcp_server=tcp_server)}}
        )
        client = SimpleNamespace(
            dialog_ids=SimpleNamespace(call_id="call-2"),
            use_reused_tcp_connection=lambda **kwargs: setattr(
                client,
                "reused",
                kwargs,
            ),
        )
        uri = SimpleNamespace(
            host="192.0.2.10",
            port=5090,
            params=(("transport", "tcp"),),
        )

        self.assertTrue(
            enable_reused_tcp_connection(
                hass,
                client,
                uri,
                target="Desk",
                default_sip_port=5060,
            )
        )
        self.assertEqual(tcp_server.opened, [(('192.0.2.10', 5090), 'call-2')])
        self.assertIs(client.reused["send"], tcp_server.send)
        self.assertIs(client.reused["responses"], tcp_server.responses)
        client.reused["close"]()
        self.assertEqual(tcp_server.closed, [(('192.0.2.10', 5090), 'call-2')])

    def test_udp_contact_does_not_attempt_tcp_reuse(self) -> None:
        hass = _Hass(data={DOMAIN: {}})
        client = SimpleNamespace(dialog_ids=SimpleNamespace(call_id="call-3"))
        uri = SimpleNamespace(host="192.0.2.11", port=None, params=())

        self.assertFalse(
            enable_reused_tcp_connection(
                hass,
                client,
                uri,
                target="Desk",
                default_sip_port=5060,
            )
        )


if __name__ == "__main__":
    unittest.main()
