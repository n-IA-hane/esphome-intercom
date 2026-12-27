#!/usr/bin/env python3
"""SIP registrar authentication and lifecycle contracts."""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.admission import route_refusal_response
from .support.sip_policy import configured_registrar_policy

from .voip_phase1_support import (
    router,
    sip,
    sip_auth,
    sip_registrar,
    unittest,
)


class SipRegistrarTest(unittest.IsolatedAsyncioTestCase):
    def test_new_invite_admission_rejects_reused_or_expired_credentials(self):
        from dataclasses import replace

        account = sip_registrar.SipAccount("phone", "Phone", "test-only")
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[account],
            local_ip="127.0.0.1", local_sip_port=5060)
        addr = ("127.0.0.1", 5062)
        request = sip.SipMessage(method="INVITE", uri="sip:desk@127.0.0.1",
            headers=(("From", "<sip:phone@127.0.0.1>;tag=a"), ("To", "<sip:desk@127.0.0.1>"),
                     ("Call-ID", "admission"), ("CSeq", "1 INVITE")))
        _, challenge, _ = registrar.authorize_invite(request, addr, "UDP")

        def signed(password, count=1, method="INVITE"):
            authorization = sip_auth.build_digest_authorization(challenge_header=challenge,
                username=account.username, password=password, method=method, uri=request.uri,
                nonce_count=count, cnonce="caller")
            return replace(request, headers=(*request.headers, ("Authorization", authorization)))

        for wrong in (signed("wrong"), signed(account.password, method="REGISTER")):
            principal, retry, _ = registrar.authorize_invite(wrong, addr, "UDP")
            self.assertIsNone(principal)
            self.assertNotIn("stale=true", retry)
        accepted = signed(account.password)
        self.assertIs(registrar.authorize_invite(accepted, addr, "UDP")[0], account)
        # The listener serves live retransmissions from its own transaction.
        # A fresh application admission cannot spend the same nonce-count twice.
        self.assertIsNone(registrar.authorize_invite(accepted, addr, "UDP")[0])
        altered = replace(accepted, body=b"different offer")
        principal, retry, _ = registrar.authorize_invite(altered, addr, "UDP")
        self.assertIsNone(principal)
        self.assertIn("stale=true", retry)
        nonce = sip_auth.parse_digest_challenge(challenge)["nonce"]
        registrar.nonces[nonce] = 0
        principal, retry, _ = registrar.authorize_invite(signed(account.password, count=2), addr, "UDP")
        self.assertIsNone(principal)
        self.assertIn("stale=true", retry)
        self.assertFalse(registrar.registrations)

    def test_successive_invites_with_a_fixed_cnonce_each_need_one_challenge(self):
        from dataclasses import replace

        account = sip_registrar.SipAccount("desk", "Desk", "fixture-only")
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(), enabled=True,
            accounts=[account], local_ip="127.0.0.1", local_sip_port=5060)
        address = ("127.0.0.2", 5060)
        requests = []
        for number in (1, 2):
            request = sip.SipMessage(method="INVITE", uri="sip:office@127.0.0.1",
                headers=(("From", "<sip:desk@127.0.0.1>;tag=desk"), ("To", "<sip:office@127.0.0.1>"),
                         ("Call-ID", f"call-{number}"), ("CSeq", "1 INVITE"),
                         ("Via", f"SIP/2.0/UDP 127.0.0.2;branch=z9hG4bK-{number}")))
            principal, challenge, tag = registrar.authorize_invite(request, address, "UDP")
            self.assertIsNone(principal)
            self.assertEqual(registrar.authorize_invite(request, address, "UDP"), (None, challenge, tag))
            auth = sip_auth.build_digest_authorization(challenge_header=challenge,
                username=account.username, password=account.password, method="INVITE", uri=request.uri,
                nonce_count=1, cnonce="fixed-client")
            signed = replace(request, headers=(*request.headers[:-2], ("CSeq", "2 INVITE"),
                ("Via", f"SIP/2.0/UDP 127.0.0.2;branch=z9hG4bK-signed-{number}"), ("Authorization", auth)))
            self.assertEqual(registrar.authorize_invite(signed, address, "UDP"), (account, "", ""))
            requests.append((request, tag, signed))
        self.assertNotEqual(requests[0][1], requests[1][1])
        for request, tag, signed in requests:
            self.assertEqual(registrar.authorize_invite(request, address, "UDP")[2], tag)
            principal, challenge, _ = registrar.authorize_invite(signed, address, "UDP")
            self.assertIsNone(principal)
            self.assertIn("stale=true", challenge)

    def test_shared_flow_identity_requires_one_enabled_registered_account(self) -> None:
        from dataclasses import replace

        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(), enabled=True,
            accounts=[sip_registrar.SipAccount(name, name, "test-only") for name in ("alice", "bob")],
            local_ip="192.0.2.1", local_sip_port=5060)
        address = ("192.0.2.50", 5062)
        for name in ("alice", "bob"):
            registrar.registrations[name] = sip_registrar.SipRegistration(
                name, f"sip:{name}@192.0.2.50:5062", *address, "UDP", 9999999999)
        self.assertIsNone(registrar.account_for_source(address, "UDP"))
        self.assertEqual(registrar.account_for_source(address, "UDP", username="BOB").username, "bob")
        self.assertIsNone(registrar.account_for_source(address, "UDP", username="unknown"))
        self.assertIsNone(registrar.account_for_source((address[0], 5063), "UDP", username="bob"))
        self.assertIsNone(registrar.account_for_source(address, "TCP", username="bob"))
        registrar.accounts["bob"] = replace(registrar.accounts["bob"], enabled=False)
        self.assertIsNone(registrar.account_for_source(address, "UDP", username="bob"))
        self.assertEqual(registrar.account_for_source(address, "UDP").username, "alice")
        registrar.registrations["alice#2"] = replace(registrar.registrations["alice"],
            contact_uri="sip:alice-other@192.0.2.50:5062")
        self.assertEqual(registrar.account_for_source(address, "UDP").username, "alice")

    def test_directory_and_source_queries_expire_once_and_use_only_live_contacts(self):
        from unittest.mock import patch

        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(), enabled=True,
            accounts=[sip_registrar.SipAccount(name, name, "test-only") for name in ("Alice", "Bob", "Expired")],
            local_ip="192.0.2.1", local_sip_port=5060)
        registrar.provision_desk("standby", "test-only", "192.0.2.12")
        for user, port, q in (("Bob", 5063, 1), ("Alice", 5064, .5), ("Alice", 5065, 1),
                              ("Alice", 5062, 1), ("Expired", 5062, 1)):
            registrar.registrations[f"{user}:{port}"] = sip_registrar.SipRegistration(
                user, f"sip:{user}@192.0.2.50:{port}", "192.0.2.50", port, "UDP",
                0 if user == "Expired" else 9999999999, q=q)
        with patch.object(registrar, "expire", wraps=registrar.expire) as expire:
            alice, bob = registrar.registered_roster_entries()
            expire.assert_called_once_with()
            assert (alice.id, bob.id) == ("Alice", "Bob")
            assert [row["uri"] for row in alice.metadata["sip_contacts"]] == [
                f"sip:Alice@192.0.2.50:{port}" for port in (5062, 5065, 5064)]
            for name in (None, "ALICE"):
                expire.reset_mock()
                assert registrar.account_for_source(("192.0.2.50", 5062), "udp", username=name).username == "Alice"
                expire.assert_called_once_with()
        registrar.registrations["Alice:5062"].expires_at = 0
        assert registrar.account_for_source(("192.0.2.50", 5062), "UDP") is None

    def test_closed_flow_removes_only_its_bindings(self) -> None:
        changes: list[tuple[str, bool]] = []
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
            on_registration_change=lambda username, registered: changes.append(
                (username, registered)
            ),
        )
        registrar.registrations = {
            "Phone": sip_registrar.SipRegistration(
                "Phone", "sip:Phone@192.0.2.50:40000;transport=tcp",
                "192.0.2.50", 40000, "TCP", 9999999999,
            ),
            "Phone#2": sip_registrar.SipRegistration(
                "Phone", "sip:Phone@192.0.2.50:41000;transport=tcp",
                "192.0.2.50", 41000, "TCP", 9999999999,
            ),
        }

        self.assertTrue(registrar.remove_flow("192.0.2.50", 40000, "tcp"))
        self.assertEqual(
            [item.source_port for item in registrar.registered_contacts("Phone")],
            [41000],
        )
        self.assertEqual(changes, [])
        self.assertTrue(registrar.remove_flow("192.0.2.50", 41000, "TCP"))
        self.assertEqual(changes, [("Phone", False)])
        self.assertFalse(registrar.remove_flow("192.0.2.50", 41000, "TCP"))

    @staticmethod
    def _authorized_register(
        registrar,
        *,
        username: str,
        password: str,
        call_id: str,
        cseq: int,
        contacts: list[str],
        expires: int | None = 120,
        host: str = "192.0.2.50",
        port: int = 5062,
        transport: str = "UDP",
        supported: str = "",
        request_uri: str = "sip:192.168.1.10",
        digest_uri: str = "",
    ) -> sip.SipMessage:
        challenge = registrar._challenge()[1]
        authorization = sip_auth.build_digest_authorization(
            challenge_header=challenge,
            username=username,
            password=password,
            method="REGISTER",
            uri=digest_uri or request_uri,
        )
        headers = [
            ("Via", f"SIP/2.0/{transport} {host}:{port};branch=z9hG4bK{call_id};rport"),
            ("From", f"<sip:{username}@192.168.1.10>;tag=a"),
            ("To", f"<sip:{username}@192.168.1.10>"),
            ("Call-ID", call_id),
            ("CSeq", f"{cseq} REGISTER"),
            *(("Contact", contact) for contact in contacts),
            ("Authorization", authorization),
        ]
        if expires is not None:
            headers.append(("Expires", str(expires)))
        if supported:
            headers.append(("Supported", supported))
        return sip.parse_message(
            sip.build_request("REGISTER", request_uri, headers, b"")
        )

    async def test_only_a_changed_contact_refreshes_the_phonebook(self):
        registrar = sip_registrar.SipRegistrar(
            policy=configured_registrar_policy(), enabled=True,
            accounts=[sip_registrar.SipAccount("desk", "Desk", "fixture-only")],
            local_ip="192.168.1.10", local_sip_port=5060)
        changes = []
        registrar.subscribe_contact_changes(changes.append)
        address = ("192.0.2.50", 5062)
        first = "<sip:desk@192.0.2.50:5062>"
        other = "<sip:desk@192.0.2.50:5064>"

        async def submit(cseq, contacts, *, expires=120, call_id="desk"):
            request = self._authorized_register(registrar, username="desk", password="fixture-only",
                call_id=call_id, cseq=cseq, contacts=contacts, expires=expires)
            result = await registrar.handle_register(request, address, "UDP")
            self.assertEqual(result.status, 200)
            return result.directory_changed

        self.assertTrue(await submit(1, [first]))
        lease, = registrar.registered_contacts("desk")
        self.assertFalse(await submit(2, [first], expires=300))
        renewed, = registrar.registered_contacts("desk")
        self.assertGreater(renewed.expires_at, lease.expires_at)
        self.assertEqual(len(changes), 2)
        self.assertFalse(await submit(3, []))
        self.assertTrue(await submit(4, [first + ";q=0.5"]))
        self.assertTrue(await submit(5, [other]))
        self.assertFalse(await submit(6, [other]))
        self.assertTrue(await submit(7, [other], expires=0))
        self.assertTrue(await submit(1, [first], call_id="restarted"))
        self.assertTrue(await submit(2, ["*"], call_id="restarted", expires=0))

    def _desk_registrar(self, **kwargs):
        registrar = sip_registrar.SipRegistrar(
            policy=configured_registrar_policy(), enabled=True, accounts=[],
            local_ip="192.168.1.10", local_sip_port=5060, **kwargs,
        )
        registrar.provision_desk("desk-demo", "demo", "192.0.2.50")
        return registrar

    def _desk_register(self, registrar, cseq, **kwargs):
        options = dict(username="desk-demo", password="demo", call_id="isolated",
                       contacts=["<sip:desk-demo@192.0.2.50:5062>"])
        return self._authorized_register(registrar, cseq=cseq, **(options | kwargs))

    async def test_unassigned_desk_can_only_register_from_its_own_host(self):
        from dataclasses import replace

        registrar = self._desk_registrar()
        address = ("192.0.2.50", 5062)
        request = self._desk_register(registrar, 1)
        wrong_host = await registrar.handle_register(request, ("192.0.2.51", 5062), "UDP")
        self.assertEqual(wrong_host.status, 401)
        self.assertEqual((await registrar.handle_register(
            self._desk_register(registrar, 2, password="wrong"), address, "UDP")).status, 401)
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        contact = ('<sip:desk-demo@192.0.2.99:5070>;reg-id=1;'
                   '+sip.instance="<urn:uuid:12345678-1234-1234-1234-123456789abc>"')
        response = await registrar.handle_register(self._desk_register(
            registrar, 3, contacts=[contact], supported="outbound, gruu"), address, "UDP")
        self.assertEqual(response.status, 200)
        self.assertNotIn("gruu", dict(response.headers)["Contact"])
        binding, = registrar.desk_contacts("DESK-DEMO")
        self.assertEqual(binding.contact_uri, "sip:desk-demo@192.0.2.50:5062")
        self.assertFalse(registrar.accounts)
        self.assertFalse(registrar.registrations)
        self.assertFalse(registrar.registered_contacts("desk-demo"))
        self.assertFalse(registrar.roster_entries())
        self.assertFalse(registrar.snapshot()["registrar_bindings"])
        self.assertIsNone(registrar.authentication_generation("desk-demo"))
        self.assertIsNone(registrar.account_for_source(address, "UDP"))
        self.assertFalse(registrar.registration_matches_source("desk-demo", *address, "UDP"))
        self.assertIsNone(registrar.incoming_contact("desk-demo", *address, "UDP"))
        self.assertIsNone(registrar.select_outbound_flow("desk-demo", sip.parse_sip_uri(binding.contact_uri)))

        invite = sip.SipMessage(method="INVITE", uri="sip:alice@192.168.1.10")
        _, challenge, _ = registrar.authorize_invite(invite, address, "UDP")
        authorization = sip_auth.build_digest_authorization(challenge_header=challenge,
            username="desk-demo", password="demo", method="INVITE", uri=invite.uri)
        signed = replace(invite, headers=(("Authorization", authorization),))
        self.assertIsNone(registrar.authorize_invite(signed, address, "UDP")[0])
        self.assertEqual((await registrar.handle_register(signed, address, "UDP")).status, 405)

    async def test_desk_renewal_evidence_and_expiration(self):
        from dataclasses import replace
        from unittest.mock import patch

        events, presence = [], []
        registrar = self._desk_registrar(on_registration_change=lambda *event: presence.append(event))
        registrar.subscribe_contact_changes(lambda users: events.append(set(users)))
        address = ("192.0.2.50", 5062)
        with patch.object(sip_registrar.time, "time", return_value=1000) as clock:
            request = self._desk_register(registrar, 1)
            self.assertEqual((await registrar.handle_register(request, address, "UDP")).status, 200)
            binding, = registrar.desk_contacts("desk-demo")
            self.assertEqual(binding.registered_at, 1000)
            self.assertEqual(registrar.next_expiration_at(), 1120)
            clock.return_value += 20
            registrar.provision_desk("desk-demo", "demo", address[0])
            self.assertEqual((await registrar.handle_register(request, address, "UDP")).status, 200)
            query = await registrar.handle_register(self._desk_register(registrar, 2, contacts=[]), address, "UDP")
            self.assertIn("expires=100", dict(query.headers)["Contact"])
            self.assertEqual(replace(binding, capabilities={}).registered_at, 1000)
            self.assertIs(registrar.desk_contacts("desk-demo")[0], binding)
            extra = self._desk_register(registrar, 3, contacts=["<sip:extra@192.0.2.50>"])
            self.assertEqual((await registrar.handle_register(extra, address, "UDP")).status, 403)
            self.assertEqual(events, [{"desk-demo"}])
            renewal = self._desk_register(registrar, 4)
            self.assertEqual((await registrar.handle_register(renewal, address, "UDP")).status, 200)
            self.assertEqual(registrar.desk_contacts("desk-demo")[0].registered_at, 1020)
            self.assertEqual(registrar.next_expiration_at(), 1140)
            clock.return_value = 1140
            self.assertTrue(registrar.expire())
            self.assertFalse(registrar.desk_contacts("desk-demo"))
            self.assertIsNone(registrar.next_expiration_at())
            await registrar.handle_register(renewal, address, "UDP")
            self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertEqual(events, [{"desk-demo"}] * 3)
        self.assertFalse(presence)

    async def test_desk_move_rotation_removal_and_account_conflict(self):
        events = []
        registrar = self._desk_registrar()
        registrar.subscribe_contact_changes(lambda users: events.append(set(users)))
        source = ("192.0.2.50", 5062)
        moved = ("192.0.2.51", 5062)

        async def register(sequence, address=source, **kwargs):
            request = self._desk_register(registrar, sequence, **kwargs)
            return (await registrar.handle_register(request, address, "UDP")).status

        self.assertEqual(await register(1), 200)
        registrar.provision_desk("desk-demo", "demo", moved[0])
        self.assertEqual(events, [{"desk-demo"}] * 2)
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertEqual(await register(2), 401)
        self.assertEqual(await register(3, moved), 200)
        registrar.provision_desk("desk-demo", "rotated", moved[0])
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertEqual(await register(4, moved), 401)
        self.assertEqual(await register(5, moved, password="rotated"), 200)
        self.assertFalse(registrar.remove_flow(*source, "UDP"))
        self.assertTrue(registrar.remove_flow(*moved, "UDP"))
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertEqual(await register(6, moved, password="rotated"), 200)
        registrar.remove_desk("DESK-DEMO")
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertEqual(await register(7, moved, password="rotated"), 401)
        registrar.provision_desk("desk-demo", "demo", source[0])
        self.assertEqual(await register(8), 200)
        account = sip_registrar.SipAccount("Desk-Demo", "Phone", "user")
        registrar.update_accounts([account])
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertEqual(events, [{"desk-demo"}] * 10)
        with self.assertRaises(ValueError):
            registrar.provision_desk("desk-demo", "demo", source[0])
        self.assertEqual(await register(9), 401)
        self.assertEqual(await register(10, username=account.username, password=account.password), 200)
        registrar.remove_desk("Desk-Demo")
        self.assertIs(registrar.account_for_source(source, "UDP"), account)
        registrar.update_accounts([])
        self.assertEqual(await register(11), 401)

    def test_desk_rejects_invalid_identities_and_disabled_account_collision(self):
        registrar = self._desk_registrar()
        registrar.update_accounts([sip_registrar.SipAccount("Disabled", "", "user", enabled=False)])
        for user, password, host in (
            ("disabled", "demo", "192.0.2.50"),
            (" ", "demo", "192.0.2.50"),
            ("desk-other", "", "192.0.2.50"),
            ("desk-other", "demo", ""),
            ("desk-other", "demo", "0.0.0.0"),
            ("desk-other", "demo", "desk.example"),
        ):
            with self.subTest(user=user, host=host), self.assertRaisesRegex(ValueError, "invalid_desk_identity"):
                registrar.provision_desk(user, password, host)

    async def test_desk_and_user_overlap_never_grants_implicit_account_authority(self):
        from dataclasses import asdict
        from types import SimpleNamespace
        from custom_components.voip_stack.drivers.sip.event_methods import SipApplicationMethods

        registrar = self._desk_registrar()
        account = sip_registrar.SipAccount("alice", "Alice", "user")
        registrar.update_accounts([account])
        address = ("192.0.2.50", 5062)
        request = self._authorized_register(registrar, username="alice", password="user",
            call_id="alice", cseq=1, contacts=["<sip:alice@192.0.2.50:5062>"])
        self.assertEqual((await registrar.handle_register(request, address, "UDP")).status, 200)
        user, = registrar.registered_contacts("alice")
        self.assertEqual(user.registered_at, user.expires_at - 120)
        old_lease = asdict(user)
        old_lease.pop("registered_at")
        self.assertEqual(sip_registrar.SipRegistration(**old_lease).registered_at, 0)
        self.assertIs(registrar.account_for_source(address, "UDP"), account)

        async def register(sequence, **kwargs):
            message = self._desk_register(registrar, sequence, **kwargs)
            return (await registrar.handle_register(message, address, "UDP")).status

        self.assertEqual(await register(2), 200)
        self.assertIsNone(registrar.account_for_source(address, "UDP"))
        self.assertIs(registrar.account_for_source(address, "UDP", username="alice"), account)
        self.assertIsNone(registrar.account_for_source(address, "UDP", username="desk-demo"))
        self.assertEqual([entry.id for entry in registrar.roster_entries()], ["alice"])
        methods = SipApplicationMethods(host=SimpleNamespace(), registrar=registrar)
        self.addAsyncCleanup(methods.stop)
        for method in ("MESSAGE", "PUBLISH", "SUBSCRIBE", "NOTIFY"):
            request = sip.SipMessage(method=method, uri="sip:alice@192.168.1.10",
                headers=(("From", "<sip:desk-demo@192.168.1.10>;tag=desk"),
                         ("To", "<sip:alice@192.168.1.10>"), ("Event", "presence"),
                         ("Call-ID", "events"), ("CSeq", "1 " + method)))
            with self.subTest(method=method):
                self.assertEqual((await methods.handle(request, address, "UDP")).status, 403)

        self.assertEqual(await register(1, contacts=["*"], expires=0), 500)
        self.assertTrue(registrar.desk_contacts("desk-demo"))
        self.assertEqual(await register(3, contacts=["*"], expires=0), 200)
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertIs(registrar.account_for_source(address, "UDP"), account)
        self.assertEqual(await register(4), 200)
        desk, = registrar.desk_contacts("desk-demo")
        self.assertTrue(registrar.remove_contact(desk.flow_key))
        self.assertFalse(registrar.desk_contacts("desk-demo"))
        self.assertIs(registrar.registered_contacts("alice")[0], user)

    async def test_register_digest_tolerates_only_matching_default_port(self) -> None:
        cases = [
            ("sip:192.168.1.10", "sip:192.168.1.10:5060", 200),
            ("sip:192.168.1.10:5060", "sip:192.168.1.10", 200),
            ("sip:192.168.1.10", "sip:192.168.1.10:5062", 401),
            ("sip:192.168.1.10", "sip:other@192.168.1.10:5060", 401),
            ("sip:192.168.1.10", "sip:192.168.1.11:5060", 401),
            ("sip:192.168.1.10", "sips:192.168.1.10:5061", 401),
            ("sip:192.168.1.10;transport=udp", "sip:192.168.1.10:5060;transport=tcp", 401),
            ("sip:192.168.1.10;transport=udp", "sip:192.168.1.10:5060;transport=udp", 200),
        ]
        for request_uri, digest_uri, expected in cases:
            with self.subTest(request_uri=request_uri, digest_uri=digest_uri):
                registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
                    enabled=True,
                    accounts=[sip_registrar.SipAccount("door", "Door", "secret")],
                    local_ip="192.168.1.10", local_sip_port=5060,
                )
                request = self._authorized_register(
                    registrar, username="door", password="secret", call_id="port-case",
                    cseq=1, contacts=["<sip:door@192.0.2.50:5062>"],
                    request_uri=request_uri, digest_uri=digest_uri,
                )
                result = await registrar.handle_register(request, ("192.0.2.50", 5062), "UDP")
                self.assertEqual(result.status, expected)

    def test_digest_nonce_cache_is_bounded(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        for _ in range(sip_registrar.MAX_ACTIVE_NONCES + 20):
            registrar._challenge()
        self.assertEqual(len(registrar.nonces), sip_registrar.MAX_ACTIVE_NONCES)

    def test_replay_cache_retires_the_nonce_with_its_counter(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch

        account = sip_registrar.SipAccount("phone", "Phone", "test-only")
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(), enabled=True, accounts=[account],
            local_ip="127.0.0.1", local_sip_port=5060)
        request = sip.SipMessage(method="INVITE", uri="sip:desk@127.0.0.1")
        signed = []
        with patch.object(sip_registrar, "MAX_NONCE_USE_RECORDS", 1):
            for address in (("127.0.0.2", 5060), ("127.0.0.3", 5060)):
                _, challenge, _ = registrar.authorize_invite(request, address, "UDP")
                header = sip_auth.build_digest_authorization(challenge_header=challenge,
                    username=account.username, password=account.password, method="INVITE", uri=request.uri)
                call = replace(request, headers=(("Authorization", header),))
                self.assertIs(registrar.authorize_invite(call, address, "UDP")[0], account)
                signed.append((call, address))
            old, old_address = signed[0]
            principal, challenge, _ = registrar.authorize_invite(old, old_address, "UDP")
            self.assertIsNone(principal)
            self.assertIn("stale=true", challenge)
            self.assertEqual(len(registrar.nonce_uses), 1)

    def test_register_aor_comes_from_to_not_request_uri_or_from(self) -> None:
        request = sip.parse_message(
            sip.build_request(
                "REGISTER",
                "sip:wrong@192.168.1.10",
                [
                    ("From", "<sip:also-wrong@192.168.1.10>;tag=a"),
                    ("To", "<sip:correct@192.168.1.10>"),
                ],
            )
        )

        self.assertEqual(
            sip_registrar._extract_register_username(request),
            "correct",
        )

    async def test_register_challenge_hides_accounts_and_reuses_source_nonce(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Known", "Known", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )

        def request(username: str) -> sip.SipMessage:
            return sip.parse_message(
                sip.build_request(
                    "REGISTER",
                    f"sip:{username}@192.168.1.10",
                    [
                        ("Via", "SIP/2.0/UDP 192.0.2.50:43000;branch=z9hG4bKenum;rport"),
                        ("From", f"<sip:{username}@192.168.1.10>;tag=a"),
                        ("To", f"<sip:{username}@192.168.1.10>"),
                        ("Call-ID", f"reg-{username}"),
                        ("CSeq", "1 REGISTER"),
                        ("Contact", f"<sip:{username}@192.0.2.50:43000>"),
                    ],
                )
            )

        known = await registrar.handle_register(
            request("Known"),
            ("192.0.2.50", 43000),
            "UDP",
        )
        unknown = await registrar.handle_register(
            request("Unknown"),
            ("192.0.2.50", 43000),
            "UDP",
        )

        self.assertEqual((known.status, unknown.status), (401, 401))
        self.assertEqual(
            [
                sip_auth.parse_digest_challenge(value)["algorithm"]
                for key, value in known.headers
                if key == "WWW-Authenticate"
            ],
            ["MD5"],
        )
        known_nonce = sip_auth.parse_digest_challenge(
            dict(known.headers)["WWW-Authenticate"]
        )["nonce"]
        unknown_nonce = sip_auth.parse_digest_challenge(
            dict(unknown.headers)["WWW-Authenticate"]
        )["nonce"]
        self.assertEqual(known_nonce, unknown_nonce)
        self.assertEqual(len(registrar.nonces), 1)

    def test_register_contacts_reject_non_sip_and_normalize_display_address(self) -> None:
        request = sip.SipMessage(
            method="REGISTER",
            uri="sip:ha@192.168.1.10",
            headers=(
                ("Contact", "https://example.invalid/phone"),
                ("Contact", '"Desk" <sip:desk@192.168.1.50:5090;transport=tcp>;expires=60'),
                ("Expires", "120"),
            ),
        )
        contacts = sip_registrar._register_contacts(request)
        self.assertEqual(
            contacts,
            [
                (
                    "sip:desk@192.168.1.50:5090;transport=tcp",
                    60,
                    '"Desk" <sip:desk@192.168.1.50:5090;transport=tcp>;expires=60',
                )
            ],
        )

    async def test_register_challenge_then_binding_roster_entry(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("SmartphoneDany", "Smartphone Dany", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        base_headers = [
            ("Via", "SIP/2.0/UDP 192.168.1.50:5062;branch=z9hG4bKreg;rport"),
            ("From", "<sip:SmartphoneDany@192.168.1.10>;tag=a"),
            ("To", "<sip:SmartphoneDany@192.168.1.10>"),
            ("Call-ID", "reg-1"),
            ("CSeq", "1 REGISTER"),
            ("Contact", "<sip:SmartphoneDany@192.168.1.50:5062;transport=udp>"),
            ("Expires", "120"),
        ]
        request_uri = "sip:SmartphoneDany@192.168.1.10"
        challenge_req = sip.parse_message(sip.build_request("REGISTER", request_uri, base_headers, b""))
        challenge = await registrar.handle_register(challenge_req, ("192.168.1.50", 5062), "UDP")
        self.assertEqual(challenge.status, 401)
        authenticate = dict(challenge.headers)["WWW-Authenticate"]
        authorization = sip_auth.build_digest_authorization(
            challenge_header=authenticate,
            username="SmartphoneDany",
            password="secret",
            method="REGISTER",
            uri=request_uri,
        )
        ok_req = sip.parse_message(
            sip.build_request("REGISTER", request_uri, base_headers + [("Authorization", authorization)], b"")
        )
        ok = await registrar.handle_register(ok_req, ("192.168.1.50", 5062), "UDP")
        self.assertEqual(ok.status, 200)
        # An identical transaction is a legal retransmission when the 200 OK
        # was lost, but the same digest cannot authorize a different binding.
        self.assertEqual(
            (await registrar.handle_register(ok_req, ("192.168.1.50", 5062), "UDP")).status,
            200,
        )
        replay_headers = [
            (name, "2 REGISTER" if name == "CSeq" else value)
            for name, value in base_headers
        ]
        replay_headers = [
            (
                name,
                "<sip:SmartphoneDany@198.51.100.99:5090;transport=udp>"
                if name == "Contact"
                else value,
            )
            for name, value in replay_headers
        ]
        replay_req = sip.parse_message(
            sip.build_request(
                "REGISTER",
                request_uri,
                replay_headers + [("Authorization", authorization)],
                b"",
            )
        )
        replay = await registrar.handle_register(
            replay_req,
            ("198.51.100.99", 5090),
            "UDP",
        )
        self.assertEqual(replay.status, 401)
        entries = registrar.roster_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].id, "SmartphoneDany")
        self.assertEqual(entries[0].sip_uri, "sip:SmartphoneDany@192.168.1.50:5062;transport=udp")
        self.assertTrue(entries[0].metadata["registered"])

    async def test_dahua_refresh_replay_rotates_nonce_with_stale_and_recovers(
        self,
    ) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("100", "Dahua VTO", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request_uri = "sip:192.168.1.10"
        source = ("192.0.2.85", 5060)
        base_headers = [
            ("Via", "SIP/2.0/UDP 192.0.2.85:5060;branch=z9hG4bKdahua;rport"),
            ("From", "<sip:100@VDP>;tag=dahua"),
            ("To", "<sip:100@VDP>"),
            ("Call-ID", "dahua-register"),
            ("CSeq", "1 REGISTER"),
            ("Contact", "<sip:100@192.0.2.85:5060>"),
            ("Expires", "60"),
            ("User-Agent", "Dahua UAC/3.0"),
        ]
        first = sip.parse_message(
            sip.build_request("REGISTER", request_uri, base_headers, b"")
        )
        challenge = await registrar.handle_register(first, source, "UDP")
        first_challenge = dict(challenge.headers)["WWW-Authenticate"]
        first_nonce = sip_auth.parse_digest_challenge(first_challenge)["nonce"]
        authorization = sip_auth.build_digest_authorization(
            challenge_header=first_challenge,
            username="100",
            password="secret",
            method="REGISTER",
            uri=request_uri,
        )
        authenticated = sip.parse_message(
            sip.build_request(
                "REGISTER",
                request_uri,
                [*base_headers, ("Authorization", authorization)],
                b"",
            )
        )
        self.assertEqual(
            (await registrar.handle_register(authenticated, source, "UDP")).status,
            200,
        )

        refresh_headers = [
            (name, "2 REGISTER" if name == "CSeq" else value)
            for name, value in base_headers
        ]
        replayed_refresh = sip.parse_message(
            sip.build_request(
                "REGISTER",
                request_uri,
                [*refresh_headers, ("Authorization", authorization)],
                b"",
            )
        )
        stale = await registrar.handle_register(replayed_refresh, source, "UDP")
        stale_challenge = dict(stale.headers)["WWW-Authenticate"]
        stale_params = sip_auth.parse_digest_challenge(stale_challenge)

        self.assertEqual(stale.status, 401)
        self.assertEqual(stale_params["stale"], "true")
        self.assertNotEqual(stale_params["nonce"], first_nonce)
        self.assertEqual(len(registrar.registered_contacts("100")), 1)

        refreshed_authorization = sip_auth.build_digest_authorization(
            challenge_header=stale_challenge,
            username="100",
            password="secret",
            method="REGISTER",
            uri=request_uri,
        )
        recovered = sip.parse_message(
            sip.build_request(
                "REGISTER",
                request_uri,
                [
                    *refresh_headers,
                    ("Authorization", refreshed_authorization),
                ],
                b"",
            )
        )
        self.assertEqual(
            (await registrar.handle_register(recovered, source, "UDP")).status,
            200,
        )
        registration = registrar.registered_contacts("100")[0]
        self.assertEqual(registration.cseq, 2)
        self.assertEqual(registration.user_agent, "Dahua UAC/3.0")
        roster = registrar.roster_entries()
        self.assertEqual(len(roster), 1)
        self.assertEqual(roster[0].metadata["sip_profile"], "dahua")
        self.assertEqual(
            roster[0].metadata["sip_contacts"][0]["sip_profile"],
            "dahua",
        )
        self.assertEqual(
            roster[0].metadata["sip_contacts"][0]["user_agent"],
            "Dahua UAC/3.0",
        )

    async def test_bad_register_password_does_not_claim_stale_nonce(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("100", "Dahua VTO", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request_uri = "sip:192.168.1.10"
        challenge_header = registrar._challenge("UDP:192.0.2.85")[1]
        bad_authorization = sip_auth.build_digest_authorization(
            challenge_header=challenge_header,
            username="100",
            password="wrong",
            method="REGISTER",
            uri=request_uri,
        )
        request = sip.parse_message(
            sip.build_request(
                "REGISTER",
                request_uri,
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.85:5060;branch=z9hG4bKbad;rport"),
                    ("From", "<sip:100@VDP>;tag=dahua"),
                    ("To", "<sip:100@VDP>"),
                    ("Call-ID", "dahua-bad-password"),
                    ("CSeq", "1 REGISTER"),
                    ("Contact", "<sip:100@192.0.2.85:5060>"),
                    ("Expires", "60"),
                    ("Authorization", bad_authorization),
                ],
                b"",
            )
        )

        result = await registrar.handle_register(
            request,
            ("192.0.2.85", 5060),
            "UDP",
        )

        self.assertEqual(result.status, 401)
        self.assertNotIn("stale=true", dict(result.headers)["WWW-Authenticate"])

    async def test_register_contact_is_pinned_to_authenticated_source_flow(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Pivot", "Pivot", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request_uri = "sip:Pivot@192.168.1.10"
        challenge = registrar._challenge()[1]
        authorization = sip_auth.build_digest_authorization(
            challenge_header=challenge,
            username="Pivot",
            password="secret",
            method="REGISTER",
            uri=request_uri,
        )
        request = sip.parse_message(
            sip.build_request(
                "REGISTER",
                request_uri,
                [
                    ("Via", "SIP/2.0/UDP 192.0.2.50:43000;branch=z9hG4bKpivot;rport"),
                    ("From", "<sip:Pivot@192.168.1.10>;tag=a"),
                    ("To", "<sip:Pivot@192.168.1.10>"),
                    ("Call-ID", "reg-pivot"),
                    ("CSeq", "1 REGISTER"),
                    (
                        "Contact",
                        "<sip:Pivot@127.0.0.1:22;transport=tcp;ob;line=abc>",
                    ),
                    ("Expires", "120"),
                    ("Authorization", authorization),
                ],
            )
        )

        result = await registrar.handle_register(
            request,
            ("192.0.2.50", 43000),
            "UDP",
        )

        self.assertEqual(result.status, 200)
        registration = registrar.registrations["Pivot"]
        self.assertEqual(
            registration.advertised_contact_uri,
            "sip:Pivot@127.0.0.1:22;transport=tcp;ob;line=abc",
        )
        self.assertEqual(
            registration.contact_uri,
            "sip:Pivot@192.0.2.50:43000;ob;line=abc;transport=udp",
        )
        self.assertEqual(
            registrar.roster_entries()[0].sip_uri,
            registration.contact_uri,
        )

    async def test_password_rotation_revokes_case_variant_registration(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("DeskPhone", "Desk", "old-secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        registrar.registrations["deskphone"] = sip_registrar.SipRegistration(
            username="deskphone",
            contact_uri="sip:deskphone@192.168.1.50:5062",
            source_host="192.168.1.50",
            source_port=5062,
            transport="UDP",
            expires_at=9999999999,
        )

        registrar.update_accounts(
            [sip_registrar.SipAccount("DeskPhone", "Desk", "new-secret")]
        )

        self.assertEqual(registrar.registrations, {})

    def test_account_title_case_update_retains_binding_without_offline_event(
        self,
    ) -> None:
        changes: list[tuple[str, bool]] = []
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("deskphone", "Desk", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
            on_registration_change=lambda username, registered: changes.append(
                (username, registered)
            ),
        )
        registrar.registrations["deskphone"] = sip_registrar.SipRegistration(
            username="deskphone",
            contact_uri="sip:deskphone@192.168.1.50:5062",
            source_host="192.168.1.50",
            source_port=5062,
            transport="UDP",
            expires_at=9999999999,
        )

        registrar.update_accounts(
            [sip_registrar.SipAccount("DeskPhone", "Desk", "secret")]
        )

        self.assertEqual(tuple(registrar.registrations), ("DeskPhone",))
        self.assertEqual(
            registrar.registrations["DeskPhone"].username,
            "DeskPhone",
        )
        self.assertEqual(changes, [])

    def test_account_removal_emits_one_offline_event(self) -> None:
        changes: list[tuple[str, bool]] = []
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("DeskPhone", "Desk", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
            on_registration_change=lambda username, registered: changes.append(
                (username, registered)
            ),
        )
        registrar.registrations["DeskPhone"] = sip_registrar.SipRegistration(
            username="DeskPhone",
            contact_uri="sip:DeskPhone@192.168.1.50:5062",
            source_host="192.168.1.50",
            source_port=5062,
            transport="UDP",
            expires_at=9999999999,
        )

        registrar.update_accounts([])

        self.assertEqual(registrar.registrations, {})
        self.assertEqual(changes, [("DeskPhone", False)])

    def test_expired_final_binding_emits_offline_event(self) -> None:
        changes: list[tuple[str, bool]] = []
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("DeskPhone", "Desk", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
            on_registration_change=lambda username, registered: changes.append(
                (username, registered)
            ),
        )
        registrar.registrations["DeskPhone"] = sip_registrar.SipRegistration(
            username="DeskPhone",
            contact_uri="sip:DeskPhone@192.168.1.50:5062",
            source_host="192.168.1.50",
            source_port=5062,
            transport="UDP",
            expires_at=0,
        )

        self.assertTrue(registrar.expire())

        self.assertEqual(registrar.registrations, {})
        self.assertEqual(changes, [("DeskPhone", False)])

    def test_next_expiration_returns_nearest_live_contact(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("DeskPhone", "Desk", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        registrar.registrations["DeskPhone"] = sip_registrar.SipRegistration(
            username="DeskPhone",
            contact_uri="sip:DeskPhone@192.168.1.50:5062",
            source_host="192.168.1.50",
            source_port=5062,
            transport="UDP",
            expires_at=9999999999,
        )
        registrar.registrations["DeskPhone#2"] = sip_registrar.SipRegistration(
            username="DeskPhone",
            contact_uri="sip:DeskPhone@192.168.1.51:5062",
            source_host="192.168.1.51",
            source_port=5062,
            transport="UDP",
            expires_at=9999999000,
        )

        self.assertEqual(registrar.next_expiration_at(), 9999999000)

    async def test_registration_identity_requires_exact_signaling_flow(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("DeskPhone", "Desk", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        registrar.registrations["DeskPhone"] = sip_registrar.SipRegistration(
            username="DeskPhone",
            contact_uri="sip:DeskPhone@192.168.1.50:5062;transport=tcp",
            source_host="192.168.1.50",
            source_port=5062,
            transport="TCP",
            expires_at=9999999999,
        )

        self.assertTrue(
            registrar.registration_matches_source(
                "deskphone", "192.168.1.50", 5062, "tcp"
            )
        )
        self.assertFalse(
            registrar.registration_matches_source(
                "DeskPhone", "192.168.1.50", 5099, "TCP"
            )
        )
        self.assertFalse(
            registrar.registration_matches_source(
                "DeskPhone", "192.168.1.99", 5062, "TCP"
            )
        )

    def test_digest_client_accepts_auth_int_only_challenge(self) -> None:
        authorization = sip_auth.build_digest_authorization(
            challenge_header='Digest realm="test", nonce="nonce", qop="auth-int"',
            username="desk",
            password="secret",
            method="REGISTER",
            uri="sip:pbx.example",
        )

        self.assertEqual(
            sip_auth.parse_digest_challenge(authorization)["qop"],
            "auth-int",
        )

    async def test_registrar_rejects_an_unadvertised_digest_algorithm_without_creating_a_binding(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Desk", "Desk", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        uri = "sip:192.168.1.10"
        headers = [
            ("Via", "SIP/2.0/UDP 192.0.2.50:5062;branch=z9hG4bKsha;rport"),
            ("From", "<sip:Desk@192.168.1.10>;tag=a"),
            ("To", "<sip:Desk@192.168.1.10>"),
            ("Call-ID", "sha-register"),
            ("CSeq", "1 REGISTER"),
            ("Contact", "<sip:Desk@192.0.2.50:5062>"),
        ]
        unsigned = sip.parse_message(sip.build_request("REGISTER", uri, headers))
        challenge_result = await registrar.handle_register(unsigned, ("192.0.2.50", 5062), "UDP")
        self.assertEqual(challenge_result.status, 401)
        challenge = next(value for name, value in challenge_result.headers if name.lower() == "www-authenticate")
        self.assertEqual(sip_auth.parse_digest_challenge(challenge)["algorithm"], "MD5")

        async def authenticate(challenge_header):
            authorization = sip_auth.build_digest_authorization(
                challenge_header=challenge_header, username="Desk", password="secret",
                method="REGISTER", uri=uri,
            )
            request = sip.parse_message(sip.build_request("REGISTER", uri,
                [*headers, ("Authorization", authorization)]))
            return await registrar.handle_register(request, ("192.0.2.50", 5062), "UDP")

        rejected = await authenticate(challenge.replace("algorithm=MD5", "algorithm=SHA-256"))
        self.assertEqual(rejected.status, 401)
        self.assertFalse(registrar.registrations)
        accepted = await authenticate(challenge)
        self.assertEqual(accepted.status, 200)
        self.assertEqual(len(registrar.registered_contacts("Desk")), 1)

    async def test_stale_unregister_does_not_remove_active_binding(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Zoiper", "Zoiper", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        registrar.registrations["Zoiper"] = sip_registrar.SipRegistration(
            username="Zoiper",
            contact_uri="sip:Zoiper@192.168.1.50:5062;transport=tcp",
            source_host="192.168.1.50",
            source_port=5062,
            transport="TCP",
            expires_at=9999999999,
        )
        challenge = registrar._challenge()[1]
        authorization = sip_auth.build_digest_authorization(
            challenge_header=challenge,
            username="Zoiper",
            password="secret",
            method="REGISTER",
            uri="sip:192.168.1.10;transport=tcp",
        )
        stale = sip.parse_message(
            sip.build_request(
                "REGISTER",
                "sip:192.168.1.10;transport=tcp",
                [
                    ("Via", "SIP/2.0/TCP 192.168.1.50:5062;branch=z9hG4bKreg;rport"),
                    ("From", "<sip:Zoiper@192.168.1.10>;tag=a"),
                    ("To", "<sip:Zoiper@192.168.1.10>"),
                    ("Call-ID", "reg-stale"),
                    ("CSeq", "2 REGISTER"),
                    ("Contact", "<sip:Zoiper@192.168.1.50:5060;transport=tcp>;expires=0"),
                    ("Authorization", authorization),
                ],
                b"",
            )
        )
        self.assertEqual((await registrar.handle_register(stale, ("192.168.1.50", 5062), "TCP")).status, 200)

        entries = registrar.registered_roster_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].sip_uri, "sip:Zoiper@192.168.1.50:5062;transport=tcp")

    async def test_registered_softphone_roster_entry_carries_group_membership(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[
                sip_registrar.SipAccount(
                    "Zoiper",
                    "Zoiper",
                    "secret",
                    conference_group="CG Casa",
                    conference_ring=True,
                    ring_group="RG Casa",
                )
            ],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        registrar.registrations["Zoiper"] = sip_registrar.SipRegistration(
            username="Zoiper",
            contact_uri="sip:Zoiper@192.168.1.50:5062;transport=udp",
            source_host="192.168.1.50",
            source_port=5062,
            transport="UDP",
            expires_at=9999999999,
        )

        entries = registrar.registered_roster_entries()

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].metadata["conference_group"], "CG Casa")
        self.assertTrue(entries[0].metadata["conference_ring"])
        self.assertEqual(entries[0].metadata["ring_group"], "RG Casa")

    async def test_register_with_active_and_expired_contacts_keeps_active_binding(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Zoiper", "Zoiper", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request_uri = "sip:192.168.1.10;transport=tcp"
        challenge = registrar._challenge()[1]
        authorization = sip_auth.build_digest_authorization(
            challenge_header=challenge,
            username="Zoiper",
            password="secret",
            method="REGISTER",
            uri=request_uri,
        )
        request = sip.parse_message(
            sip.build_request(
                "REGISTER",
                request_uri,
                [
                    ("Via", "SIP/2.0/TCP 192.168.1.50:5062;branch=z9hG4bKreg;rport"),
                    ("From", "<sip:Zoiper@192.168.1.10>;tag=a"),
                    ("To", "<sip:Zoiper@192.168.1.10>"),
                    ("Call-ID", "reg-multi"),
                    ("CSeq", "3 REGISTER"),
                    ("Contact", "<sip:Zoiper@192.168.1.50:5060;transport=tcp>;expires=0"),
                    ("Contact", "<sip:Zoiper@192.168.1.50:5062;transport=tcp>"),
                    ("Expires", "120"),
                    ("Authorization", authorization),
                ],
                b"",
            )
        )

        result = await registrar.handle_register(request, ("192.168.1.50", 5062), "TCP")

        self.assertEqual(result.status, 200)
        entries = registrar.registered_roster_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].sip_uri, "sip:Zoiper@192.168.1.50:5062;transport=tcp")

    def test_sip_account_does_not_publish_as_phonebook_contact_when_not_registered(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Zoiper", "Zoiper", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )

        self.assertEqual(registrar.roster_entries(), [])
        self.assertEqual(registrar.registered_roster_entries(), [])

    def test_registered_softphone_entry_is_sip_uri_contact(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Zoiper", "Zoiper", "secret", extension="201")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        registrar.registrations["Zoiper"] = sip_registrar.SipRegistration(
            username="Zoiper",
            contact_uri="sip:Zoiper@192.168.1.50:5062;transport=tcp",
            source_host="192.168.1.50",
            source_port=5062,
            transport="TCP",
            expires_at=9999999999,
        )

        entries = registrar.registered_roster_entries()

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].id, "Zoiper")
        self.assertEqual(entries[0].sip_uri, "sip:Zoiper@192.168.1.50:5062;transport=tcp")
        self.assertEqual(entries[0].extension, "201")
        self.assertTrue(entries[0].metadata["registered"])
        self.assertNotIn("softphone", entries[0].metadata)
        by_name = router.resolve_ha_router("Zoiper", entries, trunk_ready=False)
        by_extension = router.resolve_ha_router("201", entries, trunk_ready=False)
        self.assertEqual(by_name.action, router.RouteAction.FORWARD)
        self.assertEqual(by_extension.action, router.RouteAction.FORWARD)
        self.assertEqual(by_extension.target, "Zoiper")
        self.assertEqual(by_extension.sip_uri, "sip:Zoiper@192.168.1.50:5062;transport=tcp")

    def test_account_without_registration_is_not_a_callable_roster_entry(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Zoiper", "Zoiper", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )

        entries = registrar.registered_roster_entries()
        decision = router.resolve_ha_router("Zoiper", entries, trunk_ready=False)

        self.assertEqual(entries, [])
        self.assertEqual(decision.action, router.RouteAction.REJECT)
        self.assertEqual(route_refusal_response(decision).status, 404)
        self.assertEqual(decision.reason, router.RouteReason.ROUTE_NOT_FOUND)

    def test_sip_uri_parser_accepts_name_addr_with_header_params(self) -> None:
        parsed = sip.parse_sip_uri("<sip:Zoiper@192.168.1.10:41171;transport=udp>;tag=7bc04a5b")

        self.assertEqual(parsed.user, "Zoiper")
        self.assertEqual(parsed.host, "192.168.1.10")
        self.assertEqual(parsed.port, 41171)
        self.assertEqual(dict(parsed.params)["transport"], "udp")

    async def test_register_accepts_host_only_request_uri_from_baresip(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("SmartphoneDany", "Smartphone Dany", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request_uri = "sip:192.168.1.10;transport=tcp"
        base_headers = [
            ("Via", "SIP/2.0/TCP 192.168.1.50:49258;branch=z9hG4bKreg;rport"),
            ("From", '"Smartphone Dany" <sip:SmartphoneDany@192.168.1.10>;tag=a'),
            ("To", "<sip:SmartphoneDany@192.168.1.10>"),
            ("Call-ID", "reg-host-only"),
            ("CSeq", "1 REGISTER"),
            ("Contact", "<sip:SmartphoneDany@192.168.1.50:49258;transport=tcp>"),
            ("Expires", "120"),
        ]
        challenge_req = sip.parse_message(sip.build_request("REGISTER", request_uri, base_headers, b""))
        challenge = await registrar.handle_register(challenge_req, ("192.168.1.50", 49258), "TCP")
        self.assertEqual(challenge.status, 401)
        authorization = sip_auth.build_digest_authorization(
            challenge_header=dict(challenge.headers)["WWW-Authenticate"],
            username="SmartphoneDany",
            password="secret",
            method="REGISTER",
            uri=request_uri,
        )
        ok_req = sip.parse_message(
            sip.build_request("REGISTER", request_uri, base_headers + [("Authorization", authorization)], b"")
        )
        ok = await registrar.handle_register(ok_req, ("192.168.1.50", 49258), "TCP")
        self.assertEqual(ok.status, 200)
        self.assertEqual(
            registrar.roster_entries()[0].sip_uri,
            "sip:SmartphoneDany@192.168.1.50:49258;transport=tcp",
        )

    async def test_outbound_instance_rebinds_one_logical_tcp_flow(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        instance = "urn:uuid:12345678-1234-5678-1234-567812345678"

        first = self._authorized_register(
            registrar,
            username="Phone",
            password="secret",
            call_id="outbound-flow",
            cseq=1,
            contacts=[
                f'<sip:Phone@192.0.2.50:40000;transport=tcp>;expires=120;'
                f'+sip.instance="<{instance}>";reg-id=1'
            ],
            host="192.0.2.50",
            port=40000,
            transport="TCP",
            supported="outbound",
        )
        first_result = await registrar.handle_register(
            first,
            ("192.0.2.50", 40000),
            "TCP",
        )
        second = self._authorized_register(
            registrar,
            username="Phone",
            password="secret",
            call_id="outbound-flow",
            cseq=2,
            contacts=[
                f'<sip:Phone@192.0.2.50:41000;transport=tcp>;expires=120;'
                f'+sip.instance="<{instance}>";reg-id=1'
            ],
            host="192.0.2.50",
            port=41000,
            transport="TCP",
            supported="outbound",
        )
        second_result = await registrar.handle_register(
            second,
            ("192.0.2.50", 41000),
            "TCP",
        )

        self.assertEqual((first_result.status, second_result.status), (200, 200))
        self.assertEqual(dict(second_result.headers)["Require"], "outbound")
        self.assertEqual(dict(second_result.headers)["Flow-Timer"], "25")
        contacts = registrar.registered_contacts("Phone")
        self.assertEqual(len(contacts), 1)
        self.assertEqual(contacts[0].source_port, 41000)
        self.assertTrue(contacts[0].outbound)
        self.assertEqual(contacts[0].instance_id, instance)

    async def test_outbound_capability_does_not_require_flow_parameters(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request = self._authorized_register(
            registrar,
            username="Phone",
            password="secret",
            call_id="outbound-capability",
            cseq=1,
            contacts=["<sip:Phone@192.0.2.50:40000;transport=tcp>;expires=120"],
            host="192.0.2.50",
            port=40000,
            transport="TCP",
            supported="outbound",
        )

        result = await registrar.handle_register(
            request,
            ("192.0.2.50", 40000),
            "TCP",
        )

        self.assertEqual(result.status, 200)
        registration = registrar.registered_contacts("Phone")[0]
        self.assertFalse(registration.outbound)
        self.assertNotIn("Require", dict(result.headers))

    async def test_outbound_supported_instance_without_reg_id_is_ordinary_contact(
        self,
    ) -> None:
        for transport in ("UDP", "TCP"):
            with self.subTest(transport=transport):
                # Linphone advertises Supported: outbound and sends +sip.instance for
                # GRUU without reg-id. RFC 5626 treats that as a non-outbound binding.
                registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
                    enabled=True,
                    accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
                    local_ip="192.168.1.10",
                    local_sip_port=5060,
                )
                instance = "urn:uuid:12345678-1234-5678-1234-567812345678"
                request = self._authorized_register(
                    registrar,
                    username="Phone",
                    password="secret",
                    call_id="linphone-gruu",
                    cseq=1,
                    contacts=[
                        f'<sip:Phone@192.0.2.50:40000;transport={transport.lower()}>;expires=600;'
                        f'+sip.instance="<{instance}>"'
                    ],
                    host="192.0.2.50",
                    port=40000,
                    transport=transport,
                    supported="outbound",
                )

                result = await registrar.handle_register(
                    request,
                    ("192.0.2.50", 40000),
                    transport,
                )

                self.assertEqual(result.status, 200)
                registration = registrar.registered_contacts("Phone")[0]
                self.assertFalse(registration.outbound)
                self.assertNotIn("Require", dict(result.headers))

    async def test_outbound_reg_id_without_instance_is_rejected(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request = self._authorized_register(
            registrar,
            username="Phone",
            password="secret",
            call_id="reg-id-only",
            cseq=1,
            contacts=["<sip:Phone@192.0.2.50:40000;transport=tcp>;expires=120;reg-id=1"],
            host="192.0.2.50",
            port=40000,
            transport="TCP",
            supported="outbound",
        )

        result = await registrar.handle_register(
            request,
            ("192.0.2.50", 40000),
            "TCP",
        )

        self.assertEqual(result.status, 400)
        self.assertEqual(tuple(registrar.registered_contacts("Phone")), ())

    async def test_outbound_capability_without_reg_id_preserves_gruu(self) -> None:
        for transport in ("UDP", "TCP"):
            with self.subTest(transport=transport):
                registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
                    enabled=True,
                    accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
                    local_ip="192.168.1.10",
                    local_sip_port=5060,
                )
                instance = "urn:uuid:12345678-1234-5678-1234-567812345678"
                request = self._authorized_register(
                    registrar,
                    username="Phone",
                    password="secret",
                    call_id="linphone-gruu-outbound-capability",
                    cseq=1,
                    contacts=[
                        f'<sip:Phone@192.0.2.50:40000;transport={transport.lower()}>;expires=600;'
                        f'+sip.instance="<{instance}>"'
                    ],
                    host="192.0.2.50",
                    port=40000,
                    transport=transport,
                    supported="outbound, gruu",
                )
                result = await registrar.handle_register(
                    request, ("192.0.2.50", 40000), transport
                )
                self.assertEqual(result.status, 200)
                binding = registrar.registered_contacts("Phone")[0]
                self.assertFalse(binding.outbound)
                self.assertEqual(binding.instance_id, instance)
                self.assertNotIn("Require", dict(result.headers))
                self.assertNotIn("Flow-Timer", dict(result.headers))
                self.assertIn(';pub-gruu="', dict(result.headers)["Contact"])
                self.assertEqual(
                    registrar.resolve_gruu(sip.parse_sip_uri(binding.public_gruu)),
                    (binding,),
                )

    async def test_invalid_outbound_reg_id_with_instance_remains_rejected(self) -> None:
        for reg_id in ("0", "-1", "2147483648", "invalid", "1.0"):
            with self.subTest(reg_id=reg_id):
                registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
                    enabled=True,
                    accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
                    local_ip="192.168.1.10",
                    local_sip_port=5060,
                )
                request = self._authorized_register(
                    registrar,
                    username="Phone",
                    password="secret",
                    call_id="invalid-outbound-reg-id",
                    cseq=1,
                    contacts=[
                        '<sip:Phone@192.0.2.50:40000>;expires=120;'
                        '+sip.instance="<urn:uuid:12345678-1234-5678-1234-567812345678>"'
                        f';reg-id={reg_id}'
                    ],
                    host="192.0.2.50",
                    port=40000,
                    transport="UDP",
                    supported="outbound",
                )
                result = await registrar.handle_register(
                    request, ("192.0.2.50", 40000), "UDP"
                )
                self.assertEqual(result.status, 400)
                self.assertEqual(tuple(registrar.registered_contacts("Phone")), ())

    async def test_instance_parameter_without_outbound_remains_an_ordinary_contact(
        self,
    ) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        request = self._authorized_register(
            registrar,
            username="Phone",
            password="secret",
            call_id="gruu-instance",
            cseq=1,
            contacts=[
                '<sip:Phone@192.0.2.50:40000>;expires=120;'
                '+sip.instance="<urn:uuid:12345678-1234-5678-1234-567812345678>"'
            ],
            host="192.0.2.50",
            port=40000,
            transport="UDP",
        )

        result = await registrar.handle_register(
            request,
            ("192.0.2.50", 40000),
            "UDP",
        )

        self.assertEqual(result.status, 200)
        contact = registrar.registered_contacts("Phone")[0]
        self.assertFalse(contact.outbound)
        self.assertEqual(contact.instance_id, "")

    async def test_multiple_contacts_are_independent_and_all_returned(self) -> None:
        changes: list[tuple[str, bool]] = []
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Multi", "Multi", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
            on_registration_change=lambda username, registered: changes.append(
                (username, registered)
            ),
        )
        first = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="device-a",
            cseq=1,
            contacts=["<sip:Multi@192.0.2.51:5062>;q=0.2"],
            host="192.0.2.51",
        )
        second = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="device-b",
            cseq=1,
            contacts=["<sip:Multi@192.0.2.52:5064>;q=0.9"],
            host="192.0.2.52",
            port=5064,
        )

        self.assertEqual(
            (await registrar.handle_register(first, ("192.0.2.51", 5062), "UDP")).status,
            200,
        )
        result = await registrar.handle_register(
            second, ("192.0.2.52", 5064), "UDP"
        )

        self.assertEqual(result.status, 200)
        self.assertEqual(len(registrar.registered_contacts("Multi")), 2)
        self.assertEqual(
            len([value for name, value in result.headers if name == "Contact"]),
            2,
        )
        roster = registrar.registered_roster_entries()
        self.assertEqual(len(roster), 1)
        self.assertEqual(len(roster[0].metadata["sip_contacts"]), 2)
        self.assertEqual(roster[0].sip_uri, "sip:Multi@192.0.2.52:5064")
        self.assertTrue(
            registrar.registration_matches_source(
                "Multi", "192.0.2.51", 5062, "UDP"
            )
        )
        self.assertTrue(
            registrar.registration_matches_source(
                "Multi", "192.0.2.52", 5064, "UDP"
            )
        )
        self.assertEqual(changes, [("Multi", True)])

    async def test_unregister_one_contact_preserves_other_and_presence(self) -> None:
        changes: list[tuple[str, bool]] = []
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Multi", "Multi", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
            on_registration_change=lambda username, registered: changes.append(
                (username, registered)
            ),
        )
        for suffix in ("a", "b"):
            port = 5061 + ord(suffix) - ord("a")
            request = self._authorized_register(
                registrar,
                username="Multi",
                password="secret",
                call_id=f"device-{suffix}",
                cseq=1,
                contacts=[f"<sip:Multi@192.0.2.50:{port}>"],
                port=port,
            )
            await registrar.handle_register(request, ("192.0.2.50", port), "UDP")

        unregister = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="device-a",
            cseq=2,
            contacts=["<sip:Multi@192.0.2.50:5061>;expires=0"],
            port=5061,
        )
        result = await registrar.handle_register(
            unregister, ("192.0.2.50", 5061), "UDP"
        )

        self.assertEqual(result.status, 200)
        self.assertEqual(len(registrar.registered_contacts("Multi")), 1)
        self.assertEqual(changes, [("Multi", True)])

    async def test_register_query_and_wildcard_use_complete_binding_set(self) -> None:
        changes: list[tuple[str, bool]] = []
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Multi", "Multi", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
            on_registration_change=lambda username, registered: changes.append(
                (username, registered)
            ),
        )
        create = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="device-a",
            cseq=1,
            contacts=["<sip:Multi@192.0.2.50:5062>"],
        )
        await registrar.handle_register(create, ("192.0.2.50", 5062), "UDP")
        query = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="query",
            cseq=1,
            contacts=[],
            expires=None,
        )

        query_result = await registrar.handle_register(
            query, ("192.0.2.50", 5062), "UDP"
        )
        self.assertEqual(query_result.status, 200)
        self.assertEqual(
            len([1 for name, _value in query_result.headers if name == "Contact"]),
            1,
        )

        invalid_wildcard = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="wild-invalid",
            cseq=1,
            contacts=["*"],
            expires=120,
        )
        self.assertEqual(
            (
                await registrar.handle_register(
                    invalid_wildcard, ("192.0.2.50", 5062), "UDP"
                )
            ).status,
            400,
        )
        wildcard = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="wild",
            cseq=1,
            contacts=["*"],
            expires=0,
        )
        wildcard_result = await registrar.handle_register(
            wildcard, ("192.0.2.50", 5062), "UDP"
        )
        self.assertEqual(wildcard_result.status, 200)
        self.assertEqual(wildcard_result.headers, ())
        self.assertEqual(changes, [("Multi", True), ("Multi", False)])

    async def test_lower_cseq_and_invalid_batch_do_not_mutate_bindings(self) -> None:
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(),
            enabled=True,
            accounts=[sip_registrar.SipAccount("Multi", "Multi", "secret")],
            local_ip="192.168.1.10",
            local_sip_port=5060,
        )
        create = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="device-a",
            cseq=10,
            contacts=["<sip:Multi@192.0.2.50:5062>"],
        )
        await registrar.handle_register(create, ("192.0.2.50", 5062), "UDP")
        before = [binding.snapshot() for binding in registrar.registrations.values()]
        stale = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="device-a",
            cseq=9,
            contacts=["<sip:Multi@192.0.2.50:5062>"],
        )
        stale_result = await registrar.handle_register(
            stale, ("192.0.2.50", 5062), "UDP"
        )
        self.assertEqual(stale_result.status, 500)
        self.assertEqual(
            [binding.snapshot() for binding in registrar.registrations.values()],
            before,
        )

        invalid_batch = self._authorized_register(
            registrar,
            username="Multi",
            password="secret",
            call_id="device-b",
            cseq=1,
            contacts=[
                "<sip:Multi@192.0.2.50:5064>",
                "https://example.invalid/contact",
            ],
        )
        invalid_result = await registrar.handle_register(
            invalid_batch, ("192.0.2.50", 5064), "UDP"
        )
        self.assertEqual(invalid_result.status, 400)
        self.assertEqual(
            [binding.snapshot() for binding in registrar.registrations.values()],
            before,
        )

    async def test_gruu_targets_instance_and_preserves_temporary_tokens_until_expiry(self):
        registrar = sip_registrar.SipRegistrar(policy=configured_registrar_policy(), enabled=True,
            accounts=[sip_registrar.SipAccount("Phone", "Phone", "secret")],
            local_ip="192.168.1.10", local_sip_port=5060)
        instances = ("urn:uuid:12345678-1234-5678-1234-567812345678",
                     "urn:uuid:87654321-4321-8765-4321-876543218765")
        old_temporary = ""
        for cseq, instance, port in ((1, instances[0], 40000), (2, instances[0], 40000), (1, instances[1], 40001)):
            request = self._authorized_register(registrar, username="Phone", password="secret",
                call_id=f"gruu-{instance}", cseq=cseq,
                contacts=[f'<sip:Phone@192.0.2.50:{port}>;expires=120;+sip.instance="<{instance}>"'],
                host="192.0.2.50", port=port, transport="UDP", supported="gruu")
            response = await registrar.handle_register(request, ("192.0.2.50", port), "UDP")
            self.assertEqual(response.status, 200)
            binding = next(item for item in registrar.registered_contacts("Phone") if item.instance_id == instance)
            self.assertIn(";gr=", binding.public_gruu)
            self.assertIn(';pub-gruu="', dict(response.headers)["Contact"])
            self.assertEqual(registrar.resolve_gruu(sip.parse_sip_uri(binding.public_gruu)), (binding,))
            target = sip.parse_sip_uri(binding.public_gruu)
            self.assertEqual(registrar.local_gruu_target(target), sip.parse_sip_uri(binding.contact_uri))
            from dataclasses import replace
            self.assertIsNone(registrar.local_gruu_target(replace(target, host="other.example.test")))
            self.assertIsNone(registrar.local_gruu_target(replace(target, port=5070)))
            self.assertEqual(registrar.resolve_gruu(sip.parse_sip_uri(binding.temporary_gruu)), (binding,))
            if cseq == 1 and instance == instances[0]:
                old_temporary = binding.temporary_gruu
            if cseq == 2:
                self.assertNotEqual(old_temporary, binding.temporary_gruu)
                self.assertEqual(registrar.resolve_gruu(sip.parse_sip_uri(old_temporary)), (binding,))
        self.assertEqual(len(registrar.registered_contacts("Phone")), 2)
        addressed = registrar.resolve_gruu(sip.parse_sip_uri(old_temporary))
        self.assertEqual(len(addressed), 1)
        self.assertEqual(addressed[0].instance_id, instances[0])
        from unittest.mock import patch
        for value in (old_temporary, addressed[0].public_gruu):
            with patch.object(registrar, "expire", wraps=registrar.expire) as expire:
                row, = registrar.registered_roster_entries(instance_uri=sip.parse_sip_uri(value))
                expire.assert_called_once_with()
                self.assertEqual([item["uri"] for item in row.metadata["sip_contacts"]], [addressed[0].contact_uri])
        addressed[0].expires_at = 0
        self.assertEqual(registrar.resolve_gruu(sip.parse_sip_uri(old_temporary)), ())
        self.assertEqual(len(registrar.registered_contacts("Phone")), 1)
