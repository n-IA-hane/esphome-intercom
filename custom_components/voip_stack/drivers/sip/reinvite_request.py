# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Finish an in-dialog INVITE on the transport already owned by its dialog."""

from collections.abc import Mapping
from dataclasses import replace

from ...core import sdp, sip
from ...core.sip_auth import SipDigestCredentials, build_digest_authorization
from ...core.sip_dialog import DialogRequest
from ...core.sip_invite_size import InviteSizePolicy, choose_invite_transport, fit_invite


def finalize_reinvite(
    request: DialogRequest, offer: str, version: int, *, previous: str,
    session_id: int, base_version: int, udp_policy: InviteSizePolicy | None,
    credentials: SipDigestCredentials, challenges: Mapping[str, tuple[str, int]],
) -> tuple[DialogRequest, str, int]:
    if not challenges and (udp_policy is None or len(request.raw) < udp_policy.compact_at):
        return request, offer, version
    message = sip.parse_message(request.raw)

    def serialize(body: bytes) -> bytes:
        headers = list(message.headers)
        for key, (challenge, nonce_count) in challenges.items():
            value = build_digest_authorization(
                challenge_header=challenge, username=credentials.username,
                auth_username=credentials.auth_username, password=credentials.password,
                method="INVITE", uri=message.uri, nonce_count=nonce_count, body=body,
            )
            headers.append((key, value))
        return sip.build_request("INVITE", message.uri, headers, body)

    body = offer.encode()
    raw = serialize(body) if challenges else request.raw
    if udp_policy is None:
        return replace(request, raw=raw), offer, version

    def rebuild(body: bytes) -> tuple[bytes, bytes]:
        nonlocal version
        description, version = sdp.version_local_description(previous, body, session_id, base_version)
        body = description.encode()
        return serialize(body), body

    final = fit_invite(raw, body, policy=udp_policy, rebuild=rebuild)
    choose_invite_transport(final.request, policy=udp_policy, transport="UDP", flow_bound=True)
    return replace(request, raw=final.request), final.body.decode(), version
