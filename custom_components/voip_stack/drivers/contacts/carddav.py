# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""CardDAV client: discovery (RFC 6764/6352) and one-way sync (RFC 6578 or ctag/etag)."""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from urllib.parse import unquote, urljoin, urlsplit
from xml.parsers import expat
from xml.sax.saxutils import escape

import aiohttp

from ...pbx.contacts.source import (
    AddressBookRef,
    SourceError,
    SourceInfo,
    SyncResult,
    origin_of,
)
from ...pbx.contacts.vcard import ParsedCard, parse_vcards

_LOGGER = logging.getLogger(__name__)

_DAV = "{DAV:}"
_CARD = "{urn:ietf:params:xml:ns:carddav}"
_CS = "{http://calendarserver.org/ns/}"
_NS = (
    'xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav" '
    'xmlns:CS="http://calendarserver.org/ns/"'
)
_XML_HEAD = '<?xml version="1.0" encoding="utf-8"?>'
_MULTIGET_CHUNK = 100
# A prior snapshot without EMAIL cannot be completed from a token or unchanged etags.
_CARD_SCHEMA = "2"
_MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 307, 308})

_DISCOVERY_PROPS = (
    "<D:resourcetype/><D:displayname/><D:supported-report-set/><CS:getctag/>"
    "<D:current-user-principal/><C:addressbook-home-set/>"
)


class _InvalidSyncToken(Exception):
    pass


@dataclass(slots=True)
class _Resp:
    href: str
    status: int | None
    props: dict[str, ET.Element] = field(default_factory=dict)

    def text(self, tag: str) -> str:
        node = self.props.get(tag)
        return (node.text or "").strip() if node is not None else ""

    def href_in(self, tag: str) -> str:
        node = self.props.get(tag)
        if node is None:
            return ""
        child = node.find(f"{_DAV}href")
        return (child.text or "").strip() if child is not None and child.text else ""

    @property
    def is_addressbook(self) -> bool:
        node = self.props.get(f"{_DAV}resourcetype")
        return node is not None and node.find(f"{_CARD}addressbook") is not None

    @property
    def supports_sync(self) -> bool:
        node = self.props.get(f"{_DAV}supported-report-set")
        return node is not None and any(
            el.tag == f"{_DAV}sync-collection" for el in node.iter()
        )


@dataclass(slots=True)
class _Part:
    full: bool
    cards: list[ParsedCard]
    removed: list[str]
    state: dict[str, str]
    # The collection held group cards at its last full fetch.
    groups: bool = False
    missed: frozenset[str] = frozenset()


def _status_code(text: str | None) -> int | None:
    parts = (text or "").split()
    if len(parts) >= 2 and parts[1].isdigit():
        return int(parts[1])
    return None


class _DtdFound(Exception):
    pass


def _raise_dtd(*_args: object) -> None:
    raise _DtdFound


def _parse_xml(data: bytes) -> ET.Element:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceError("protocol", "response is not UTF-8") from exc
    guard = expat.ParserCreate()
    guard.StartDoctypeDeclHandler = _raise_dtd
    guard.EntityDeclHandler = _raise_dtd
    try:
        guard.Parse(text, True)
    except _DtdFound as exc:
        raise SourceError("protocol", "response contains a DTD, which is not accepted") from exc
    except expat.ExpatError as exc:
        raise SourceError("protocol", "response is not valid XML") from exc
    try:
        return ET.fromstring(text)  # noqa: S314 - DTDs rejected above
    except ET.ParseError as exc:
        raise SourceError("protocol", "response is not valid XML") from exc


def _responses(root: ET.Element) -> list[_Resp]:
    out: list[_Resp] = []
    for node in root.iter(f"{_DAV}response"):
        href_node = node.find(f"{_DAV}href")
        if href_node is None or not (href_node.text or "").strip():
            continue
        status_node = node.find(f"{_DAV}status")
        resp = _Resp(
            (href_node.text or "").strip(),
            _status_code(status_node.text if status_node is not None else None),
        )
        for stat in node.findall(f"{_DAV}propstat"):
            code = _status_code((stat.findtext(f"{_DAV}status")) or "HTTP/1.1 200 OK")
            prop = stat.find(f"{_DAV}prop")
            if prop is None or code is None or not 200 <= code < 300:
                continue
            for child in prop:
                resp.props[child.tag] = child
        out.append(resp)
    return out


def _path(base: str, href: str) -> str:
    return urlsplit(urljoin(base, href)).path


def _norm_path(path: str) -> str:
    return unquote(path).rstrip("/")


class CardDavAdapter:
    """Read-only CardDAV source. The aiohttp session is injected by the caller."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        url: str,
        username: str,
        password: str,
        collections: tuple[str, ...] = (),
        verify_tls: bool = True,
        request_timeout: float = 30.0,
    ) -> None:
        self._session = session
        parts = urlsplit(url.strip())
        self._bad_url = (
            parts.scheme not in ("http", "https")
            or not parts.hostname
            or bool(parts.username or parts.password or "@" in parts.netloc)
        )
        self._url = url.strip()
        self._home_origin = ""
        if not self._bad_url:
            try:
                self._home_origin = self._origin_of(self._url)
            except SourceError:
                self._bad_url = True
        self._basic = aiohttp.encode_basic_auth(username, password)
        self._username = username
        self._password = password
        self._collections = tuple(collections)
        self._verify_tls = verify_tls
        self._timeout = aiohttp.ClientTimeout(total=request_timeout)
        self._digest_mode = False
        self._digests: dict[str, aiohttp.DigestAuthMiddleware] = {}

    # ------------------------------------------------------------------ HTTP
    @staticmethod
    def _origin_of(url: str) -> str:
        return origin_of(url)

    def _check_origin(self, url: str) -> str:
        """Only the configured origin may receive the account credentials."""
        origin = self._origin_of(url)
        if origin != self._home_origin:
            raise SourceError("protocol", "address book URL leaves the configured origin")
        return origin

    async def _send(
        self,
        method: str,
        url: str,
        body: str | None,
        depth: str | None,
    ) -> tuple[int, bytes, str]:
        """One request with auth, manual redirect following and error mapping."""
        if self._bad_url:
            raise SourceError("protocol", "url must be http or https")
        headers = {"Content-Type": "application/xml; charset=utf-8"}
        if depth is not None:
            headers["Depth"] = depth
        data = body.encode() if body is not None else None
        hops = 0
        while True:
            parts = urlsplit(url)
            origin = self._check_origin(url)
            for _attempt in range(2):
                kwargs: dict = {
                    "data": data,
                    "headers": headers,
                    "timeout": self._timeout,
                    "allow_redirects": False,
                }
                if not self._verify_tls:
                    kwargs["ssl"] = False
                if self._digest_mode:
                    kwargs["middlewares"] = (
                        self._digests.setdefault(
                            origin,
                            aiohttp.DigestAuthMiddleware(self._username, self._password),
                        ),
                    )
                else:
                    kwargs["headers"] = {**headers, "Authorization": self._basic}
                try:
                    async with self._session.request(method, url, **kwargs) as resp:
                        status = resp.status
                        payload = await resp.read()
                        challenges = resp.headers.getall("WWW-Authenticate", [])
                        location = resp.headers.get("Location", "")
                except (ssl.SSLError, aiohttp.ClientSSLError) as exc:
                    raise SourceError("tls", "TLS handshake or certificate failed") from exc
                except (aiohttp.InvalidURL, ValueError) as exc:
                    raise SourceError("protocol", "invalid url") from exc
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    raise SourceError("unreachable", "request timed out") from exc
                except aiohttp.ClientError as exc:
                    raise SourceError(
                        "unreachable", f"connection failed ({type(exc).__name__})"
                    ) from exc
                if (
                    status == 401
                    and not self._digest_mode
                    and any(c.lstrip().lower().startswith("digest") for c in challenges)
                ):
                    self._digest_mode = True
                    continue
                break
            if status == 401:
                raise SourceError("auth", "server rejected the credentials")
            if status in _REDIRECT_STATUSES and location:
                hops += 1
                target = urljoin(url, location)
                if hops > _MAX_REDIRECTS:
                    raise SourceError("protocol", "too many redirects")
                if parts.scheme == "https" and urlsplit(target).scheme != "https":
                    raise SourceError("protocol", "redirect would downgrade to http")
                url = target
                continue
            return status, payload, url

    @staticmethod
    def _expect(status: int, ok: tuple[int, ...] = (207,)) -> None:
        if status in ok:
            return
        if status in (401, 403):
            raise SourceError("auth", "access denied by server")
        raise SourceError("protocol", f"unexpected HTTP status {status}")

    async def _propfind(
        self, url: str, depth: str, props: str
    ) -> tuple[list[_Resp], str]:
        body = f"{_XML_HEAD}<D:propfind {_NS}><D:prop>{props}</D:prop></D:propfind>"
        status, payload, final = await self._send("PROPFIND", url, body, depth)
        self._expect(status)
        return _responses(_parse_xml(payload)), final

    # ------------------------------------------------------------- discovery
    async def async_validate(self) -> SourceInfo:
        found = await self._discover()
        return SourceInfo(tuple(AddressBookRef(url, name) for url, name in found))

    async def _discover(self) -> list[tuple[str, str]]:
        start = self._url
        responses: list[_Resp] | None = None
        base = start
        if urlsplit(start).path in ("", "/"):
            well_known = urljoin(start, "/.well-known/carddav")
            status, payload, final = await self._send(
                "PROPFIND", well_known, self._body(), "0"
            )
            if status == 207:
                responses, base = _responses(_parse_xml(payload)), final
            elif status in (401, 403):
                self._expect(status)
        if responses is None:
            responses, base = await self._propfind(start, "0", _DISCOVERY_PROPS)
        first = self._self_resp(responses)
        if first is None:
            raise SourceError("protocol", "empty discovery response")
        if first.is_addressbook:
            return [(base, self._name(first, base))]

        principal = urljoin(base, first.href_in(f"{_DAV}current-user-principal")) if first.href_in(
            f"{_DAV}current-user-principal"
        ) else base
        home = principal
        if principal != base or not first.href_in(f"{_CARD}addressbook-home-set"):
            self._check_origin(principal)
            presp, pbase = await self._propfind(principal, "0", _DISCOVERY_PROPS)
            pfirst = self._self_resp(presp)
            if pfirst is not None:
                if pfirst.is_addressbook:
                    return [(pbase, self._name(pfirst, pbase))]
                home_href = pfirst.href_in(f"{_CARD}addressbook-home-set")
                home = urljoin(pbase, home_href) if home_href else pbase
        else:
            home = urljoin(base, first.href_in(f"{_CARD}addressbook-home-set"))

        self._check_origin(home)
        listing, lbase = await self._propfind(home, "1", _DISCOVERY_PROPS)
        out = [
            (urljoin(lbase, r.href), self._name(r, r.href))
            for r in listing
            if r.is_addressbook
        ]
        if not out:
            raise SourceError("protocol", "no address books found")
        for coll_url, _name in out:
            self._check_origin(coll_url)
        return out

    @staticmethod
    def _body() -> str:
        return f"{_XML_HEAD}<D:propfind {_NS}><D:prop>{_DISCOVERY_PROPS}</D:prop></D:propfind>"

    @staticmethod
    def _self_resp(responses: list[_Resp]) -> _Resp | None:
        return responses[0] if responses else None

    @staticmethod
    def _name(resp: _Resp, base: str) -> str:
        name = resp.text(f"{_DAV}displayname")
        if name:
            return name
        return unquote(urlsplit(urljoin(base, resp.href)).path.rstrip("/").rsplit("/", 1)[-1])

    # ------------------------------------------------------------------ fetch
    async def async_fetch(self, state: Mapping[str, str] | None) -> SyncResult:
        urls = [urljoin(self._url, c) for c in self._collections]
        if not urls:
            urls = [u for u, _ in await self._discover()]
        prior_all = dict(state or {})
        known = {k.rpartition("|")[0] for k in prior_all}
        force_full = not prior_all or not known <= set(urls)

        parts: list[_Part] = []
        for url in urls:
            prior = None if force_full else self._prior_for(url, prior_all)
            parts.append(await self._fetch_collection(url, prior))
        # Categories come from group cards. A delta that changes anything in a
        # book that has (or just gained) group cards cannot be folded in alone,
        # so that collection is fetched in full.
        for i, part in enumerate(parts):
            if (
                not part.full
                and (part.cards or part.removed)
                and (part.groups or any(c.is_group for c in part.cards))
            ):
                parts[i] = await self._fetch_collection(urls[i], None)
        if any(p.full for p in parts) and not all(p.full for p in parts):
            for i, part in enumerate(parts):
                if not part.full:
                    parts[i] = await self._fetch_collection(urls[i], None)

        cards: list[ParsedCard] = []
        removed: list[str] = []
        new_state: dict[str, str] = {}
        kept: dict[str, None] = {}
        for url, part in zip(urls, parts, strict=True):
            cards.extend(part.cards)
            removed.extend(part.removed)
            new_state.update(part.state)
            # One card the server lists but cannot hand over neither erases the
            # stored contact and its local choices nor holds back the others.
            # Without an etag the next sync asks for it again.
            known = self._load(prior_all.get(f"{url}|uids")) if part.full and part.missed else {}
            if held := {path: known[path] for path in sorted(part.missed) if path in known}:
                new_state[f"{url}|uids"] = json.dumps(self._load(part.state[f"{url}|uids"]) | held, sort_keys=True)
                kept.update(dict.fromkeys(held.values()))
        upserted = {c.uid for c in cards}
        return SyncResult(
            full=all(p.full for p in parts),
            upserts=tuple(cards),
            removed_uids=tuple(dict.fromkeys(u for u in removed if u not in upserted)),
            state=new_state,
            kept_uids=tuple(uid for uid in kept if uid not in upserted),
        )

    @staticmethod
    def _prior_for(url: str, state: Mapping[str, str]) -> dict[str, str] | None:
        if state.get(f"{url}|schema") != _CARD_SCHEMA:
            return None
        keys = {s: f"{url}|{s}" for s in ("token", "ctag", "etags", "uids", "groups")}
        if not all(k in state for k in (keys["etags"], keys["uids"])):
            return None
        return {s: state.get(k, "") for s, k in keys.items()}

    async def _fetch_collection(self, url: str, prior: dict[str, str] | None) -> _Part:
        responses, final = await self._propfind(url, "0", _DISCOVERY_PROPS)
        info = self._self_resp(responses)
        if info is None:
            raise SourceError("protocol", "empty collection response")
        if info.supports_sync:
            return await self._via_sync(url, final, info, prior)
        return await self._via_ctag(url, final, info, prior)

    def _make_state(
        self,
        url: str,
        token: str,
        ctag: str,
        etags: dict[str, str],
        uids: dict[str, str],
        groups: bool = False,
    ) -> dict[str, str]:
        return {
            f"{url}|schema": _CARD_SCHEMA,
            f"{url}|token": token,
            f"{url}|ctag": ctag,
            f"{url}|etags": json.dumps(etags, sort_keys=True),
            f"{url}|uids": json.dumps(uids, sort_keys=True),
            f"{url}|groups": "1" if groups else "",
        }

    @staticmethod
    def _had_groups(full: bool, prior: dict[str, str] | None, cards: list[ParsedCard]) -> bool:
        """Whether the collection holds group cards: recomputed on a full fetch."""
        if full or prior is None:
            return any(c.is_group for c in cards)
        return bool(prior.get("groups"))

    @staticmethod
    def _load(text: str | None) -> dict[str, str]:
        """Saved per-resource maps, keyed by the normalised path."""
        try:
            value = json.loads(text or "{}")
        except ValueError:
            return {}
        if not isinstance(value, dict):
            return {}
        return {_norm_path(str(k)): str(v) for k, v in value.items()}

    async def _via_sync(
        self, url: str, base: str, info: _Resp, prior: dict[str, str] | None
    ) -> _Part:
        token = (prior or {}).get("token", "")
        try:
            root = await self._sync_report(base, token)
        except _InvalidSyncToken:
            token = ""
            root = await self._sync_report(base, "")
        full = not token
        etags = {} if full or prior is None else self._load(prior["etags"])
        uids = {} if full or prior is None else self._load(prior["uids"])
        coll_path = _norm_path(urlsplit(base).path)

        changed: list[str] = []
        removed: list[str] = []
        for resp in _responses(root):
            path = _path(base, resp.href)
            key = _norm_path(path)
            if key == coll_path or path.endswith("/"):
                continue
            if resp.status == 404:
                etags.pop(key, None)
                uid = uids.pop(key, None)
                if uid:
                    removed.append(uid)
            elif resp.status is None or resp.status < 400:
                etags[key] = resp.text(f"{_DAV}getetag")
                changed.append(path)
        new_token = (root.findtext(f"{_DAV}sync-token") or "").strip()
        cards, missed = await self._collect(base, changed, etags, uids, removed)
        groups = self._had_groups(full, prior, cards)
        # A card the server did not hand over must come back: keep the old
        # token (the next report lists it again) and leave the ctag empty.
        state = self._make_state(
            url,
            token if missed else new_token,
            "" if missed else info.text(f"{_CS}getctag"),
            etags,
            uids,
            groups,
        )
        return _Part(full, cards, [] if full else removed, state, groups, missed)

    async def _via_ctag(
        self, url: str, base: str, info: _Resp, prior: dict[str, str] | None
    ) -> _Part:
        ctag = info.text(f"{_CS}getctag")
        if prior is not None and ctag and prior.get("ctag") == ctag:
            return _Part(
                False,
                [],
                [],
                self._make_state(
                    url,
                    "",
                    ctag,
                    self._load(prior["etags"]),
                    self._load(prior["uids"]),
                    bool(prior.get("groups")),
                ),
                bool(prior.get("groups")),
            )
        listing, lbase = await self._propfind(base, "1", "<D:getetag/>")
        coll_path = _norm_path(urlsplit(base).path)
        current: dict[str, str] = {}
        raw: dict[str, str] = {}
        for resp in listing:
            path = _path(lbase, resp.href)
            key = _norm_path(path)
            if key == coll_path or path.endswith("/"):
                continue
            current[key] = resp.text(f"{_DAV}getetag")
            raw[key] = path
        full = prior is None
        old = {} if prior is None else self._load(prior["etags"])
        uids = {} if prior is None else self._load(prior["uids"])
        removed = [uids.pop(p) for p in list(old) if p not in current and p in uids]
        changed = [raw[p] for p, e in current.items() if full or old.get(p) != e or not e]
        etags = dict(current)
        cards, missed = await self._collect(base, changed, etags, uids, removed)
        groups = self._had_groups(full, prior, cards)
        state = self._make_state(url, "", "" if missed else ctag, etags, uids, groups)
        return _Part(full, cards, [] if full else removed, state, groups, missed)

    async def _collect(
        self,
        base: str,
        paths: list[str],
        etags: dict[str, str],
        uids: dict[str, str],
        removed: list[str],
    ) -> tuple[list[ParsedCard], frozenset[str]]:
        """Multiget `paths`; update etags/uids in place; queue replaced uids as removed.

        Returns the cards and paths of requested resources that came back missing
        or malformed. An explicit error status for a resource is not a miss: it
        is gone, and the next report says so.
        """
        fetched, gone = await self._multiget(base, paths)
        cards: list[ParsedCard] = []
        missed: set[str] = set()
        for path in paths:
            key = _norm_path(path)
            got = fetched.get(key)
            if not got:
                etags.pop(key, None)
                if key not in gone:
                    missed.add(key)
                continue
            card_list, etag = got
            for card in card_list:
                cards.append(replace(card, etag=etag or etags.get(key, "")))
            old_uid = uids.get(key)
            if old_uid and old_uid != card_list[0].uid:
                removed.append(old_uid)
            uids[key] = card_list[0].uid
            if etag:
                etags[key] = etag
        return cards, frozenset(missed)

    async def _sync_report(self, base: str, token: str) -> ET.Element:
        body = (
            f"{_XML_HEAD}<D:sync-collection {_NS}><D:sync-token>{escape(token)}</D:sync-token>"
            "<D:sync-level>1</D:sync-level><D:prop><D:getetag/></D:prop></D:sync-collection>"
        )
        status, payload, _ = await self._send("REPORT", base, body, "1")
        if status in (403, 409) and b"valid-sync-token" in payload:
            raise _InvalidSyncToken
        self._expect(status)
        return _parse_xml(payload)

    async def _multiget(
        self, base: str, paths: list[str]
    ) -> tuple[dict[str, tuple[list[ParsedCard], str]], set[str]]:
        """Cards by normalised path, and the paths the server answered with an error."""
        out: dict[str, tuple[list[ParsedCard], str]] = {}
        gone: set[str] = set()
        for i in range(0, len(paths), _MULTIGET_CHUNK):
            chunk = paths[i : i + _MULTIGET_CHUNK]
            hrefs = "".join(f"<D:href>{escape(p)}</D:href>" for p in chunk)
            body = (
                f"{_XML_HEAD}<C:addressbook-multiget {_NS}><D:prop><D:getetag/>"
                f"<C:address-data/></D:prop>{hrefs}</C:addressbook-multiget>"
            )
            status, payload, _ = await self._send("REPORT", base, body, "1")
            self._expect(status)
            for resp in _responses(_parse_xml(payload)):
                key = _norm_path(_path(base, resp.href))
                if resp.status is not None and resp.status >= 400:
                    gone.add(key)
                    continue
                data = resp.props.get(f"{_CARD}address-data")
                if data is None or not (data.text or "").strip():
                    continue
                cards, errors = parse_vcards(data.text or "")
                if errors:
                    _LOGGER.debug("Skipped %d malformed vCard entries", len(errors))
                if cards:
                    out[key] = (list(cards), resp.text(f"{_DAV}getetag"))
        return out, gone
