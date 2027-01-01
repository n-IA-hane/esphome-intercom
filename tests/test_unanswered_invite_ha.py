"""An INVITE that received 100 Trying always gets a final answer."""

import pytest

from custom_components.voip_stack.drivers.sip.sip_client import SipDatagramQueueProtocol
from custom_components.voip_stack.ha.composition import voicemail

from .test_automation_originate_ha import assert_call_resources_released, lab as lab
from .test_external_call_account_setting_ha import _custom_integrations as _custom_integrations
from .test_peer_trunk_ingress_ha import peer_client
from .test_trunk_calls_ha import sip_test_account, trunks as trunks

pytestmark = pytest.mark.ha


async def dial(lab, target):
    account = sip_test_account(lab, "bedroom1")
    client = peer_client("UDP", caller=account.username, username=account.username, password=account.password)
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.7", 0))
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    try:
        await client.invite(target=target, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        return client.last_sip_status_code
    finally:
        await client.close()


async def test_listening_to_messages_without_voicemail_is_refused_at_once(trunks):
    """The account exists, its mailbox is off: the phone must not wait in silence."""
    assert await dial(trunks, "mailbox") == 480
    assert not trunks.calls.sessions
    assert_call_resources_released(trunks)


async def test_an_unexpected_routing_error_ends_the_call(trunks, monkeypatch, caplog):
    monkeypatch.setattr(voicemail, "_request_mailbox", _broken)
    assert await dial(trunks, "mailbox") == 500
    assert not trunks.calls.sessions
    assert_call_resources_released(trunks)
    assert "SIP INVITE routing failed" in caplog.text


def _broken(*_args):
    raise OSError("disk")
