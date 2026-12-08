"""Standards-based SIP Digest authentication tests."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "sip_auth_under_test",
    ROOT / "custom_components/voip_stack/core/sip_auth.py",
)
assert SPEC is not None and SPEC.loader is not None
sip_auth = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = sip_auth
SPEC.loader.exec_module(sip_auth)
build_digest_authorization = sip_auth.build_digest_authorization
parse_digest_challenge = sip_auth.parse_digest_challenge
select_digest_challenge = sip_auth.select_digest_challenge
DigestChallengeTracker = sip_auth.DigestChallengeTracker


def _hash(value: str | bytes, algorithm: str) -> str:
    data = value.encode() if isinstance(value, str) else value
    return hashlib.new(algorithm, data, usedforsecurity=False).hexdigest()


@pytest.mark.parametrize(
    ("token", "hash_name"),
    (("SHA-256", "sha256"), ("SHA-512-256", "sha512_256")),
)
def test_modern_digest_algorithms(token: str, hash_name: str) -> None:
    header = build_digest_authorization(
        challenge_header=(
            f'Digest realm="pbx", nonce="nonce", algorithm={token}, qop="auth"'
        ),
        username="alice",
        password="secret",
        method="REGISTER",
        uri="sip:pbx.local",
        nonce_count=1,
        cnonce="client",
    )
    params = parse_digest_challenge(header)
    ha1 = _hash("alice:pbx:secret", hash_name)
    ha2 = _hash("REGISTER:sip:pbx.local", hash_name)
    expected = _hash(f"{ha1}:nonce:00000001:client:auth:{ha2}", hash_name)

    assert params["algorithm"] == token
    assert params["response"] == expected


def test_auth_int_and_session_algorithm_hash_the_entity() -> None:
    header = build_digest_authorization(
        challenge_header=(
            'Digest realm="pbx", nonce="nonce", algorithm=SHA-256-SESS, '
            'qop="auth-int"'
        ),
        username="alice",
        password="secret",
        method="INVITE",
        uri="sip:bob@pbx.local",
        nonce_count=2,
        cnonce="client",
        body="v=0\r\n",
    )
    params = parse_digest_challenge(header)
    initial = _hash("alice:pbx:secret", "sha256")
    ha1 = _hash(f"{initial}:nonce:client", "sha256")
    entity = _hash("v=0\r\n", "sha256")
    ha2 = _hash(f"INVITE:sip:bob@pbx.local:{entity}", "sha256")
    expected = _hash(
        f"{ha1}:nonce:00000002:client:auth-int:{ha2}",
        "sha256",
    )

    assert params["algorithm"] == "SHA-256-SESS"
    assert params["qop"] == "auth-int"
    assert params["response"] == expected


@pytest.mark.parametrize(("method", "status"), [("REGISTER", 401), ("INVITE", 407)])
def test_legacy_provider_challenge_is_distinct_from_the_registrars_auth_challenge(method, status):
    uri = "sip:pbx.example.test" if method == "REGISTER" else "sip:desk@pbx.example.test"
    challenge = 'Digest realm="pbx", nonce="test-nonce", algorithm=MD5'
    challenge_name = "WWW-Authenticate" if status == 401 else "Proxy-Authenticate"
    response = SimpleNamespace(
        status_code=status, header_values=lambda key: [challenge] if key == challenge_name else []
    )
    name, _, value = DigestChallengeTracker().authorize(
        response, username="alice", password="fixture-only", method=method, uri=uri
    )
    assert name == ("Authorization" if status == 401 else "Proxy-Authorization")
    fields = parse_digest_challenge(value)
    assert {"qop", "cnonce", "nc"}.isdisjoint(fields)
    ha1 = _hash("alice:pbx:fixture-only", "md5")
    ha2 = _hash(f"{method}:{uri}", "md5")
    assert fields["response"] == _hash(f"{ha1}:test-nonce:{ha2}", "md5")
    with pytest.raises(ValueError):
        sip_auth.verify_digest_authorization(
            authorization_header=value, username="alice", password="fixture-only", method=method,
            uri=uri, realm="pbx", nonce="test-nonce", offered_qops=frozenset({"auth"}),
        )


def test_unknown_digest_algorithm_fails_explicitly() -> None:
    with pytest.raises(ValueError, match="unsupported SIP digest algorithm"):
        build_digest_authorization(
            challenge_header='Digest realm="pbx", nonce="n", algorithm=SHA-1',
            username="alice",
            password="secret",
            method="REGISTER",
            uri="sip:pbx.local",
        )


def test_strongest_compatible_digest_challenge_wins_independent_of_order() -> None:
    challenges = [
        'Digest realm="pbx", nonce="md5", algorithm=MD5, qop="auth"',
        'Digest realm="other", nonce="other", algorithm=SHA-512-256, qop="auth"',
        'Digest realm="pbx", nonce="sha", algorithm=SHA-256, qop="auth"',
        'Digest realm="pbx", nonce="bad", algorithm=SHA-1, qop="auth"',
    ]

    selected = select_digest_challenge(challenges, realm="pbx")

    assert parse_digest_challenge(selected)["nonce"] == "sha"


def test_digest_authorization_echoes_opaque() -> None:
    authorization = build_digest_authorization(
        challenge_header=(
            'Digest realm="pbx", nonce="nonce", algorithm=SHA-256, '
            'qop="auth", opaque="routing-token"'
        ),
        username="alice",
        password="secret",
        method="REGISTER",
        uri="sip:pbx.local",
    )

    assert parse_digest_challenge(authorization)["opaque"] == "routing-token"


def test_digest_retry_requires_one_fresh_stale_challenge() -> None:
    tracker = DigestChallengeTracker()
    first = 'Digest realm="pbx", nonce="one", algorithm=SHA-256, qop="auth"'
    stale = (
        'Digest realm="pbx", nonce="two", algorithm=SHA-256, '
        'qop="auth", stale=true'
    )

    assert tracker.claim("Authorization", [first]) == first
    with pytest.raises(ValueError, match="credentials were rejected"):
        tracker.claim("Authorization", [first])

    tracker = DigestChallengeTracker()
    tracker.claim("Authorization", [first])
    assert tracker.claim("Authorization", [stale]) == stale
    with pytest.raises(ValueError, match="credentials were rejected"):
        tracker.claim("Authorization", [stale])


@pytest.mark.parametrize(
    ("status", "challenge_name", "authorization_name"),
    (
        (401, "WWW-Authenticate", "Authorization"),
        (407, "Proxy-Authenticate", "Proxy-Authorization"),
    ),
)
def test_digest_tracker_authorizes_challenge_response(
    status: int,
    challenge_name: str,
    authorization_name: str,
) -> None:
    challenge = (
        'Digest realm="pbx", nonce="one", algorithm=SHA-256, qop="auth"'
    )
    response = SimpleNamespace(
        status_code=status,
        header_values=lambda name: [challenge] if name == challenge_name else [],
    )

    header, selected_challenge, value = DigestChallengeTracker().authorize(
        response,
        username="alice",
        password="secret",
        method="REGISTER",
        uri="sip:pbx.local",
        nonce_count=3,
    )

    assert header == authorization_name
    params = parse_digest_challenge(value)
    assert params["username"] == "alice"
    assert params["nc"] == "00000003"
    assert selected_challenge.endswith('qop="auth"')
