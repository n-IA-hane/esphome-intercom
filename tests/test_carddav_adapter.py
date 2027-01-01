"""CardDAV adapter against an in-process fake DAV server."""

from __future__ import annotations

import datetime
import hashlib
import re
import ssl
from dataclasses import dataclass, field
from urllib.parse import quote, unquote
from xml.sax.saxutils import escape

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.voip_stack.drivers.contacts.carddav import CardDavAdapter
from custom_components.voip_stack.pbx.contacts.source import SourceError

pytestmark = pytest.mark.integration

HOME = "/dav/user/"
PRINCIPAL = "/dav/principals/user/"
CONTACTS = "/dav/user/contacts/"
WORK = "/dav/user/work/"

DAV = 'xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav" xmlns:CS="http://calendarserver.org/ns/"'


def vcard(uid: str, name: str, tel: str = "+15550100") -> str:
    return (
        "BEGIN:VCARD\r\nVERSION:3.0\r\n"
        f"UID:{uid}\r\nFN:{name}\r\nTEL;TYPE=CELL:{tel}\r\nEND:VCARD\r\n"
    )


@dataclass
class Book:
    name: str
    cards: dict[str, tuple[str, str]] = field(default_factory=dict)  # file -> (etag, text)
    rev: int = 0
    log: list[tuple[int, str, bool]] = field(default_factory=list)
    ctag: int = 1

    def put(self, file: str, text: str) -> None:
        self.rev += 1
        self.ctag += 1
        self.cards[file] = (f'"{self.rev}"', text)
        self.log.append((self.rev, file, False))

    def delete(self, file: str) -> None:
        self.rev += 1
        self.ctag += 1
        del self.cards[file]
        self.log.append((self.rev, file, True))


class FakeDav:
    def __init__(self, *, sync: bool = True, digest: bool = False) -> None:
        self.sync = sync
        self.ctag = True
        self.digest = digest
        self.user = "user"
        self.password = "pw"
        self.books = {CONTACTS: Book("Contacts"), WORK: Book("Work")}
        self.invalid_token = False
        self.doctype = False
        self.missing: set[str] = set()
        self.multiget_hrefs: list[list[str]] = []
        self.requests: list[tuple[str, str]] = []
        self.always_401 = False
        self.forbid = False
        self.digest_ok = 0
        self.well_known = True
        self.redirects: dict[str, str] = {}
        self.cdata = False
        # Servers disagree on percent-encoding between listings and multiget answers.
        self.quote_listing = False
        self.decode_multiget = False
        self.omit: set[str] = set()

    def _href(self, path: str, file: str) -> str:
        return path + (quote(file) if self.quote_listing else file)

    # -- auth -----------------------------------------------------------
    def _digest_valid(self, request: web.Request, header: str) -> bool:
        fields = {k: a or b for k, a, b in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]+))', header)}
        ha1 = hashlib.md5(f"{self.user}:fake:{self.password}".encode()).hexdigest()
        ha2 = hashlib.md5(f"{request.method}:{fields.get('uri')}".encode()).hexdigest()
        expect = hashlib.md5(
            f"{ha1}:{fields.get('nonce')}:{fields.get('nc')}:{fields.get('cnonce')}:auth:{ha2}".encode()
        ).hexdigest()
        return fields.get("username") == self.user and fields.get("response") == expect

    def _unauthorized(self) -> web.Response:
        if self.digest:
            challenge = 'Digest realm="fake", nonce="abc123", qop="auth", algorithm=MD5'
        else:
            challenge = 'Basic realm="fake"'
        return web.Response(status=401, headers={"WWW-Authenticate": challenge})

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if self.digest:
            if header.lower().startswith("digest ") and self._digest_valid(request, header):
                self.digest_ok += 1
                return True
            return False
        return header == "Basic " + __import__("base64").b64encode(
            f"{self.user}:{self.password}".encode()
        ).decode()

    # -- handlers -------------------------------------------------------
    async def handle(self, request: web.Request) -> web.StreamResponse:
        path = request.path
        self.requests.append((request.method, path))
        if self.always_401 or not self._authorized(request):
            return self._unauthorized()
        if self.forbid:
            return web.Response(status=403)
        if path in self.redirects:
            raise web.HTTPFound(self.redirects[path])
        if path == "/.well-known/carddav":
            if not self.well_known:
                return web.Response(status=404)
            raise web.HTTPMovedPermanently(HOME)
        body = (await request.read()).decode()
        if request.method == "PROPFIND":
            return self._propfind(path, request.headers.get("Depth", "0"))
        if request.method == "REPORT":
            return self._report(path, body)
        return web.Response(status=405)

    def _xml(self, inner: str, status: int = 207) -> web.Response:
        prefix = "<!DOCTYPE foo [<!ENTITY x 'y'>]>" if self.doctype else ""
        text = f'<?xml version="1.0"?>{prefix}<D:multistatus {DAV}>{inner}</D:multistatus>'
        return web.Response(status=status, text=text, content_type="application/xml")

    @staticmethod
    def _prop(href: str, props: str) -> str:
        return (
            f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>{props}</D:prop>"
            "<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>"
        )

    def _book_props(self, href: str, book: Book) -> str:
        report = (
            "<D:supported-report-set><D:supported-report><D:report><D:sync-collection/></D:report>"
            "</D:supported-report></D:supported-report-set>"
            if self.sync
            else "<D:supported-report-set><D:supported-report><D:report><C:addressbook-multiget/>"
            "</D:report></D:supported-report></D:supported-report-set>"
        )
        return (
            "<D:resourcetype><D:collection/><C:addressbook/></D:resourcetype>"
            f"<D:displayname>{escape(book.name)}</D:displayname>{report}"
            + (f"<CS:getctag>ctag-{book.ctag}</CS:getctag>" if self.ctag else "")
        )

    def _propfind(self, path: str, depth: str) -> web.Response:
        if path in ("/", "/dav/"):
            return self._xml(
                self._prop(path, f"<D:current-user-principal><D:href>{PRINCIPAL}</D:href></D:current-user-principal>")
            )
        if path == PRINCIPAL:
            return self._xml(
                self._prop(path, f"<C:addressbook-home-set><D:href>{HOME}</D:href></C:addressbook-home-set>")
            )
        if path == HOME:
            out = self._prop(HOME, "<D:resourcetype><D:collection/></D:resourcetype>")
            if depth == "1":
                for href, book in self.books.items():
                    out += self._prop(href, self._book_props(href, book))
            return self._xml(out)
        book = self.books.get(path)
        if book is None:
            return web.Response(status=404)
        out = self._prop(path, self._book_props(path, book))
        if depth == "1":
            for file, (etag, _text) in book.cards.items():
                out += self._prop(self._href(path, file), f"<D:getetag>{escape(etag)}</D:getetag>")
        return self._xml(out)

    def _report(self, path: str, body: str) -> web.Response:
        book = self.books.get(path)
        if book is None:
            return web.Response(status=404)
        if "sync-collection" in body:
            return self._sync_report(path, book, body)
        hrefs = re.findall(r"<(?:\w+:)?href>([^<]+)</(?:\w+:)?href>", body)
        self.multiget_hrefs.append(hrefs)
        out = ""
        for href in hrefs:
            file = unquote(href.rsplit("/", 1)[-1])
            if href in self.omit:
                continue
            if self.decode_multiget:
                href = unquote(href)
            if href in self.missing or file not in book.cards:
                out += f"<D:response><D:href>{href}</D:href><D:status>HTTP/1.1 404 Not Found</D:status></D:response>"
                continue
            etag, text = book.cards[file]
            data = f"<![CDATA[{text}]]>" if self.cdata else escape(text)
            out += self._prop(
                href, f"<D:getetag>{escape(etag)}</D:getetag><C:address-data>{data}</C:address-data>"
            )
        return self._xml(out)

    def _sync_report(self, path: str, book: Book, body: str) -> web.Response:
        match = re.search(r"<(?:\w+:)?sync-token>([^<]*)</(?:\w+:)?sync-token>", body)
        token = match.group(1) if match else ""
        since = 0
        if token:
            if self.invalid_token or not token.startswith("http://fake/sync/"):
                return web.Response(
                    status=409,
                    text='<?xml version="1.0"?><D:error xmlns:D="DAV:"><D:valid-sync-token/></D:error>',
                    content_type="application/xml",
                )
            since = int(token.rsplit("/", 1)[1])
        latest: dict[str, bool] = {}
        for rev, file, deleted in book.log:
            if rev > since:
                latest[file] = deleted
        out = ""
        for file, deleted in latest.items():
            href = self._href(path, file)
            if deleted:
                out += f"<D:response><D:href>{href}</D:href><D:status>HTTP/1.1 404 Not Found</D:status></D:response>"
            else:
                out += self._prop(href, f"<D:getetag>{escape(book.cards[file][0])}</D:getetag>")
        out += f"<D:sync-token>http://fake/sync/{book.rev}</D:sync-token>"
        return self._xml(out)


@pytest.fixture(autouse=True)
def _allow_sockets(request):
    """The HA lane blocks sockets; the fast lane has no such fixture."""
    try:
        request.getfixturevalue("socket_enabled")
    except pytest.FixtureLookupError:
        pass


@pytest.fixture
async def make_server():
    servers: list[TestServer] = []
    sessions: list[aiohttp.ClientSession] = []

    async def factory(fake: FakeDav):
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", fake.handle)
        server = TestServer(app)
        await server.start_server()
        servers.append(server)
        session = aiohttp.ClientSession()
        sessions.append(session)
        return server, session

    yield factory
    for session in sessions:
        await session.close()
    for server in servers:
        await server.close()


def seeded(**kwargs) -> FakeDav:
    fake = FakeDav(**kwargs)
    book = fake.books[CONTACTS]
    book.put("a.vcf", vcard("a", "Alice", "+15550101"))
    book.put("b.vcf", vcard("b", "Bob", "+15550102"))
    book.put("gone.vcf", vcard("gone", "Gone", "+15550103"))
    return fake


async def adapter(make_server, fake: FakeDav, *, path: str = "", **kwargs):
    server, session = await make_server(fake)
    url = str(server.make_url(path))
    kwargs.setdefault("username", "user")
    kwargs.setdefault("password", "pw")
    return CardDavAdapter(session, url=url, **kwargs), server


async def test_discovery_well_known_to_collections(make_server):
    fake = seeded()
    ad, server = await adapter(make_server, fake)
    info = await ad.async_validate()
    assert [c.name for c in info.collections] == ["Contacts", "Work"]
    assert info.collections[0].url == str(server.make_url(CONTACTS))
    assert ("PROPFIND", "/.well-known/carddav") in fake.requests


async def test_discovery_without_well_known_uses_root(make_server):
    fake = seeded()
    fake.well_known = False
    ad, _ = await adapter(make_server, fake, path="/dav/")
    assert [c.name for c in (await ad.async_validate()).collections] == ["Contacts", "Work"]


async def test_direct_collection_url(make_server):
    fake = seeded()
    ad, _ = await adapter(make_server, fake, path=CONTACTS)
    info = await ad.async_validate()
    assert [c.name for c in info.collections] == ["Contacts"]
    result = await ad.async_fetch(None)
    assert len(result.upserts) == 3


async def test_full_then_incremental_sync_collection(make_server):
    fake = seeded()
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    assert first.full is True
    assert sorted(c.uid for c in first.upserts) == ["a", "b", "gone"]
    assert {c.etag for c in first.upserts} == {'"1"', '"2"', '"3"'}
    assert first.removed_uids == ()
    assert all(isinstance(v, str) for v in first.state.values())

    book = fake.books[CONTACTS]
    book.put("new.vcf", vcard("new", "New", "+15550104"))
    book.delete("gone.vcf")
    fake.multiget_hrefs.clear()
    second = await ad.async_fetch(first.state)
    assert second.full is False
    assert [c.uid for c in second.upserts] == ["new"]
    assert second.upserts[0].etag == '"4"'
    assert second.removed_uids == ("gone",)
    assert fake.multiget_hrefs == [[CONTACTS + "new.vcf"]]

    third = await ad.async_fetch(second.state)
    assert third.full is False
    assert third.upserts == () and third.removed_uids == ()


async def test_ctag_etag_fallback_without_sync_report(make_server):
    fake = seeded(sync=False)
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    assert first.full is True and len(first.upserts) == 3

    fake.multiget_hrefs.clear()
    unchanged = await ad.async_fetch(first.state)
    assert unchanged.full is False
    assert unchanged.upserts == () and unchanged.removed_uids == ()
    assert fake.multiget_hrefs == []
    assert dict(unchanged.state) == dict(first.state)

    fake.books[CONTACTS].put("a.vcf", vcard("a", "Alice 2", "+15550101"))
    changed = await ad.async_fetch(first.state)
    assert changed.full is False
    assert [c.name for c in changed.upserts] == ["Alice 2"]
    assert fake.multiget_hrefs == [[CONTACTS + "a.vcf"]]

    fake.books[CONTACTS].delete("b.vcf")
    removed = await ad.async_fetch(changed.state)
    assert removed.removed_uids == ("b",)
    assert removed.upserts == ()


async def test_state_keys(make_server):
    fake = seeded(sync=False)
    ad, server = await adapter(make_server, fake, collections=(CONTACTS,))
    result = await ad.async_fetch(None)
    base = str(server.make_url(CONTACTS))
    assert {f"{base}|ctag", f"{base}|etags", f"{base}|uids"} <= set(result.state)
    assert len([k for k in result.state if k.startswith(str(server.make_url(WORK)))]) == 0


@pytest.mark.parametrize("mode", ["etag", "ctag", "token"])
async def test_old_snapshot_reads_existing_email_once_then_resumes_deltas(make_server, mode):
    fake = seeded(sync=mode == "token")
    fake.ctag = mode != "etag"
    card = vcard("a", "Alice").replace("END:VCARD", "EMAIL:alice@example.org\r\nEND:VCARD")
    fake.books[CONTACTS].put("a.vcf", card)
    ad, _ = await adapter(make_server, fake, collections=(CONTACTS,))
    first = await ad.async_fetch(None)
    legacy = {key: value for key, value in first.state.items() if not key.endswith("|schema")}
    # A card the server lists but cannot hand over keeps its stored contact and its
    # local choices, every other card is refreshed, and the next sync asks for it again.
    fake.omit = {CONTACTS + "a.vcf"}
    fake.books[CONTACTS].put("new.vcf", vcard("new", "New"))
    for _ in range(3):
        incomplete = await ad.async_fetch(legacy)
        assert incomplete.kept_uids == ("a",) and not incomplete.removed_uids
        assert incomplete.full and "new" in {c.uid for c in incomplete.upserts}
    later = await ad.async_fetch(incomplete.state)
    assert "a" not in {c.uid for c in later.upserts} | set(later.removed_uids)
    assert not later.full or later.kept_uids == ("a",)
    fake.omit.clear()
    fake.multiget_hrefs.clear()
    assert "a" in {c.uid for c in (await ad.async_fetch(later.state)).upserts}
    refreshed = await ad.async_fetch(legacy)
    assert refreshed.full and fake.multiget_hrefs
    assert next(c.email for c in refreshed.upserts if c.uid == "a") == "alice@example.org"
    fake.multiget_hrefs.clear()
    unchanged = await ad.async_fetch(refreshed.state)
    assert not unchanged.full and not unchanged.upserts and not fake.multiget_hrefs
    fake.books[CONTACTS].put("a.vcf", vcard("a", "Alice"))
    changed = await ad.async_fetch(unchanged.state)
    assert not changed.full and [(c.uid, c.email) for c in changed.upserts] == [("a", "")]


async def test_invalid_sync_token_falls_back_to_full(make_server):
    fake = seeded()
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    fake.invalid_token = True
    result = await ad.async_fetch(first.state)
    assert result.full is True
    assert sorted(c.uid for c in result.upserts) == ["a", "b", "gone"]


async def test_multiget_partial_404(make_server):
    fake = seeded()
    fake.missing = {CONTACTS + "b.vcf"}
    ad, _ = await adapter(make_server, fake)
    result = await ad.async_fetch(None)
    assert sorted(c.uid for c in result.upserts) == ["a", "gone"]


async def test_group_cards_are_upserted(make_server):
    fake = seeded()
    fake.books[CONTACTS].put(
        "grp.vcf",
        "BEGIN:VCARD\r\nVERSION:3.0\r\nUID:grp\r\nFN:Family\r\n"
        "X-ADDRESSBOOKSERVER-KIND:group\r\nX-ADDRESSBOOKSERVER-MEMBER:urn:uuid:a\r\nEND:VCARD\r\n",
    )
    ad, _ = await adapter(make_server, fake)
    result = await ad.async_fetch(None)
    group = next(c for c in result.upserts if c.uid == "grp")
    assert group.is_group is True


async def test_mixed_collections_force_full(make_server):
    fake = seeded()
    ad, server = await adapter(make_server, fake, collections=(CONTACTS,))
    first = await ad.async_fetch(None)
    ad2 = CardDavAdapter(
        ad._session, url=str(server.make_url("/")), username="user", password="pw",
        collections=(CONTACTS, WORK),
    )
    fake.books[WORK].put("w.vcf", vcard("w", "Wendy", "+15550199"))
    result = await ad2.async_fetch(first.state)
    assert result.full is True
    assert sorted(c.uid for c in result.upserts) == ["a", "b", "gone", "w"]


async def test_auth_failure_kind(make_server):
    fake = seeded()
    fake.always_401 = True
    ad, _ = await adapter(make_server, fake)
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert err.value.kind == "auth"


async def test_wrong_password_is_auth(make_server):
    ad, _ = await adapter(make_server, seeded(), password="nope")
    with pytest.raises(SourceError) as err:
        await ad.async_fetch(None)
    assert err.value.kind == "auth"
    assert "nope" not in str(err.value)


async def test_forbidden_is_auth(make_server):
    fake = seeded()
    fake.forbid = True
    ad, _ = await adapter(make_server, fake)
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert err.value.kind == "auth"


async def test_digest_auth(make_server):
    fake = seeded(digest=True)
    ad, _ = await adapter(make_server, fake)
    info = await ad.async_validate()
    assert [c.name for c in info.collections] == ["Contacts", "Work"]
    assert fake.digest_ok > 0
    result = await ad.async_fetch(None)
    assert len(result.upserts) == 3


async def test_digest_wrong_password_is_auth(make_server):
    ad, _ = await adapter(make_server, seeded(digest=True), password="bad")
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert err.value.kind == "auth"


async def test_doctype_rejected(make_server):
    fake = seeded()
    fake.doctype = True
    ad, _ = await adapter(make_server, fake)
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert err.value.kind == "protocol"


async def test_unreachable(make_server):
    session = aiohttp.ClientSession()
    try:
        ad = CardDavAdapter(session, url="http://127.0.0.1:1/", username="u", password="secret")
        with pytest.raises(SourceError) as err:
            await ad.async_validate()
        assert err.value.kind == "unreachable"
        assert "secret" not in str(err.value)
    finally:
        await session.close()


async def test_unsupported_scheme_is_protocol():
    async with aiohttp.ClientSession() as session:
        ad = CardDavAdapter(session, url="ftp://example.invalid/", username="u", password="p")
        with pytest.raises(SourceError) as err:
            await ad.async_validate()
        assert err.value.kind == "protocol"


async def test_credentials_in_url_not_in_error(make_server):
    fake = seeded()
    fake.always_401 = True
    server, session = await make_server(fake)
    url = f"http://user:hunter2@127.0.0.1:{server.port}/"
    ad = CardDavAdapter(session, url=url, username="user", password="hunter2")
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert "hunter2" not in str(err.value)


# -- redirects and credential scope -------------------------------------------


async def _foreign_server(seen: list[str | None], *, fake: FakeDav | None = None, tls_ctx=None):
    async def record(request: web.Request) -> web.Response:
        seen.append(request.headers.get("Authorization"))
        if fake is not None:
            return await fake.handle(request)
        return web.Response(status=401)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", record)
    server = TestServer(app, scheme="https" if tls_ctx else "http")
    await server.start_server(ssl=tls_ctx) if tls_ctx else await server.start_server()
    return server


def _tls_context(tmp_path):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    crt, pem = tmp_path / "c.pem", tmp_path / "k.pem"
    crt.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(crt, pem)
    return ctx


async def test_same_host_redirect_followed_with_auth(make_server):
    fake = seeded()
    server, session = await make_server(fake)
    fake.redirects["/dav/old/"] = CONTACTS
    ad = CardDavAdapter(
        session, url=str(server.make_url("/")), username="user", password="pw",
        collections=("/dav/old/",),
    )
    result = await ad.async_fetch(None)
    assert len(result.upserts) == 3
    assert ("PROPFIND", CONTACTS) in fake.requests


async def test_cross_host_redirect_after_discovery_rejected(make_server):
    fake = seeded()
    seen: list[str | None] = []
    foreign = await _foreign_server(seen)
    try:
        server, session = await make_server(fake)
        ad = CardDavAdapter(
            session, url=str(server.make_url("/")), username="user", password="pw",
            collections=(CONTACTS,),
        )
        await ad.async_validate()
        fake.redirects[CONTACTS] = str(foreign.make_url("/steal/"))
        with pytest.raises(SourceError) as err:
            await ad.async_fetch(None)
        assert err.value.kind == "protocol"
        assert seen == []
    finally:
        await foreign.close()


async def test_well_known_cross_host_redirect_needs_explicit_origin(make_server, tmp_path):
    seen: list[str | None] = []
    other = seeded()
    foreign = await _foreign_server(seen, fake=other, tls_ctx=_tls_context(tmp_path))
    try:
        fake = FakeDav()
        server, session = await make_server(fake)
        fake.redirects["/.well-known/carddav"] = str(foreign.make_url(HOME))
        ad = CardDavAdapter(
            session, url=str(server.make_url("/")), username="user", password="pw",
            verify_tls=False,
        )
        with pytest.raises(SourceError, match="origin"):
            await ad.async_validate()
        assert seen == []
    finally:
        await foreign.close()


async def test_other_origin_not_authorized_by_collection_urls(make_server, tmp_path):
    seen: list[str | None] = []
    other = seeded()
    foreign = await _foreign_server(seen, fake=other, tls_ctx=_tls_context(tmp_path))
    try:
        _, session = await make_server(FakeDav())
        ad = CardDavAdapter(
            session, url="http://127.0.0.1:1/", username="user", password="pw",
            collections=(str(foreign.make_url(CONTACTS)),), verify_tls=False,
        )
        with pytest.raises(SourceError) as err:
            await ad.async_fetch(None)
        assert err.value.kind == "protocol" and not seen
    finally:
        await foreign.close()


async def test_http_discovery_hop_to_other_origin_blocked(make_server):
    seen: list[str | None] = []
    foreign = await _foreign_server(seen, fake=seeded())
    try:
        fake = FakeDav()
        server, session = await make_server(fake)
        fake.redirects["/.well-known/carddav"] = str(foreign.make_url(HOME))
        ad = CardDavAdapter(session, url=str(server.make_url("/")), username="user", password="pw")
        with pytest.raises(SourceError) as err:
            await ad.async_validate()
        assert err.value.kind == "protocol"
        assert seen == []
    finally:
        await foreign.close()


# -- XML hardening -----------------------------------------------------------


async def test_utf16_doctype_rejected(make_server):
    fake = seeded()
    server, session = await make_server(fake)

    xml = (
        '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE d [<!ENTITY x "boom">]>'
        '<D:multistatus xmlns:D="DAV:">&x;</D:multistatus>'
    ).encode("utf-16")
    orig = fake._xml
    fake._xml = lambda inner, status=207: web.Response(status=status, body=xml)
    ad = CardDavAdapter(session, url=str(server.make_url("/")), username="user", password="pw")
    try:
        with pytest.raises(SourceError) as err:
            await ad.async_validate()
        assert err.value.kind == "protocol"
        assert "UTF-8" in str(err.value)
    finally:
        fake._xml = orig


async def test_literal_doctype_text_in_address_data_is_fine(make_server):
    fake = seeded()
    fake.cdata = True
    fake.books[CONTACTS].put(
        "doc.vcf", vcard("doc", "Doc <!DOCTYPE note", "+15550177")
    )
    ad, _ = await adapter(make_server, fake)
    result = await ad.async_fetch(None)
    assert "doc" in {c.uid for c in result.upserts}


# -- userinfo, normalisation, narrowed discovery trust ------------------------


async def test_redirect_location_with_userinfo_is_protocol(make_server):
    fake = seeded()
    server, session = await make_server(fake)
    fake.redirects["/.well-known/carddav"] = "https://u:p@evil.example/dav/"
    ad = CardDavAdapter(session, url=str(server.make_url("/")), username="user", password="pw")
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert err.value.kind == "protocol"
    assert "evil" not in str(err.value) and "u:p" not in str(err.value)


async def test_configured_url_with_userinfo_is_protocol_without_leak(make_server):
    server, session = await make_server(seeded())
    url = f"http://alice:hunter2@127.0.0.1:{server.port}/"
    ad = CardDavAdapter(session, url=url, username="alice", password="hunter2")
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert err.value.kind == "protocol"
    assert "alice" not in str(err.value) and "hunter2" not in str(err.value)


async def test_configured_collection_with_userinfo_is_protocol(make_server):
    server, session = await make_server(seeded())
    ad = CardDavAdapter(
        session, url=str(server.make_url("/")), username="user", password="pw",
        collections=("https://u@evil.example/book/",),
    )
    with pytest.raises(SourceError) as err:
        await ad.async_fetch(None)
    assert err.value.kind == "protocol"


async def test_principal_redirect_with_userinfo_is_protocol(make_server):
    fake = seeded()
    server, session = await make_server(fake)
    fake.redirects[PRINCIPAL] = "https://u@evil.example/p/"
    ad = CardDavAdapter(session, url=str(server.make_url("/dav/")), username="user", password="pw")
    with pytest.raises(SourceError) as err:
        await ad.async_validate()
    assert err.value.kind == "protocol"


def test_origin_normalisation():
    origin = CardDavAdapter._origin_of
    assert origin("https://H.Example:443/x") == origin("HTTPS://h.example/y") == "https://h.example"
    assert origin("http://h:80/") == "http://h"
    assert origin("https://h:8443/") == "https://h:8443"


async def test_principal_redirect_to_foreign_https_rejected(make_server, tmp_path):
    seen: list[str | None] = []
    foreign = await _foreign_server(seen, fake=seeded(), tls_ctx=_tls_context(tmp_path))
    try:
        fake = seeded()
        server, session = await make_server(fake)
        fake.redirects[PRINCIPAL] = str(foreign.make_url(PRINCIPAL))
        ad = CardDavAdapter(
            session, url=str(server.make_url("/dav/")), username="user", password="pw",
            verify_tls=False,
        )
        with pytest.raises(SourceError) as err:
            await ad.async_validate()
        assert err.value.kind == "protocol"
        assert seen == []
    finally:
        await foreign.close()


def group_card(uid: str, name: str, *members: str) -> str:
    lines = "".join(f"X-ADDRESSBOOKSERVER-MEMBER:urn:uuid:{m}\r\n" for m in members)
    return (
        f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\n"
        f"X-ADDRESSBOOKSERVER-KIND:group\r\n{lines}END:VCARD\r\n"
    )


def categories_of(result) -> dict[str, frozenset[str]]:
    from custom_components.voip_stack.pbx.contacts.vcard import cards_to_contacts

    contacts = cards_to_contacts(result.upserts, source_id="src", region="")
    return {c.remote_uid: c.categories for c in contacts}


@pytest.mark.parametrize("sync", [True, False])
async def test_group_categories_survive_member_edits_and_group_changes(make_server, sync):
    """Categories come from group cards, so a change in a book with groups is fetched in full."""
    fake = seeded(sync=sync)
    book = fake.books[CONTACTS]
    book.put("grp.vcf", group_card("grp", "Family", "a"))
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    assert categories_of(first)["a"] == {"Family"}

    # A member edit alone: the delta would carry no group card.
    book.put("a.vcf", vcard("a", "Alice 2", "+15550101"))
    edited = await ad.async_fetch(first.state)
    assert edited.full is True
    assert categories_of(edited)["a"] == {"Family"}

    # A group change reaches a member that did not change.
    book.put("grp.vcf", group_card("grp", "Family", "a", "b"))
    regrouped = await ad.async_fetch(edited.state)
    assert regrouped.full is True
    assert categories_of(regrouped)["b"] == {"Family"}

    # Nothing changed: still a cheap no-op.
    fake.multiget_hrefs.clear()
    quiet = await ad.async_fetch(regrouped.state)
    assert quiet.full is False and quiet.upserts == () and fake.multiget_hrefs == []

    # Removing the group card empties the category of every member.
    book.delete("grp.vcf")
    ungrouped = await ad.async_fetch(quiet.state)
    assert ungrouped.full is True
    assert categories_of(ungrouped)["a"] == frozenset()


async def test_books_without_group_cards_keep_syncing_incrementally(make_server):
    fake = seeded()
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    fake.books[CONTACTS].put("a.vcf", vcard("a", "Alice 2", "+15550101"))
    assert (await ad.async_fetch(first.state)).full is False


@pytest.mark.parametrize("sync", [True, False])
async def test_percent_encoding_mismatch_between_listing_and_multiget(make_server, sync):
    fake = seeded(sync=sync)
    fake.quote_listing = True
    fake.decode_multiget = True
    book = fake.books[CONTACTS]
    book.put("J\u00f6rg M.vcf", vcard("joerg", "J\u00f6rg", "+15550111"))
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    assert sorted(c.uid for c in first.upserts) == ["a", "b", "gone", "joerg"]

    book.put("J\u00f6rg M.vcf", vcard("joerg", "J\u00f6rg 2", "+15550111"))
    edited = await ad.async_fetch(first.state)
    assert [c.name for c in edited.upserts] == ["J\u00f6rg 2"]

    book.delete("J\u00f6rg M.vcf")
    gone = await ad.async_fetch(edited.state)
    assert gone.removed_uids == ("joerg",)


def contacts_state(result, key):
    return {k.rpartition("|")[2]: v for k, v in result.state.items() if k.startswith("http") and CONTACTS in k}[key]


async def test_multiget_miss_in_sync_mode_keeps_the_token_and_retries(make_server):
    fake = seeded()
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    fake.books[CONTACTS].put("c.vcf", vcard("c", "Cy", "+15550112"))
    fake.omit = {CONTACTS + "c.vcf"}
    missed = await ad.async_fetch(first.state)
    assert missed.upserts == ()
    assert contacts_state(missed, "token") == contacts_state(first, "token")
    assert contacts_state(missed, "ctag") == ""

    fake.omit = set()
    retried = await ad.async_fetch(missed.state)
    assert [c.uid for c in retried.upserts] == ["c"]
    assert contacts_state(retried, "token") != contacts_state(first, "token")
    quiet = await ad.async_fetch(retried.state)
    assert quiet.upserts == () and quiet.removed_uids == ()


async def test_multiget_miss_in_ctag_mode_keeps_the_ctag_empty_and_retries(make_server):
    fake = seeded(sync=False)
    ad, _ = await adapter(make_server, fake)
    first = await ad.async_fetch(None)
    fake.books[CONTACTS].put("c.vcf", vcard("c", "Cy", "+15550112"))
    fake.omit = {CONTACTS + "c.vcf"}
    missed = await ad.async_fetch(first.state)
    assert missed.upserts == () and contacts_state(missed, "ctag") == ""

    fake.omit = set()
    retried = await ad.async_fetch(missed.state)
    assert [c.uid for c in retried.upserts] == ["c"]
    assert contacts_state(retried, "ctag") != ""
