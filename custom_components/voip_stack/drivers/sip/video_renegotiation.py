# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Driver-level preparation of optional video offers on permanent SIP legs."""

import asyncio

from ...core.sip_transaction import reinvite_retry_delay

async def prepare_client_video_reinvite(client, *, port: int, formats: tuple, direction: str,
                                   direction_only: bool, media_sockets=None):
    if not client.video_receive_allowed:
        direction = "sendonly" if direction in {"sendonly", "sendrecv"} else "inactive"
    options = {"media_sockets": media_sockets} if media_sockets and getattr(client, "media_endpoints", None) else {}
    candidate = await client.async_prepare_video_reinvite(
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
        **options,
    )
    if candidate is not None or int(getattr(client, "last_sip_status_code", 0)) != 491:
        return candidate
    await asyncio.sleep(reinvite_retry_delay(owns_call_id=True))
    return await client.async_prepare_video_reinvite(
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
        **options,
    )


async def prepare_endpoint_video_reinvite(
    manager,
    call_id: str,
    *,
    port: int,
    formats: tuple,
    direction: str,
    direction_only: bool,
):
    prepared = await manager.async_prepare_video_reinvite(
        call_id,
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
    )
    status, _reason = manager.video_reinvite_result(call_id)
    if prepared is not None or status != 491:
        return prepared
    await asyncio.sleep(reinvite_retry_delay(owns_call_id=False))
    return await manager.async_prepare_video_reinvite(
        call_id,
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
    )


async def video_answer_endpoints(client, stream):
    """Reuse exact mappings or discover the bound RTP/RTCP sockets together."""
    if not client.media_endpoints:
        return None
    sockets = {"video": stream.rtp_socket, "video_rtcp": stream.rtcp_socket}
    def matches(endpoints):
        return all(kind in endpoints and endpoints[kind].local_port == sock.getsockname()[1]
            for kind, sock in sockets.items())
    if matches(client.media_endpoints):
        return dict(client.media_endpoints)
    if client.discover_media_sockets is None:
        raise ValueError("No media mapping for the new video sockets")
    discovered = await client.discover_media_sockets(sockets)
    if not matches(discovered):
        raise ValueError("Video media mapping belongs to another socket")
    return {**client.media_endpoints, **discovered}

async def discover_bridge_video_endpoints(client, sockets, *, timeout: float):
    """Qualify the new relay sockets before returning the source leg's advertised mappings."""
    if client is None or not client.media_endpoints:
        return None
    if client.discover_media_sockets is None:
        raise ValueError("New video stream has no media discovery owner")
    async with asyncio.timeout(timeout):
        discovered = await client.discover_media_sockets(sockets)
    if (discovered.keys() != sockets.keys() or any(
            discovered[kind].local_port != sock.getsockname()[1] for kind, sock in sockets.items())):
        raise ValueError("Video discovery did not bind the permanent sockets")
    return {**client.media_endpoints, **discovered}
