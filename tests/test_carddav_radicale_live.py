"""Live CardDAV sync against a real Radicale server (opt-in)."""

from __future__ import annotations

import os
from urllib.parse import quote
from uuid import uuid4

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
    book = f"{base}/{quote(user, safe='')}/live-book-{uuid4().hex}/"
    auth = aiohttp.encode_basic_auth(user, password)
    async with aiohttp.ClientSession() as session:
        async def dav(method, url, data=None, headers=None):
            request_headers = {**(headers or {}), "Authorization": auth}
            async with session.request(method, url, data=data, headers=request_headers, allow_redirects=False) as resp:
                return resp.status

        # A pre-existing collection is never ours to populate or remove.
        assert await dav("MKCOL", book, MKCOL, {"Content-Type": "application/xml"}) == 201
        try:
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

            # Radicale serializes the separators in a v4 inline photo as escaped text.
            updated = ("BEGIN:VCARD\r\nVERSION:4.0\r\nUID:live-a\r\nFN:Renée\r\n"
                       "TEL;TYPE=work;VALUE=uri:tel:+15550203\r\nTEL;TYPE=cell;VALUE=uri:tel:+15550201\r\n"
                       "EMAIL:test@example.org\r\nPHOTO:data:image/jpeg;base64,/9j/2Q==\r\nEND:VCARD\r\n")
            assert await dav("PUT", book + "a.vcf", updated, vc) in (200, 204)
            third = await adapter.async_fetch(second.state)
            assert not third.full and not third.removed_uids
            changed, = third.upserts
            assert (changed.uid, changed.name, changed.email) == ("live-a", "Renée", "test@example.org")
            assert changed.photo == b"\xff\xd8\xff\xd9"
            assert [(n.raw, n.label) for n in changed.numbers] == [("+15550203", "work"), ("+15550201", "cell")]
            unchanged = await adapter.async_fetch(third.state)
            assert not unchanged.upserts and not unchanged.removed_uids
        finally:
            assert await dav("DELETE", book) in (200, 204)
