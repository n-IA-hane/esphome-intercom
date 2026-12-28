"""LDAP phone searches return only the selected account's visible, stored JPEGs."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import io
from random import Random
from unittest.mock import AsyncMock

from PIL import Image
import ldap3
import pytest

from custom_components.voip_stack.core.utilities import ldap_codec as codec
from custom_components.voip_stack.ha.configuration.account_records import sip_account_subentries
from custom_components.voip_stack.ha.contacts.photos import normalize_photo
from custom_components.voip_stack.ha.device.phone_services import (
    async_close_phone_services, async_setup_phone_services,
)
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

from .test_automation_originate_ha import PHONE_PASSWORD, lab as lab
from .test_contact_book_directory_ha import book_lab as book_lab, manual, remote
from .test_contact_photo_http_ha import png
from .test_contact_photo_sources_ha import local as local
from .test_contacts_websocket_ha import photo_ws as photo_ws, ws as ws
from .test_ldap_directory_ha import BASE, bind, collect, equality, parts, receive, response, search
from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha


@pytest.fixture
async def photo_directory(hass, local):
    account = next(row for row in sip_account_subentries(local.entry) if row.data["username"] == "bedroom0")
    (local.www / "portrait.png").write_bytes(png("blue"))
    hass.states.async_set("person.desk", "home", {"entity_picture": "/local/portrait.png"})
    hass.config_entries.async_update_subentry(local.entry, account, data={
        **account.data, "extension": "292", "person": "person.desk"})
    picture = io.BytesIO()
    Image.frombytes("RGB", (256, 256), Random(42).randbytes(3 * 256**2)).save(picture, "PNG")
    local.jpeg = normalize_photo(picture.getvalue())
    assert codec.MAX_PDU_BYTES < len(local.jpeg) < codec.MAX_JPEG_BYTES
    pid = await local.runtime.contact_photos.async_store(picture.getvalue())
    local.store.upsert_manual([
        replace(manual("visitor", "Visitor", "301"), photo=pid), manual("empty", "Empty", "302"),
        replace(manual("personal", "Personal", "305"), photo=pid, directory_only=True,
                visible_to=(account.subentry_id,), share_override="share"),
    ])
    visible = replace(remote(local.source_id, "visible", "Remote", "303"), photo=pid)
    local.store.replace_partition(local.source_id, [
        visible,
        replace(remote(local.source_id, "private", "Hidden", "304"), photo=pid, share_override="hide"),
    ])
    local.store.set_share_override(visible.id, "share")
    local.account = account
    await local.sources.wait()
    hass.config_entries.async_update_entry(local.entry, data={**local.entry.data,
        "phone_services": {"listen_host": "127.0.0.1", "ldap_port": 0, "allow_anonymous": True}})
    await async_setup_phone_services(hass, local.entry)
    try:
        await async_refresh_directory(hass, peers=[])
        local.port = local.runtime.ldap_server.port
        yield local
    finally:
        await async_close_phone_services(hass)


@asynccontextmanager
async def connection(directory, *, anonymous=False, esp=False, username="bedroom1"):
    reader, writer = await asyncio.open_connection("127.0.0.1", directory.port)
    try:
        request = bind(username="", password=b"") if anonymous else bind(
            username=username, password=PHONE_PASSWORD.encode())
        if esp:
            request = request.replace(b"ou=accounts,", b"ou=espbooks,")
        writer.write(request)
        await writer.drain()
        assert response(await receive(reader)) == (1, 0x61, 0)
        yield reader, writer
    finally:
        writer.close()
        await writer.wait_closed()


def attributes(frame):
    entry = parts(parts(frame)[0][1])[1][1]
    return {parts(item)[0][1].decode(): tuple(value for _, value in parts(parts(item)[1][1]))
            for _, item in parts(parts(entry)[1][1])}


async def query(reader, writer, name, requested, *, types=False):
    writer.write(search(filter=equality("cn", name.encode()), attributes=requested, types=types))
    await writer.drain()
    frames = await collect(reader, 2)
    assert response(frames[-1]) == (2, 0x65, 0)
    return [attributes(frame) for frame in frames[:-1]]


async def test_named_photo_attributes_are_raw_jpeg_and_share_one_read(photo_directory, monkeypatch):
    directory = photo_directory
    photos = directory.runtime.contact_photos
    read = AsyncMock(wraps=photos.async_read)
    monkeypatch.setattr(photos, "async_read", read)
    async with connection(directory) as (reader, writer):
        requests = ("cn", "THUMBNAILPHOTO", "jpegPhoto", "jpegphoto")
        result, = await query(reader, writer, "Visitor", requests)
        assert result == {"cn": (b"Visitor",), "thumbnailPhoto": (directory.jpeg,), "jpegPhoto": (directory.jpeg,)}
        read.assert_awaited_once()
        assert await query(reader, writer, "Empty", requests) == [{"cn": (b"Empty",)}]
        assert await query(reader, writer, "Hidden", requests) == []
        assert await query(reader, writer, "Personal", requests) == []
        read.assert_awaited_once()
        assert await query(reader, writer, "Remote", ("jpegPhoto",)) == [{"jpegPhoto": (directory.jpeg,)}]
        assert read.await_count == 2
    async with connection(directory, username="bedroom0") as (reader, writer):
        assert await query(reader, writer, "Personal", ("jpegPhoto",)) == [{"jpegPhoto": (directory.jpeg,)}]


async def test_anonymous_esp_and_ordinary_ldap_searches_never_read_photos(photo_directory, monkeypatch):
    directory = photo_directory
    photos = directory.runtime.contact_photos
    read = AsyncMock(wraps=photos.async_read)
    monkeypatch.setattr(photos, "async_read", read)
    async with connection(directory) as (reader, writer):
        for fields in ((), ("*",), ("+",), ("1.1",), ("cn", "labeledURI"), ("thumbnailPhoto;binary",)):
            row, = await query(reader, writer, "Visitor", fields)
            assert not {"jpegphoto", "thumbnailphoto"}.intersection(map(str.lower, row))
        assert await query(reader, writer, "Visitor", ("jpegPhoto",), types=True) == [{"jpegPhoto": ()}]
    for mode in ({"anonymous": True}, {"esp": True}):
        async with connection(directory, **mode) as (reader, writer):
            assert await query(reader, writer, "Visitor", ("cn", "thumbnailPhoto", "jpegPhoto")) == [
                {"cn": (b"Visitor",)}]
    read.assert_not_awaited()


async def test_ldap3_sip_account_person_fallback_follows_current_link(photo_directory):
    directory = photo_directory

    def request():
        with ldap3.Connection(ldap3.Server("127.0.0.1", port=directory.port, get_info=ldap3.NONE),
                              user="bedroom1", password=PHONE_PASSWORD, auto_bind=True) as client:
            assert client.search(BASE, "(uid=bedroom0)", attributes=["uid", "thumbnailPhoto"])
            row, = client.response
            return row["raw_attributes"].get("thumbnailPhoto", [])

    assert await asyncio.to_thread(request) == [normalize_photo(png("blue"))]
    account = directory.account
    directory.hass.config_entries.async_update_subentry(directory.entry, account,
        data={key: value for key, value in account.data.items() if key != "person"})
    await directory.sources.wait()
    await directory.hass.async_block_till_done()
    await async_refresh_directory(directory.hass, peers=[])
    assert await asyncio.to_thread(request) == []


async def test_paged_search_never_reads_binary_for_lookahead(photo_directory, monkeypatch):
    directory = photo_directory
    photos = directory.runtime.contact_photos
    read = AsyncMock(wraps=photos.async_read)
    monkeypatch.setattr(photos, "async_read", read)

    def request():
        with ldap3.Connection(ldap3.Server("127.0.0.1", port=directory.port, get_info=ldap3.NONE),
                              user="bedroom1", password=PHONE_PASSWORD, auto_bind=True) as client:
            assert client.search(BASE, "(&(|(cn=Remote)(cn=Visitor))(jpegPhoto=*))",
                                 attributes=["cn", "jpegPhoto"], paged_size=1)
            row, = client.response
            assert client.result["controls"][codec.PAGED_RESULTS]["value"]["cookie"]
            return row["raw_attributes"]["jpegPhoto"]

    assert await asyncio.to_thread(request) == [directory.jpeg]
    read.assert_awaited_once()


@pytest.mark.parametrize("reason", ["withdraw", "revoke"])
async def test_directory_change_during_photo_read_prevents_delivery(photo_directory, monkeypatch, reason):
    directory = photo_directory
    photos = directory.runtime.contact_photos
    started, release = asyncio.Event(), asyncio.Event()
    read = photos.async_read

    async def delayed(pid):
        data = await read(pid)
        started.set()
        await release.wait()
        return data

    monkeypatch.setattr(photos, "async_read", delayed)
    async with connection(directory) as (reader, writer):
        writer.write(search(filter=equality("cn", b"Visitor"), attributes=("cn", "jpegPhoto")))
        await writer.drain()
        await asyncio.wait_for(started.wait(), 2)
        if reason == "revoke":
            await directory.runtime.ldap_server.async_revoke_endpoint("bedroom1")
            assert await asyncio.wait_for(reader.read(), 2) == b""
            return
        directory.store.remove_manual(["visitor"])
        release.set()
        result, = await collect(reader, 2)
        assert response(result) == (2, 0x65, 53)
        assert await query(reader, writer, "Visitor", ("jpegPhoto",)) == []


@pytest.mark.parametrize("data", [None, b"wrong", b"\xff\xd8wrong\xff\xd9", b"x" * (codec.MAX_JPEG_BYTES + 1)])
async def test_missing_or_unexpected_photo_preserves_the_contact(photo_directory, monkeypatch, data):
    directory = photo_directory
    monkeypatch.setattr(directory.runtime.contact_photos, "async_read", AsyncMock(return_value=data))
    async with connection(directory) as (reader, writer):
        assert await query(reader, writer, "Visitor", ("cn", "thumbnailPhoto")) == [{"cn": (b"Visitor",)}]


async def test_photo_read_respects_search_deadline_and_leaves_connection_usable(photo_directory, monkeypatch):
    directory = photo_directory
    server = directory.runtime.ldap_server
    server.limits = replace(server.limits, search_seconds=0.1)
    closed = asyncio.Event()

    async def stalled(_pid):
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(directory.runtime.contact_photos, "async_read", stalled)
    async with connection(directory) as (reader, writer):
        writer.write(search(filter=equality("cn", b"Visitor"), attributes=("jpegPhoto",)))
        await writer.drain()
        result, = await collect(reader, 2)
        assert response(result) == (2, 0x65, 3) and closed.is_set()
        assert await query(reader, writer, "Empty", ("cn",)) == [{"cn": (b"Empty",)}]


def test_binary_response_budget_does_not_change_input_or_ordinary_entry_limits():
    jpeg = b"x" * codec.MAX_JPEG_BYTES
    frame = codec.encode_entry(3, BASE, {"thumbnailPhoto": (jpeg,), "jpegPhoto": (jpeg,)})
    assert attributes(frame) == {"thumbnailPhoto": (jpeg,), "jpegPhoto": (jpeg,)}
    with pytest.raises(codec.LdapProtocolError):
        codec.frame_size(frame[:6])
    with pytest.raises(codec.LdapProtocolError):
        codec.encode_entry(3, BASE, {"cn": (jpeg,)})
    with pytest.raises(codec.LdapProtocolError):
        codec.encode_entry(3, BASE, {"thumbnailPhoto": (jpeg + b"x",)})
