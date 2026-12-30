# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Optional read-only LDAP listener over the canonical HA phone directory."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, replace
from itertools import chain
import logging
import secrets
import ssl
import unicodedata
from urllib.parse import quote

from ldap3.core.exceptions import LDAPInvalidDnError
from ldap3.utils.dn import escape_rdn

from ...core.task_cleanup import async_wait_for_cleanup, run_cleanup
from ...core.task_runtime import create_deferred_task
from ...core.utilities import ldap_codec as codec
from ...core.utilities.ldap_dn import name_key, parse_name, parse_name_key
from ...pbx.contacts.book import ContactBook, esp_contact_budget, ldap_contact_uid, linked_contact_id
from ...pbx.contacts.model import MANUAL_SOURCE, valid_photo_id
from ...pbx.contacts.numbers import dialable
from ...pbx.plan.phone_directory import PhoneDirectory
from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.roster import RosterEntry

_LOGGER = logging.getLogger(__name__)
DEFAULT_BASE_DN = "ou=phonebook,dc=voip"
_CATEGORIES = ("esphome", "sip_account", "browser", "contact", "automation", "group", "service")
_ALIASES = {"commonname": "cn", "surname": "sn", "userid": "uid", "2.5.4.3": "cn", "2.5.4.20": "telephonenumber"}
_KNOWN = {"objectclass", "uid", "cn", "sn", "givenname", "displayname", "telephonenumber", "mobile", "homephone",
          "voipservice", "voipsipaccount", "voipnumberlabel", "voippreferrednumber", "voipquickdialposition", "labeleduri", "ou", "description", "businesscategory", "supportedldapversion", "namingcontexts",
          "supportedcontrol", "supportedextension", "supportedsaslmechanisms"}
_OPERATIONAL = {"supportedldapversion", "namingcontexts", "supportedcontrol", "supportedextension", "supportedsaslmechanisms"}
_RESPONSES = {"modifyRequest": "modifyResponse", "addRequest": "addResponse", "delRequest": "delResponse",
              "modDNRequest": "modDNResponse", "compareRequest": "compareResponse", "extendedReq": "extendedResp"}
Authenticate = Callable[[str, bytes], Awaitable[object | None]]
_UNRANKED = 1 << 30  # A manual row the book no longer ranks sorts after every ranked one.


@dataclass(frozen=True, slots=True)
class Limits:
    connections: int = 32
    searches_per_connection: int = 4
    results: int = 256
    bind_seconds: float = 5.0
    frame_seconds: float = 10.0
    search_seconds: float = 3.0
    write_seconds: float = 5.0
    cursors_per_connection: int = 4
    cursor_seconds: float = 60.0


def _attribute(name: str) -> str:
    name = name.casefold()
    return _ALIASES.get(name, name)


def _normal(value: bytes, attribute: str, exact: bool = False) -> str | None:
    try:
        text = unicodedata.normalize("NFKC", value.decode("utf-8"))
    except UnicodeDecodeError:
        return None
    if exact or attribute == "labeleduri":
        return text
    text = " ".join(text.casefold().split())
    if attribute in {"telephonenumber", "mobile", "homephone"}:
        text = text.replace(" ", "").replace("-", "")
    return text


def _directory_filter(query: codec.Filter, book: ContactBook, viewer: str) -> codec.Filter:
    """Resolve phone equality once per query, before walking the visible rows."""
    if query.children:
        children = tuple(_directory_filter(child, book, viewer) for child in query.children)
        return replace(query, children=children) if children != query.children else query
    if query.operation == "equalityMatch" and _attribute(query.attribute) == "telephonenumber":
        number = _normal(query.value, "telephonenumber")
        if number and number.removeprefix("+").isdecimal() and (match := book.listed_number(number, viewer)):
            _, raw = match
            value = dialable(raw).encode()
            if value and value != query.value:
                return replace(query, value=value)
    return query


def matches(filter: codec.Filter, attributes: dict[str, tuple[bytes, ...]]) -> bool | None:
    """Evaluate LDAP's TRUE/FALSE/Undefined semantics without regex backtracking."""
    operation = filter.operation
    if operation in {"and", "or"}:
        values = [matches(child, attributes) for child in filter.children]
        if operation == "and":
            return False if False in values else None if None in values else True
        return True if True in values else None if None in values else False
    if operation == "not":
        result = matches(filter.children[0], attributes)
        return None if result is None else not result
    attribute = _attribute(filter.attribute)
    if attribute in codec.PHOTO_ATTRIBUTES:
        # JPEG values have no text matching rule.
        return attribute in attributes if operation == "present" else None
    if attribute not in _KNOWN:
        return None
    values = attributes.get(attribute, ())
    if operation == "present":
        return bool(values)
    exact = False
    if operation == "extensibleMatch":
        if filter.dn_attributes or filter.matching_rule not in {"", "caseIgnoreMatch", "2.5.13.2", "caseExactMatch", "2.5.13.5", "telephoneNumberMatch", "2.5.13.20"}:
            return None
        exact = filter.matching_rule in {"caseExactMatch", "2.5.13.5"}
        operation = "equalityMatch"
    if operation in {"greaterOrEqual", "lessOrEqual"}:
        # These directory attributes advertise equality/substring matching,
        # not an ordering rule. LDAP specifies Undefined for such assertions.
        return None
    if operation == "substringFilter":
        parts = [(name, _normal(value, attribute)) for name, value in filter.substrings]
        if any(value is None for _, value in parts):
            return None
        for value in values:
            text = _normal(value, attribute)
            if text is None:
                continue
            position, accepted = 0, True
            for kind, part in parts:
                if kind == "initial":
                    accepted = text.startswith(part)
                    position = len(part)
                elif kind == "final":
                    accepted = text.endswith(part) and len(text) - len(part) >= position
                else:
                    index = text.find(part, position)
                    accepted = index >= 0
                    position = index + len(part)
                if not accepted:
                    break
            if accepted:
                return True
        return False
    assertion = _normal(filter.value, attribute, exact)
    if assertion is None:
        return None
    return any(_normal(value, attribute, exact) == assertion for value in values)


def _esp_choices_fit(accounts, numbers):
    """Match the two bounded attributes and the firmware's packed choice buffer."""
    if len(accounts) > 16 or len(numbers) > 16:
        return False
    size = 0
    for target, label in (*accounts, *numbers):
        if not target or len(target) > 128 or len(label) > 64:
            return False
        size += 3 + len(target) + len(label)
    return size <= 1024


class LdapDirectoryServer:
    """One optional listener, with no credential store, polling or media owner."""

    def __init__(self, directory: PhoneDirectory, authenticate_callback: Authenticate, *,
                 base_dn: str = DEFAULT_BASE_DN, allow_anonymous: bool = False,
                 uri_for: Callable[[RosterEntry], str] | None = None, limits: Limits | None = None,
                 authorize_callback=None, owner_callback=None, fault_callback=None,
                 contact_book: Callable[[], ContactBook | None] | None = None,
                 number_uri: Callable[[str], str] | None = None,
                 esp_reserve_for: Callable[[object], int | None] | None = None,
                 viewer_for: Callable[[str], str] | None = None,
                 quick_for=None, quick_revision=None,
                 photo_uri: Callable[[str], str] | None = None,
                 photo_read: Callable[[str, tuple[str, str], str], Awaitable[bytes | None]] | None = None) -> None:
        self.directory = directory
        self.contact_book = contact_book
        self.number_uri = number_uri
        # A contact photo's absolute URL, published as a second labeledURI value.
        self.photo_uri = photo_uri
        self.photo_read = photo_read
        self._photos: dict[str, tuple[tuple[str, str], str]] = {}
        self.esp_reserve_for = esp_reserve_for
        self.viewer_for = viewer_for
        self.quick_for = quick_for
        self.quick_revision = quick_revision
        self.authenticate = authenticate_callback
        self.authorize = authorize_callback
        self.owner_current = owner_callback
        self.fault_callback = fault_callback
        self._record_generation = None
        self._directory_records = ()
        self.record_faults = {}
        self.base_dn = base_dn
        self._base_key = parse_name_key(base_dn)
        if not self._base_key:
            raise ValueError("A directory base DN is required")
        self.allow_anonymous = allow_anonymous
        self.uri_for = uri_for
        self.limits = limits or Limits()
        self._listener: asyncio.Server | None = None
        self._connections: set[_Connection] = set()
        self._lifecycle = asyncio.Lock()
        self._closing = True
        self.starttls_context = None

    @property
    def port(self) -> int | None:
        return self._listener.sockets[0].getsockname()[1] if self._listener and self._listener.sockets else None

    async def async_start(self, host: str, port: int, *, ssl_context: ssl.SSLContext | None = None,
                          starttls_context: ssl.SSLContext | None = None) -> None:
        async with self._lifecycle:
            if self._listener is not None:
                return
            options = {"ssl": ssl_context, "limit": codec.MAX_PDU_BYTES + 1}
            if ssl_context is not None:
                options["ssl_handshake_timeout"] = self.limits.bind_seconds
            self._listener = await asyncio.start_server(self._connected, host, port, **options)
            self.starttls_context = starttls_context
            self._closing = False

    async def async_close(self) -> None:
        async with self._lifecycle:
            self._closing = True
            listener, self._listener = self._listener, None
            if listener is not None:
                listener.close()
                listener.close_clients()  # Includes implicit-TLS handshakes not accepted yet.
            # Python 3.14's Server.wait_closed also waits for client transports.
            # Release our owned streams and tasks before awaiting that barrier.
            async def close_connections() -> None:
                try:
                    results = await asyncio.gather(*(connection.close() for connection in tuple(self._connections)),
                        return_exceptions=True)
                    errors = [result for result in results if isinstance(result, BaseException)]
                    if len(errors) == 1:
                        raise errors[0]
                    if errors:
                        raise BaseExceptionGroup("LDAP connection shutdown failed", errors)
                finally:
                    if listener is not None:
                        await listener.wait_closed()

            await run_cleanup(close_connections, name="voip-ldap-stop")

    async def async_revoke_endpoint(self, endpoint_id: str, *, username: str = "") -> None:
        """Revoke active and, when username is supplied, pending authentications."""
        targets = [connection for connection in self._connections
                   if (endpoint_id and connection.endpoint_id == endpoint_id) or
                   (username and connection.bind_username.casefold() == username.casefold())]
        await asyncio.gather(*(connection.close() for connection in targets))

    def _connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing or len(self._connections) >= self.limits.connections:
            writer.close()
            return
        connection = _Connection(self, reader, writer)
        self._connections.add(connection)
        try:
            connection._task = create_deferred_task(connection.run(), name="voip-ldap-client")
        except BaseException:
            self._connections.discard(connection)
            writer.close()
            raise
        connection._task.add_done_callback(lambda task: self._finished_connection(connection, task))

    def _finished_connection(self, connection, task) -> None:
        self._connections.discard(connection)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("LDAP connection stopped (%s)", type(task.exception()).__name__)

    def directory_state(self) -> tuple[int, int]:
        """What cached records and paging cursors key on."""
        return self.directory.generation, self.directory.contact_generation

    def username(self, bind_dn: str) -> str:
        return self._bind_identity(bind_dn)[0]

    def _bind_identity(self, bind_dn: str) -> tuple[str, bool]:
        """One account can serve both an ESP directory and a full desk phone."""
        # Account-name shorthand remains useful to ordinary SIP phones. The
        # published Bind DN is uid=<SIP username>,ou=accounts,<directory base>.
        if ("=" not in bind_dn and bind_dn and len(bind_dn.encode()) <= 64
                and not any(ord(char) < 32 or ord(char) == 127 for char in bind_dn)):
            return bind_dn, False
        groups = parse_name(bind_dn)
        key = name_key(groups)
        if (len(groups) != len(self._base_key) + 2 or len(groups[0]) != 1
                or groups[0][0][0] != "uid" or key[1] not in {(("ou", "accounts"),), (("ou", "espbooks"),)}
                or key[2:] != self._base_key):
            raise ValueError("Unknown Bind identity")
        return groups[0][0][1], key[1] == (("ou", "espbooks"),)

    def records(self) -> Iterable[tuple[str, dict[str, tuple[bytes, ...]]]]:
        for dn, attributes, _rank in self.ranked_records():
            yield dn, attributes

    def ranked_records(self, viewer="", *, quick_only=False, ordered=None, choices_for=None) -> Iterable[tuple[str, dict[str, tuple[bytes, ...]], int | None]]:
        """Every record with its share rank: None for internal rows."""
        self.validate_records()
        base_attributes = {"objectclass": (b"top", b"organizationalUnit")}
        for attribute, value in parse_name(self.base_dn)[0]:
            if attribute == "ou":
                base_attributes["ou"] = (value.encode(),)
        yield self.base_dn, base_attributes, None
        for category in _CATEGORIES:
            yield f"ou={category},{self.base_dn}", {"objectclass": (b"top", b"organizationalUnit"), "ou": (category.encode(),)}, None
        extras = {}
        if choices_for is not None:
            # Join before a per-number favorite replaces the directory uid.
            wanted = {(item["key"].startswith("c"), item["id"]) for item in ordered} if ordered is not None else None
            targets = {self._contact_dns.get(contact) for contact, _ in self._links.values()}
            rows = [(dn, attrs, rank) for dn, attrs, rank, viewers, quick, key in self._directory_records
                    if (not viewers or viewer in viewers)
                    and (dn in self._links or dn in targets or (key in wanted if wanted is not None else quick))]
            extras, _ = self._choice_rows(rows, viewer, choices_for, True, favorites=True)
        if ordered is not None:
            yield from self._ordered_rows(ordered, viewer, extras)
            return
        for dn, attributes, rank, viewers, quick, _key in self._directory_records:
            if (not viewers or viewer in viewers) and (not quick_only or quick):
                yield dn, extras.get(dn, attributes), rank

    def _ordered_rows(self, ordered, viewer, extras):
        """Apply one line's order to authorized records without modifying the shared cache."""
        from ..contacts.quick import token

        records = {key: (dn, extras.get(dn, attrs)) for dn, attrs, _, viewers, _, key in self._directory_records
                   if not viewers or viewer in viewers}
        for item in ordered:
            external = item["key"].startswith("c")
            original = records.get((external, item["id"]))
            if not original:
                continue
            dn, attrs = original
            if external:
                # A contact can supply two keys. An extension keeps its SIP username as uid.
                uid = "c" + token(item["key"])[:20]
                dn = f"uid={uid},ou=contact,{self.base_dn}"
                attrs = {**attrs, "uid": (uid.encode(),)}
                if number := item.get("number"):
                    if not self.number_uri:
                        continue
                    uri = self.number_uri(number)
                    if not uri:
                        continue
                    attrs["telephonenumber"] = (number.encode(),)
                    attrs["labeleduri"] = (uri.encode(), *(v for v in attrs.get("labeleduri", ()) if v.endswith(b" photo")))
                try:
                    self._check_bounds(dn, attrs)
                except ValueError:
                    continue
            yield dn, attrs, None

    def validate_records(self):
        """Validate one immutable directory generation and notify its HA owner once."""
        generation = self.directory.generation
        key = (generation, self.directory.contact_generation)
        # A stale snapshot must never refill the cache before a delayed rebuild.
        current = True
        if self._record_generation == key:
            return self.record_faults
        from ..contacts.projection import listed_row, public_number_choices
        from ..contacts.runtime import is_ranked_row

        book = self.contact_book() if self.contact_book is not None else None
        records, faults = [], {}
        self._links = {}
        self._contact_dns = {}
        self._labels = {}
        self._photos.clear()
        for entry in self.directory.snapshot():
            if not self.directory.listing_current(entry):
                current = False
                continue
            if not entry.enabled or (not entry.visible_to and not entry.metadata.get("directory_shared", True)):
                continue
            entry = listed_row(entry, book)
            if entry is None:
                continue
            try:
                record = self._record(entry)
            except (ValueError, UnicodeError, LDAPInvalidDnError):
                faults[entry.reference.endpoint_id or entry.id] = entry.display_name
                continue
            if record is None:
                continue
            rank = None
            if entry.linked_contact_id:
                self._links[record[0]] = (entry.linked_contact_id, entry.reference.endpoint_id)
            if is_ranked_row(entry):
                self._contact_dns[entry.id] = record[0]
                rank = book.share_rank(entry.id) if book is not None else None
                if rank is None:
                    rank = _UNRANKED
            records.append((*record, rank, entry.visible_to, entry.metadata.get("quick_dial", True),
                            (bool(entry.metadata.get("contact_source")), entry.id)))
        if book is not None:
            records.extend(self._remote_records(book))
            for contact, _ in book.directory_contacts():
                if contact.source_id == MANUAL_SOURCE:
                    dn = self._contact_dns.get(contact.id)
                else:
                    dn = f"uid={ldap_contact_uid(contact)},ou=contact,{self.base_dn}"
                if dn and contact.numbers:
                    # Only explicit, public preferences may cause a one-touch call.
                    choices = public_number_choices(contact)
                    preferred = next((value.encode() for value, _, selected in choices if selected), b"")
                    self._labels[dn] = {value: kind for value, kind, _ in choices}, preferred
        self._directory_records = tuple(records)
        self._record_generation = key if current else None
        self.record_faults = faults
        if self.fault_callback is not None:
            self.fault_callback(generation, faults)
        return faults

    def browse_records(self, viewer, *, own="", labels=False):
        """Join only visible records, before filtering or paging. Never group favorites."""
        self.validate_records()
        # A paged search should retain only actual joins, never a second
        # directory of every customer and every number label.
        merged, omitted = {}, set()
        if self._links:
            targets = {self._contact_dns.get(contact) for contact, _ in self._links.values()}
            linked = [(dn, attrs, rank) for dn, attrs, rank, viewers, _, _key in self._directory_records
                      if (dn in self._links or dn in targets) and (not viewers or viewer in viewers)]
            merged, omitted = self._choice_rows(linked, viewer, own, labels)
        for dn, attrs, rank in self.ranked_records(viewer):
            if dn in omitted:
                continue
            if dn in merged:
                attrs = merged[dn]
            elif labels and dn in self._labels:
                attrs, _ = self._choice_data(dn, attrs, (), own, labels, False)
            yield dn, attrs, rank

    def _choice_rows(self, rows, viewer, own, labels, *, favorites=False):
        """Keep each favorite's dial target and BLF identity while sharing the browse choices."""
        visible = {dn for dn, _, _ in rows}
        accounts = {}
        first_line = {}
        book = self.contact_book() if self.contact_book else None
        for dn, attrs, _ in rows:
            if dn not in self._links:
                continue
            contact, endpoint = self._links[dn]
            target = self._contact_dns.get(contact)
            if target in visible:
                accounts.setdefault(target, []).append((dn, attrs, endpoint))
            elif book and endpoint != own and book.group_lines(contact, viewer):
                # ESP includes the base SIP route when there are no number
                # labels. Send only its alternatives, never a private contact.
                anchor = first_line.setdefault(contact, dn)
                if favorites or anchor != dn:
                    accounts.setdefault(anchor, []).append((dn, attrs, endpoint))

        merged = {}
        omitted = set()
        for dn, attrs, _ in rows:
            group = accounts.get(dn, ())
            if not group and not (labels and dn in self._labels):
                continue
            data, fits = self._choice_data(dn, attrs, group, own, labels, favorites)
            merged[dn] = data
            if not fits:
                continue
            if favorites:
                extra = {key: data[key] for key in ("voipnumberlabel", "voipsipaccount", "voippreferrednumber")
                         if key in data}
                for key, line, endpoint in group:
                    if endpoint == own:
                        continue
                    enriched = {**line, **extra}
                    try:
                        self._check_bounds(key, enriched)
                    except ValueError:
                        continue
                    merged[key] = enriched
            else:
                omitted.update(key for key, _, _ in group)
        return merged, omitted

    def _choice_data(self, dn, attrs, group, own, labels, favorites):
        """Return the published attributes and whether the linked lines fit."""
        data = attrs.copy()
        numbers = attrs.get("telephonenumber", ())
        kinds, preferred = self._labels.get(dn, ({}, b""))
        routes = [(account["uid"][0], account.get("telephonenumber", (b"",))[0])
                  for _, account, endpoint in group if not own or own != endpoint]
        labeled = [(number.encode(), kinds[number].encode()) for value in numbers
                   if (number := dialable(value.decode())) in kinds] if labels else []
        budget = routes
        if dn in self._links and group and not favorites:
            budget = [*routes, (attrs["uid"][0], attrs.get("telephonenumber", (b"",))[0])]
        if not _esp_choices_fit(budget, labeled):
            # Keep accounts individually reachable and retain the primary URI.
            return ({**attrs, "telephonenumber": numbers[:16]} if numbers else attrs), False
        if labeled:
            data["voipnumberlabel"] = tuple(label + b" " + number for number, label in labeled)
            if preferred and any(number == preferred for number, _ in labeled):
                data["voippreferrednumber"] = (preferred,)
        if routes:
            data["voipsipaccount"] = tuple(
                (quote(user, safe="").encode() + b" " + extension).rstrip() for user, extension in routes)
        try:
            self._check_bounds(dn, data)
        except ValueError:
            return attrs, False
        return data, True

    def _remote_records(self, book):
        """Shared remote contacts, in share order. A bad one is skipped, never a fault."""
        from ..contacts.projection import publishable_target, remote_numbers

        for rank, (contact, viewers) in enumerate(book.directory_contacts()):
            if contact.source_id == MANUAL_SOURCE or not (target := publishable_target(contact)):
                continue
            number, sip_uri = target
            name = contact.display_name()
            if any(ord(char) < 32 or ord(char) == 127 for char in name):
                continue  # The roster refuses these names too.
            uid = ldap_contact_uid(contact)
            attributes = {"objectclass": (b"top", b"organizationalRole", b"uidObject", b"labeledURIObject"),
                          "uid": (uid.encode(),), "cn": (name.encode(),),
                          "displayname": (name.encode(),), "ou": (b"contact",)}
            given, _, surname = name.rpartition(" ")
            attributes["givenname"] = ((given or name).encode(),)
            attributes["sn"] = ((surname or name).encode(),)
            numbers = remote_numbers(contact)
            if numbers:
                attributes["telephonenumber"] = tuple(value.encode() for value in numbers)
            uri = sip_uri or (self.number_uri(number) if self.number_uri is not None else "")
            dn = f"uid={uid},ou=contact,{self.base_dn}"
            self._contact_extras(attributes, uri, contact.photo, contact.categories,
                                 dn, (contact.source_id, contact.id))
            try:
                self._check_bounds(dn, attributes)
            except ValueError:
                _LOGGER.debug("Skipping a contact record over its byte budget")
                continue
            if linked := linked_contact_id(contact):
                self._contact_dns[linked] = dn
            yield dn, attributes, rank, viewers, contact.quick_dial, (True, uid)

    def _contact_extras(self, attributes, uri, photo, categories, dn, reference):
        """``labeledURI`` (the dial URI first, then the photo link) and ``businessCategory``.

        Without a photo or categories the record is exactly what it was before.
        """
        link = ""
        if photo and valid_photo_id(photo):
            if self.photo_read is not None:
                self._photos[dn] = (reference, photo)
            if self.photo_uri is not None:
                link = self.photo_uri(photo)
        if len(link.encode()) > 512:
            link = ""
        values = tuple(value.encode() for value in (uri, f"{link} photo" if link else "") if value)
        if values:
            attributes["labeleduri"] = values
        names = sorted({text for item in categories or () if (text := str(item).strip())})
        # Keep whole UTF-8 categories within the ESP directory budget.
        remaining = 256
        labels = []
        for name in names:
            value = name.encode()
            if len(value) <= min(64, remaining):
                labels.append(value)
                remaining -= len(value) + 1
                if len(labels) == 16:
                    break
        if labels:
            attributes["businesscategory"] = tuple(labels)

    @staticmethod
    def _check_bounds(dn, attributes):
        value_bytes = [value for values in attributes.values() for value in values]
        if (any(len(value) > codec.MAX_VALUE_BYTES for value in value_bytes)
                or sum(map(len, value_bytes)) + len(dn.encode()) + 1024 > codec.MAX_PDU_BYTES):
            # One invalid configured contact cannot poison a different
            # filtered search. Config editors reject these bounds too.
            raise ValueError('Directory record exceeds its byte budget')

    def _record(self, entry):
        """Bound one derived record without interrupting an unrelated search."""
        kind = str(entry.reference.endpoint_kind or "contact")
        if service := entry.addressing.service_label:
            if entry.service is not None and entry.service.kind in {DirectoryService.AUTOMATION, DirectoryService.ASSIST}:
                kind = "automation"
            elif service in {"ring_group", "conference"}:
                kind = "group"
            else:
                kind = "service"
        elif entry.group is not None and entry.group.kind is not None:
            kind = "group"
        if kind not in _CATEGORIES:
            kind = "contact"
        from ..directory.directory_runtime import directory_user
        identity = directory_user(self.directory, entry)
        if not identity or any(ord(char) < 32 or ord(char) == 127 for char in identity):
            raise ValueError('Invalid directory identity')
        attributes = {"objectclass": (b"top", b"organizationalRole", b"uidObject", b"labeledURIObject"),
                      "uid": (identity.encode(),), "cn": (entry.display_name.encode(),),
                      "displayname": (entry.display_name.encode(),), "ou": (kind.encode(),)}
        # Keep the existing service DN, OU and dial target for older clients.
        if entry.service is not None and entry.service.kind is DirectoryService.MEDIA:
            attributes["voipservice"] = (b"media",)
        given, _, surname = entry.display_name.rpartition(" ")
        attributes["givenname"] = ((given or entry.display_name).encode(),)
        attributes["sn"] = ((surname or entry.display_name).encode(),)
        dialed = list(self.directory.dial_users(entry, (entry.extension, entry.number)))
        extra = [text for item in (entry.metadata or {}).get("contact_numbers") or ()
                 if (text := dialable(str(item)))]
        seen = {dialable(value) or value for value in dialed}
        for text in extra:
            if text not in seen:
                seen.add(text)
                dialed.append(text)
        numbers = tuple(value.encode() for value in dialed)
        if numbers:
            attributes["telephonenumber"] = numbers
        uri = self.uri_for(entry) if self.uri_for is not None else entry.sip_uri
        metadata = entry.metadata or {}
        dn = f"uid={escape_rdn(identity)},ou={kind},{self.base_dn}"
        if metadata.get("contact_source") == MANUAL_SOURCE:
            photo = metadata.get("photo")
            self._contact_extras(attributes, uri, photo if isinstance(photo, str) else "",
                                 metadata.get("categories") or (), dn, (MANUAL_SOURCE, entry.id))
        elif kind == "sip_account" and metadata.get("photo"):
            self._contact_extras(attributes, uri, metadata["photo"], (),
                                 dn, ("sip_account", entry.reference.endpoint_id))
        elif uri:
            attributes["labeleduri"] = (uri.encode(),)
        self._check_bounds(dn, attributes)
        return dn, attributes

    @staticmethod
    def select_attributes(attributes, requested):
        if not requested:
            requested = ("*",)
        chosen = {_attribute(name) for name in requested if name not in {"*", "+", "1.1"}}
        if "*" in requested:
            chosen |= attributes.keys() - _OPERATIONAL - {"voipservice"}
        if "+" in requested:
            chosen |= attributes.keys() & _OPERATIONAL
        return {name: values for name, values in attributes.items() if name in chosen}


class _Connection:
    def __init__(self, server, reader, writer) -> None:
        self.server = server
        self.reader, self.writer = reader, writer
        self.endpoint_id = ""
        self.principal = None
        self.bind_username = ""
        self._esp_view = False
        self._generation = 0
        self._closed = False
        self._write_lock = asyncio.Lock()
        self._searches: dict[int, asyncio.Task] = {}
        self._cursors = {}
        self._task: asyncio.Task | None = None

    async def close(self) -> None:
        self._closed = True
        self._generation += 1
        self._cursors.clear()
        current = asyncio.current_task()
        tasks = [task for task in (*self._searches.values(), self._task) if task and task is not current]
        for task in tasks:
            task.cancel()
        if not self.writer.is_closing():
            self.writer.close()
        if tasks:
            await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))
        try:
            async with asyncio.timeout(self.server.limits.write_seconds):
                await asyncio.shield(self.writer.wait_closed())
        except TimeoutError:
            # A revoked TLS peer may never answer close_notify. Release the
            # owned transport after the same bounded graceful-close budget.
            self.writer.transport.abort()
            with suppress(OSError, TimeoutError, ConnectionError):
                async with asyncio.timeout(self.server.limits.write_seconds):
                    await asyncio.shield(self.writer.wait_closed())
        except (OSError, ConnectionError):
            pass

    async def _send(self, frame: bytes, generation: int | None = None, *, current=None) -> bool:
        async with self._write_lock:
            if self._closed or (generation is not None and generation != self._generation):
                return False
            if (self.server.directory.closed
                    or (self.server.owner_current is not None and not self.server.owner_current())
                    or (self.principal is not None and self.server.authorize is not None
                        and not self.server.authorize(self.principal))):
                self._closed = True
                if not self.writer.is_closing():
                    self.writer.close()
                return False
            if current is not None and not current():
                return False
            self.writer.write(frame)
            async with asyncio.timeout(self.server.limits.write_seconds):
                await self.writer.drain()
            return True

    async def _read(self) -> bytes:
        first = await self.reader.readexactly(1)  # An idle connection owns no timer.
        async with asyncio.timeout(self.server.limits.frame_seconds):
            header = bytearray(first)
            while (length := codec.frame_size(header)) is None:
                header.extend(await self.reader.readexactly(1))
            return bytes(header) + await self.reader.readexactly(length - len(header))

    async def run(self) -> None:
        self._task = asyncio.current_task()
        try:
            while not self._closed:
                frame = await self._read()
                request = codec.decode_request(frame)
                await self._dispatch(request)
                # Do not retain a Bind password while waiting for the next PDU.
                del request, frame
        except asyncio.IncompleteReadError:
            pass
        except codec.LdapProtocolError:
            with suppress(OSError, TimeoutError, ConnectionError):
                await self._send(codec.encode_result(0, "extendedResp", 2, diagnostic="Invalid LDAP request", notice=True))
        except (OSError, TimeoutError, ConnectionError):
            pass
        finally:
            await self.close()

    async def _dispatch(self, request: codec.Request) -> None:
        if request.operation == "unbindRequest":
            self._closed = True
            return
        if request.operation == "abandonRequest":
            task = self._searches.get(request.abandon_id)
            if task is not None:
                task.cancel()
            return
        if request.message_id in self._searches:
            raise codec.LdapProtocolError("Message identity is already in use")
        if request.operation == "bindRequest":
            await self._bind(request)
        elif request.operation == "extendedReq":
            await self._extended(request)
        elif request.operation == "searchRequest":
            if len(self._searches) >= self.server.limits.searches_per_connection:
                await self._send(codec.encode_result(request.message_id, "searchResDone", 51, diagnostic="Search limit reached"))
                return
            task = create_deferred_task(self._search(request, self._generation), name="voip-ldap-search")
            self._searches[request.message_id] = task
            task.add_done_callback(lambda finished, identity=request.message_id: self._completed(identity, finished))
        else:
            response = _RESPONSES.get(request.operation)
            if response is None:
                raise codec.LdapProtocolError("Expected a request")
            await self._send(codec.encode_result(request.message_id, response, 53, diagnostic="Directory is read only"))

    def _completed(self, identity, task) -> None:
        if self._searches.get(identity) is task:
            self._searches.pop(identity)
        if not task.cancelled() and task.exception() is not None:
            _LOGGER.warning("LDAP search stopped (%s)", type(task.exception()).__name__)
            self._closed = True
            if self._task is not None and not self._task.cancelling():
                self._task.cancel()

    async def _bind(self, request) -> None:
        self._generation += 1
        self.endpoint_id = ""
        self.principal = None
        self.bind_username = ""
        self._esp_view = False
        self._cursors.clear()
        tasks = tuple(self._searches.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))
        code = 0
        if request.version != 3:
            code = 2
        elif request.critical_control:
            code = 12
        elif request.authentication != "simple":
            code = 7
        elif request.bind_dn or request.password:
            if not request.bind_dn or not request.password:
                code = 49
            else:
                try:
                    self.bind_username, esp_view = self.server._bind_identity(request.bind_dn)
                    async with asyncio.timeout(self.server.limits.bind_seconds):
                        identity = await self.server.authenticate(self.bind_username, request.password)
                    if not identity:
                        code = 49
                    elif (not self._closed and (self.server.authorize is None or self.server.authorize(identity))):
                        self._esp_view = esp_view
                        self.principal = identity
                        self.endpoint_id = identity if isinstance(identity, str) else identity.endpoint_id
                    else:
                        code = 49
                except (ValueError, LDAPInvalidDnError):
                    code = 49
                except TimeoutError:
                    code = 52
                except Exception as error:
                    _LOGGER.warning("LDAP authentication unavailable (%s)", type(error).__name__)
                    code = 52
        await self._send(codec.encode_result(request.message_id, "bindResponse", code))

    async def _extended(self, request) -> None:
        code = 2
        if request.critical_control:
            code = 12
        elif request.extended_name == codec.START_TLS:
            if request.extended_value_present:
                code = 2
            elif self.writer.get_extra_info("ssl_object") is not None or self._searches:
                code = 1
            elif self.server.starttls_context is None:
                code = 52
            else:
                code = 0
        await self._send(codec.encode_result(request.message_id, "extendedResp", code))
        if code == 0:
            self._generation += 1
            self.principal = None
            self._esp_view = False
            self.endpoint_id = self.bind_username = ""
            self._cursors.clear()
            await self.writer.start_tls(self.server.starttls_context,
                ssl_handshake_timeout=self.server.limits.bind_seconds,
                ssl_shutdown_timeout=self.server.limits.write_seconds)

    async def _search(self, request, generation) -> None:
        code = 0
        cookie = b"" if request.page_size is not None else None
        try:
            if request.critical_control:
                code = 12
            elif not request.base_dn:
                if request.page_cookie:
                    code = 53
                elif request.scope != 0:
                    code = 32
                else:
                    attributes = {"objectclass": (b"top",), "supportedldapversion": (b"3",),
                                  "namingcontexts": (self.server.base_dn.encode(),),
                                  "supportedcontrol": (codec.PAGED_RESULTS.encode(),)}
                    if self.server.starttls_context is not None:
                        attributes["supportedextension"] = (codec.START_TLS.encode(),)
                    if request.page_size != 0 and matches(request.filter, attributes) is True:
                        await self._send(codec.encode_entry(request.message_id, "",
                            self.server.select_attributes(attributes, request.attributes), types_only=request.types_only), generation)
            elif not self.endpoint_id and not self.server.allow_anonymous:
                code = 50
            else:
                code, cookie = await self._search_directory(request, generation)
        except codec.LdapProtocolError:
            code = 11
        except (ValueError, LDAPInvalidDnError):
            code = 34
        await self._send(codec.encode_result(request.message_id, "searchResDone", code, page_cookie=cookie), generation)

    async def _budgeted(self, rows, request, base, reserve, deadline, *, custom=False):
        """Trim the filter-matched shared contacts to the managed ESP's budget.

        Every internal row stays. The bound account's own row is not counted,
        because the firmware skips it. Filters run first; the lowest-ranked
        contacts that fit are kept and the original order is preserved.
        """
        rows = list(rows)
        own = {name.casefold() for name in (self.endpoint_id, self.bind_username) if name}
        internal = 0
        ranked = []
        if custom:
            remaining = esp_contact_budget(0, reserve)
            positioned = []
        for index, (dn, attributes, rank) in enumerate(rows):
            if asyncio.get_running_loop().time() >= deadline:
                break  # The paging loop reports the time limit.
            name = parse_name_key(dn)
            under = len(name) >= len(base) and name[-len(base):] == base
            selected = name == base if request.scope == 0 else under and len(name) == len(base) + 1 if request.scope == 1 else under
            if selected and matches(request.filter, attributes) is True:
                if custom and "uid" in attributes:
                    if len(positioned) < remaining:
                        positioned.append(index)
                elif rank is not None:
                    ranked.append((rank, index))
                elif (uids := attributes.get("uid")) and not any(
                        value.decode(errors="replace").casefold() in own for value in uids):
                    # Containers carry no uid and the bound account is skipped
                    # by the firmware: neither takes a slot.
                    internal += 1
            if index % 16 == 15:
                await asyncio.sleep(0)
        if custom:
            positions = {index: (str(i).encode(),) for i, index in enumerate(positioned, 1)}
            return [(dn, {**attrs, "voipquickdialposition": positions[index]} if index in positions else attrs, rank)
                    for index, (dn, attrs, rank) in enumerate(rows) if index in positions or "uid" not in attrs]
        keep = {index for _rank, index in sorted(ranked)[:esp_contact_budget(internal, reserve)]}
        dropped = {index for _rank, index in ranked} - keep
        return [row for index, row in enumerate(rows) if index not in dropped]

    async def _search_directory(self, request, generation):
        now = asyncio.get_running_loop().time()
        viewer = self.server.viewer_for(self.endpoint_id) if self.endpoint_id and self.server.viewer_for else ""
        reserve = (self.server.esp_reserve_for(self.principal)
                   if self._esp_view and self.server.esp_reserve_for is not None else None)

        def state():
            revision = self.server.quick_revision
            return self.server.directory_state(), revision(viewer) if viewer and revision and reserve is not None else ""

        directory_generation = state()

        def same_directory():
            return directory_generation == state()

        signature = (request.base_dn, request.scope, request.deref_aliases, request.size_limit, request.time_limit,
                     request.types_only, request.filter, request.attributes, viewer, reserve)
        self._cursors = {key: value for key, value in self._cursors.items() if value[3] > now}
        offset, remaining = 0, None
        paged = request.page_size is not None
        if request.page_cookie:
            previous = self._cursors.pop(request.page_cookie, None)
            if previous is None or previous[:1] != (signature,) or previous[2] != directory_generation or previous[4] != generation:
                return 53, b""
            offset, remaining = previous[1]
        if paged and request.page_size == 0:
            return 0, b""
        if paged and len(self._cursors) >= self.server.limits.cursors_per_connection:
            return 51, b""
        if self.server.contact_book and (book := self.server.contact_book()):
            query = _directory_filter(request.filter, book, viewer)
            if query is not request.filter:
                request = replace(request, filter=query)
        base = parse_name_key(request.base_dn)
        ordered = (self.server.quick_for(viewer)
                   if viewer and reserve is not None and self.server.quick_for else None)
        requested = {_attribute(attr) for attr in request.attributes}
        photos = (requested & codec.PHOTO_ATTRIBUTES.keys()
                  if self.principal is not None and not self._esp_view and self.server.photo_read else set())
        if remaining is not None:
            first, rows = remaining
        elif reserve is not None:
            choices = {"voipsipaccount", "voipnumberlabel", "voipquickdialposition"} <= requested
            rows = self.server.ranked_records(viewer, quick_only=True, ordered=ordered,
                                              choices_for=self.endpoint_id if choices else None)
        elif "voipsipaccount" in requested:
            # Standard desk phones may show only the first value of telephoneNumber.
            # Only clients requesting the grouped routes can safely hide the original rows.
            rows = self.server.browse_records(viewer, own=self.endpoint_id, labels="voipnumberlabel" in requested)
        else:
            rows = self.server.ranked_records(viewer)
        # RFC 2696 bounds each page. The client's LDAP sizeLimit applies
        # across the entire search, including entries sent on earlier pages.
        page_limit = self.server.limits.results
        if paged:
            page_limit = min(request.page_size, page_limit)
        seconds = min(request.time_limit or self.server.limits.search_seconds, self.server.limits.search_seconds)
        deadline = now + seconds
        # A continuation is issued only after finding the base and another
        # matching row. ESP favorites are budgeted afresh, so replay their offset.
        matched = offset if remaining is not None else 0
        base_exists = remaining is not None
        sent = 0
        more = False
        code = 0
        if reserve is not None:
            rows = await self._budgeted(rows, request, base, reserve, deadline, custom=ordered is not None)
        rows = iter(rows)
        page = chain((first,), rows) if remaining is not None else rows
        for index, (dn, attributes, _rank) in enumerate(page):
            if asyncio.get_running_loop().time() >= deadline:
                code = 3
                break
            if generation != self._generation or self._closed:
                return 0, b"" if paged else None
            if directory_generation != state():
                return 53, b"" if paged else None
            name = parse_name_key(dn)
            base_exists |= name == base
            under = len(name) >= len(base) and name[-len(base):] == base
            selected = name == base if request.scope == 0 else under and len(name) == len(base) + 1 if request.scope == 1 else under
            photo = self.server._photos.get(dn) if selected and photos else None
            searchable = {**attributes, **dict.fromkeys(photos, ())} if photo else attributes
            if selected and matches(request.filter, searchable) is True:
                matched += 1
                if matched > offset:
                    if request.size_limit and matched > request.size_limit:
                        code = 4
                        break
                    if sent >= page_limit:
                        if paged and sent:
                            more = True
                            if reserve is None:
                                # Keep the lookahead row and the existing iterator,
                                # scoped to this bind, directory and filter only.
                                remaining = ((dn, attributes, _rank), rows)
                        else:
                            code = 4
                        break
                    result = self.server.select_attributes(attributes, request.attributes)
                    if photo:
                        # The paging lookahead and shared record cache hold identities only.
                        # Read once for both attribute names, after the filter and page limits.
                        reference, pid = photo
                        jpeg = None
                        if not request.types_only:
                            try:
                                async with asyncio.timeout_at(deadline):
                                    jpeg = await self.server.photo_read(self.endpoint_id, reference, pid)
                            except TimeoutError:
                                return 3, b"" if paged else None
                            except OSError:
                                pass
                        if request.types_only or (jpeg and len(jpeg) <= codec.MAX_JPEG_BYTES):
                            for attr in sorted(photos):
                                result[codec.PHOTO_ATTRIBUTES[attr]] = (jpeg,) if jpeg else ()
                    frame = codec.encode_entry(request.message_id, dn, result, types_only=request.types_only)
                    if not await self._send(frame, generation, current=same_directory if photo else None):
                        return 53, b"" if paged else None
                    sent += 1
            if index % 16 == 15:
                await asyncio.sleep(0)
        if not base_exists:
            code = 32
        cookie = b"" if paged else None
        if more and not code:
            cookie = secrets.token_bytes(16)
            self._cursors[cookie] = (signature, (offset + sent, remaining), directory_generation,
                                    now + self.server.limits.cursor_seconds, generation)
        return code, cookie
