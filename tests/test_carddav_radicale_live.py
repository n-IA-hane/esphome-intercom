"""Live CardDAV sync against a real Radicale server (opt-in)."""

from __future__ import annotations

import os

import aiohttp
import pytest

from custom_components.voip_stack.drivers.contacts.carddav import CardDavAdapter

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("VOIP_RADICALE_URL"), reason="VOIP_RADICALE_URL not set"),
]

MKCOL = (
    '<?xml version="1.0"?><D:mkcol xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
    "<D:set><D:prop><D:resourcetype><D:collection/><C:addressbook/></D:resourcetype>"
    "<D:displayname>Live Book</D:displayname></D:prop></D:set></D:mkcol>"
)


def card(uid: str, name: str, tel: str) -> str:
    return f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nTEL;TYPE=CELL:{tel}\r\nEND:VCARD\r\n"


@pytest.fixture(autouse=True)
def _allow_sockets(request):
    try:
        request.getfixturevalue("socket_enabled")
    except pytest.FixtureLookupError:
        pass


async def test_radicale_create_sync_delete():
    base = os.environ["VOIP_RADICALE_URL"].rstrip("/")
    user = os.environ.get("VOIP_RADICALE_USER", "user")
    password = os.environ.get("VOIP_RADICALE_PASSWORD", "pw")
    book = f"{base}/{user}/live-book/"
    auth = aiohttp.BasicAuth(user, password)
    async with aiohttp.ClientSession() as session:
        async def dav(method, url, data=None, headers=None):
            async with session.request(method, url, data=data, headers=headers, auth=auth) as resp:
                return resp.status

        assert await dav("MKCOL", book, MKCOL, {"Content-Type": "application/xml"}) in (201, 405)
        vc = {"Content-Type": "text/vcard; charset=utf-8"}
        assert await dav("PUT", book + "a.vcf", card("live-a", "Live Alice", "+15550201"), vc) in (201, 204)
        assert await dav("PUT", book + "b.vcf", card("live-b", "Live Bob", "+15550202"), vc) in (201, 204)

        adapter = CardDavAdapter(session, url=base + "/", username=user, password=password)
        info = await adapter.async_validate()
        assert book in {c.url for c in info.collections}

        adapter = CardDavAdapter(session, url=base + "/", username=user, password=password, collections=(book,))
        first = await adapter.async_fetch(None)
        assert first.full is True
        assert sorted(c.uid for c in first.upserts) == ["live-a", "live-b"]
        assert all(c.etag for c in first.upserts)

        assert await dav("DELETE", book + "b.vcf") in (200, 204)
        second = await adapter.async_fetch(first.state)
        assert second.full is False
        assert second.upserts == ()
        assert second.removed_uids == ("live-b",)
