"""Full compensation candidates cross the common signaling adapter unchanged."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


pytestmark = pytest.mark.ha


def contract(port, *, video="JPEG"):
    return SimpleNamespace(call_id="accepted-source", local_sdp_body=f"local:{port}",
        remote_rtp_port=port, remote_audio_rtcp_port=port + 1,
        send_format=(48000, 10), recv_format=(16000, 20),
        send_dtmf_payload_type=122, dtmf_payload_type=101, video_format=video)


class Endpoint:
    def __init__(self, previous, actual):
        self.dialog = previous
        self.active = SimpleNamespace(invite=previous,
            local_sdp_body=previous.local_sdp_body, answer_sdp="")
        self.active_dialogs = {previous.call_id: self.active}
        self.restore_prepared_reinvite = AsyncMock(return_value=actual)
        self.commits = []

    def commit_prepared_reinvite(self, *args):
        before, after = args[-2:]
        if self.dialog is not before or self.active.invite is not before:
            return False
        self.dialog = self.active.invite = after
        self.active.local_sdp_body = after.local_sdp_body
        self.commits.append(after)
        return True


@pytest.mark.parametrize("uas", [False, True])
@pytest.mark.parametrize("accepted_published", [False, True])
async def test_compensation_returns_full_actual_answer_without_publishing_it(uas, accepted_published):
    from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite

    previous, candidate, actual = contract(40000), contract(41000), contract(42000, video=None)
    endpoint = Endpoint(previous, actual)
    call_id = previous.call_id if uas else None
    prepared = PreparedEndpointVideoReinvite(endpoint, call_id, previous, candidate,
        previous_local_sdp=previous.local_sdp_body)
    if accepted_published:
        assert prepared.commit()
    current = candidate if accepted_published else previous
    restoring = await prepared.compensate(current)
    assert restoring is not None
    assert restoring.previous is candidate
    assert restoring.candidate is actual
    assert restoring.candidate.remote_rtp_port == 42000
    assert restoring.candidate.remote_audio_rtcp_port == 42001
    assert restoring.candidate.send_dtmf_payload_type == 122
    assert restoring.candidate.video_format is None
    assert endpoint.dialog is candidate
    assert endpoint.commits == [candidate]
    expected_args = (call_id, previous, candidate) if uas else (previous, candidate)
    expected_kwargs = {"commit": False}
    if uas:
        expected_kwargs.update(previous_local_sdp=previous.local_sdp_body,
            video_offer_formats=None)
    endpoint.restore_prepared_reinvite.assert_awaited_once_with(*expected_args, **expected_kwargs)
    assert restoring.commit()
    assert endpoint.dialog is actual
    assert restoring.owner_identity == prepared.owner_identity


@pytest.mark.parametrize("uas", [False, True])
async def test_reverse_sequence_uses_exact_fresh_compensation_identity(uas):
    from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite

    previous, first, fresh, actual = (contract(port) for port in (40000, 41000, 42000, 43000))
    endpoint = Endpoint(fresh, actual)
    prepared = PreparedEndpointVideoReinvite(endpoint, previous.call_id if uas else None,
        previous, first, committed=True, previous_local_sdp=previous.local_sdp_body)
    restoring = await prepared.compensate(fresh)
    assert restoring.previous is fresh
    assert restoring.candidate is actual
    assert not endpoint.commits
    assert restoring.commit()
    assert endpoint.dialog is actual


@pytest.mark.parametrize("uas", [False, True])
async def test_late_compensation_does_not_touch_a_different_current_dialog(uas):
    from custom_components.voip_stack.drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite

    previous, candidate, newer = contract(40000), contract(41000), contract(42000)
    endpoint = Endpoint(newer, contract(43000))
    prepared = PreparedEndpointVideoReinvite(endpoint, previous.call_id if uas else None,
        previous, candidate, committed=True, previous_local_sdp=previous.local_sdp_body)
    assert await prepared.compensate(candidate) is None
    endpoint.restore_prepared_reinvite.assert_not_awaited()
    assert endpoint.dialog is newer
    assert not endpoint.commits
