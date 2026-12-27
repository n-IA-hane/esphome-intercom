# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pure validation helpers shared by the VoIP Stack config flow and tests."""

from collections.abc import Iterable, Mapping
from typing import Any

from .const import CONF_PHONEBOOK_CONTACTS
from ...pbx.account.identity import normalize_roster_key
from ...pbx.plan.directory import QueueAgentDestination
from ...pbx.plan.feature_address import FeatureCodes
from ...pbx.plan.mailbox_address import parse_mailbox_address
from ...pbx.plan.parking_address import parse_parking_address


ROUTE_ALIAS_FIELDS = ("id", "name", "extension", "number", "username")
GROUP_ALIAS_FIELDS = ("ring_group", "conference_group")


def normalized_aliases(values: Iterable[object]) -> set[str]:
    """Return non-empty aliases normalized exactly like the SIP router."""
    return {
        key
        for value in values
        if (key := normalize_roster_key(str(value or "")))
    }


def mailbox_route_aliases(item: Mapping[str, Any], codes: FeatureCodes = FeatureCodes()) -> tuple[str, ...]:
    """Named mailbox routes share the phone/contact namespace when enabled."""
    settings = item.get("voicemail")
    if not isinstance(settings, Mapping) or not settings.get("enabled", False):
        return ()
    aliases = tuple(f"{prefix}{value}" for prefix in ("voicemail.", "mailbox.", "voicemail+", "mailbox+")
                 for field in ("endpoint_id", "id", "name", "extension", "username")
                 if (value := str(item.get(field) or "").strip()))
    extension = str(item.get("extension") or "")
    return (*aliases, f"{codes.deposit}{extension}") if extension.isascii() and extension.isdigit() else aliases


def mailbox_codes_for_routes(mappings: Iterable[Mapping[str, Any]]) -> FeatureCodes:
    """Resolve the selected codes, including the original boolean feature marker."""
    for item in mappings:
        if isinstance(item, Mapping) and isinstance(codes := item.get("mailbox_feature_routes"), FeatureCodes):
            return codes
    return FeatureCodes()


def mailbox_conflicting_route(mappings, codes: FeatureCodes | None = None) -> str | None:
    """Identify the exact address a new mailbox configuration would shadow."""
    mappings = tuple(mappings)
    codes = codes or mailbox_codes_for_routes(mappings)
    for item in mappings:
        if parking := item.get("parking_feature_routes"):
            values = (parking["access"], *parking["slots"]) if parking.get("enabled", True) else ()
        else:
            values = (*(item.get(field) for field in ROUTE_ALIAS_FIELDS), *mapping_group_values(item))
        for value in values:
            if (parse_mailbox_address(value, codes) is not None
                    or QueueAgentDestination.parse(str(value or "").strip(), codes) is not None):
                return str(value).strip()
    return None


def mailbox_namespace_conflicts(mappings, codes: FeatureCodes | None = None) -> bool:
    """Reject existing user routes that enabling mailbox codes would shadow."""
    return mailbox_conflicting_route(mappings, codes) is not None


def mapping_route_aliases(item: Mapping[str, Any]) -> set[str]:
    """Return the ordinary phone/contact aliases of one persisted mapping."""
    return normalized_aliases(item.get(field) for field in ROUTE_ALIAS_FIELDS
                              if not item.get("username") or field in {"extension", "number"})


def mapping_group_values(item: Mapping[str, Any]) -> list[str]:
    """Return group routes declared by one mapping (comma-separated allowed)."""
    values: list[str] = []
    metadata = item.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    for field in GROUP_ALIAS_FIELDS:
        raw = item.get(field, metadata.get(field))
        values.extend(part.strip() for part in str(raw or "").split(","))
    return values


def mapping_group_aliases(item: Mapping[str, Any]) -> set[str]:
    return normalized_aliases(mapping_group_values(item))


class RouteOccupancy:
    """The routes, groups, mailboxes and logins that existing mappings already own.

    Built once and extended with ``add``, so many candidates can be checked
    in linear time. ``conflicting_route`` is its one-candidate user.
    ``owners`` names who holds a key, for messages.
    """

    def __init__(self, existing: Iterable[Mapping[str, Any]] = ()) -> None:
        self.routes: set[str] = set()
        self.groups: set[str] = set()
        self.mailboxes: set[str] = set()
        self.exact: set[str] = set()
        self.usernames: set[str] = set()
        self.explicit: set[str] = set()
        self.owners: dict[str, str] = {}
        self._features: list[tuple[str, Any, str]] = []
        existing = tuple(existing)
        self._mailbox_codes = mailbox_codes_for_routes(existing)
        for item in existing:
            self.add(item)

    def add(self, item: Mapping[str, Any]) -> None:
        if not isinstance(item, Mapping):
            return
        label = str(item.get("name") or item.get("id") or item.get("username") or "").strip()
        if parking := item.get("parking_feature_routes"):
            self._features.append(("parking", parking, "parking"))
        if mailbox := item.get("mailbox_feature_routes"):
            if isinstance(mailbox, FeatureCodes):
                self._mailbox_codes = mailbox
            self._features.append(("mailbox", self._mailbox_codes, "voicemail"))
            self._features.append(("queue", self._mailbox_codes, "queue"))
        route_keys = mapping_route_aliases(item)
        if item.get("group_id") and item.get("kind") in {"ring", "conference"}:
            # A materialised group is the same route declared by its
            # members. Its name may be reused as membership, not as a phone.
            group_name = normalized_aliases((item.get("name"),))
            self.groups.update(group_name)
            route_keys -= group_name
        self.routes.update(route_keys)
        self.groups.update(mapping_group_aliases(item))
        mailboxes = {value.casefold() for value in mailbox_route_aliases(item, self._mailbox_codes)}
        self.mailboxes.update(mailboxes)
        self.exact.update(str(value or "").strip().casefold()
                          for value in (*(item.get(field) for field in ROUTE_ALIAS_FIELDS), *mapping_group_values(item)))
        self.explicit.update(str(item.get(field) or "").strip().casefold()
                             for field in ("extension", "number"))
        if item.get("group_id") or item.get("paging_group_id"):
            self.explicit.add(str(item.get("name") or "").strip().casefold())
        if existing_username := item.get("username"):
            # The registrar compares logins even when a route has no alphanumeric key.
            self.usernames.add(str(existing_username).strip().casefold())
            self.owners.setdefault(str(existing_username).strip().casefold(), label)
        for key in (*route_keys, *mapping_group_aliases(item), *mailboxes):
            self.owners.setdefault(key, label)

    def _feature_owner(self, value: str) -> str | None:
        for kind, settings, label in self._features:
            if kind == "parking" and parse_parking_address(settings, value) is not None:
                return label
            if kind == "mailbox" and parse_mailbox_address(value, settings) is not None:
                return label
            if kind == "queue" and QueueAgentDestination.parse(value.strip(), settings) is not None:
                return label
        return None

    def feature_conflict(self, values: Iterable[str]) -> str | None:
        """The first value a parking or mailbox feature code already claims."""
        return next((value for value in values if self._feature_owner(value) is not None), None)

    def route_conflict(self, value: str) -> str | None:
        """Who owns ``value`` as a phone/contact route, or None when it is free."""
        if owner := self._feature_owner(value):
            return owner
        key = normalize_roster_key(value.casefold())
        if key in self.routes or key in self.groups:
            return self.owners.get(key, "")
        folded = value.casefold()
        if folded in self.usernames or folded in self.mailboxes:
            return self.owners.get(folded, "")
        return None


def conflicting_route(
    *,
    candidate_routes: Iterable[object] = (),
    candidate_username: object = "",
    candidate_mailbox_routes: Iterable[object] = (),
    candidate_groups: Iterable[object] = (),
    existing: Iterable[Mapping[str, Any]] = (),
) -> str | None:
    """Identify the original route value that conflicts with the dial plan.

    Reusing a group name on multiple members is intentional. A phone/contact
    alias may not shadow a group, and a newly declared group may not shadow an
    existing phone/contact alias.
    """
    routes = tuple(value for raw in candidate_routes if (value := str(raw or "").strip()))
    username = str(candidate_username or "").strip()
    groups = tuple(value for raw in candidate_groups if (value := str(raw or "").strip()))
    mailboxes = tuple(str(value).strip() for value in candidate_mailbox_routes)
    mailbox_keys = {value.casefold() for value in mailboxes}
    group_keys = normalized_aliases(value.casefold() for value in groups)
    for value in routes:
        if normalize_roster_key(value.casefold()) in group_keys:
            return value
    for value in (*routes, *groups):
        if value.casefold() in mailbox_keys:
            return value
    occupied = RouteOccupancy(existing)
    if (feature := occupied.feature_conflict((*routes, *groups, username))) is not None:
        return feature
    existing_routes, existing_groups = occupied.routes, occupied.groups
    existing_mailboxes, existing_exact = occupied.mailboxes, occupied.exact
    existing_usernames, explicit_routes = occupied.usernames, occupied.explicit
    if username and username.casefold() in (existing_usernames | explicit_routes | {value.casefold() for value in groups}):
        return username
    unavailable_routes = existing_routes | existing_groups
    unavailable_logins = existing_usernames | existing_mailboxes
    for value in routes:
        if normalize_roster_key(value.casefold()) in unavailable_routes or value.casefold() in unavailable_logins:
            return value
    for value in groups:
        if (normalize_roster_key(value.casefold()) in existing_routes
                or value.casefold() in existing_mailboxes | existing_usernames):
            return value
    unavailable_mailboxes = existing_exact | existing_mailboxes
    for value in mailboxes:
        if value.casefold() in unavailable_mailboxes:
            return value
    return None


def route_namespace_conflicts(**candidates) -> bool:
    """Check whether a candidate route or group conflicts with the dial plan."""
    return conflicting_route(**candidates) is not None


def extension_conflicts(extension: str, existing: Mapping[str, Any]) -> bool:
    """Return whether an extension collides with a persisted route."""
    wanted = normalize_roster_key(str(extension))
    for key in ("sip_accounts", CONF_PHONEBOOK_CONTACTS):
        for item in existing.get(key, []) or []:
            if not isinstance(item, Mapping):
                continue
            values = (item.get("extension"), item.get("number"), item.get("username"))
            if wanted in normalized_aliases(values):
                return True
    return False


def entry_route_mappings(
    entry,
    data: Mapping[str, Any],
    *,
    exclude_subentry_id: str = "",
    exclude_contact_id: str | None = None,
    exclude_endpoint_ids: Iterable[str] = (),
    include_assist: bool = True,
    include_features: bool = True,
) -> list[Mapping[str, Any]]:
    """Build the complete persisted routing namespace for flow validation."""
    from .store import manual_contact_dicts
    from .account_records import phone_endpoint_id, phone_subentries, phone_subentry_data
    from ...pbx.account.phone_endpoint import EndpointKind
    from .const import CONF_ASSIST_EXTENSION, CONF_ASSIST_ENDPOINT_ENABLED
    from ...pbx.plan.parking_address import parking_addresses

    excluded = set(exclude_endpoint_ids)
    if entry is not None and exclude_subentry_id:
        current = entry.subentries.get(exclude_subentry_id)
        if current is not None and current.subentry_type == "phone":
            excluded.add(phone_endpoint_id(current))
    mappings: list[Mapping[str, Any]] = (
        manual_contact_dicts(entry) if entry is not None else list(data.get(CONF_PHONEBOOK_CONTACTS, []) or [])
    )
    if exclude_contact_id is not None:
        mappings = [item for item in mappings if item.get("id") != exclude_contact_id]
    if include_features:
        mappings.append({"mailbox_feature_routes": FeatureCodes.from_data(data)})
        mappings.append({"parking_feature_routes": parking_addresses(data.get("parking", {}))})
    mappings.extend(
        item
        for item in data.get("sip_accounts", []) or []
        if isinstance(item, Mapping)
    )
    if entry is not None:
        mappings.extend(
            phone_subentry_data(subentry)
            for subentry in phone_subentries(entry)
            if subentry.subentry_id != exclude_subentry_id
            and phone_endpoint_id(subentry) not in excluded
        )
        mappings.extend(
            subentry.data for subentry in entry.subentries.values()
            if subentry.subentry_type in {"group", "paging", "assist_phone"} and subentry.subentry_id != exclude_subentry_id
        )
        from .managed_phones import managed_route_mappings

        mappings.extend(item for item in managed_route_mappings(entry) if item["id"] not in excluded)
    runtime = getattr(entry, "runtime_data", None) if entry is not None else None
    registry = getattr(runtime, "endpoints", None)
    endpoints = getattr(registry, "endpoints", ())
    retiring = getattr(registry, "pending_removals", ())
    configured_ids = {
        phone_endpoint_id(subentry) for subentry in phone_subentries(entry)
    } if entry is not None else set()
    mappings.extend(
        {"id": endpoint.sip_uri_user, "name": endpoint.name,
         "extension": endpoint.extension, "username": endpoint.username}
        for endpoint in endpoints
        if endpoint.endpoint_id not in excluded
        and (
            endpoint.kind is EndpointKind.ESPHOME
            or endpoint.endpoint_id in retiring
            # HA queues the parent update listener after native deletion. Its
            # PBX endpoint still owns these indexed aliases until reconcile,
            # even before the listener marks an active call for deferred removal.
            or (
                endpoint.kind in {EndpointKind.BROWSER, EndpointKind.SIP_ACCOUNT}
                and endpoint.endpoint_id not in configured_ids
            )
        )
    )
    assist_extension = str(data.get(CONF_ASSIST_EXTENSION) or "").strip()
    if include_assist and data.get(CONF_ASSIST_ENDPOINT_ENABLED) and assist_extension:
        mappings.append(
            {
                "id": "assist",
                "name": "Assist",
                "extension": assist_extension,
            }
        )
    return mappings
