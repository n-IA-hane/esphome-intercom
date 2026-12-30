# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One deterministic plan for a Contacts preview and its eventual write."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
import hashlib
import json

from .model import Contact
from .numbers import dialable
from .portable import portable_sip_uris

MAX_CONFLICT_PASSES = 5


def number_keys(contact: Contact) -> set[str]:
    return {n.e164 or dialable(n.raw) for n in contact.numbers if n.e164 or dialable(n.raw)}


def unique_id(base: str, taken: set[str]) -> str:
    """``base``, else ``base~2``, ``base~3``... the same rule the importers use."""
    candidate, n = base, 1
    while candidate.casefold() in taken:
        n += 1
        candidate = f"{base}~{n}"
    taken.add(candidate.casefold())
    return candidate


class _Matcher:
    """Find the stored manual contact an incoming one updates."""

    def __init__(self, existing: Iterable[Contact]) -> None:
        self._by_id: dict[str, list[Contact]] = {}
        self._by_uid: dict[str, list[Contact]] = {}
        self._by_name_number: dict[tuple[str, str], list[Contact]] = {}
        for contact in existing:
            self._by_id.setdefault(contact.id.casefold(), []).append(contact)
            if contact.remote_uid:
                self._by_uid.setdefault(contact.remote_uid, []).append(contact)
            name = contact.name.casefold().strip()
            if name:
                for key in number_keys(contact):
                    self._by_name_number.setdefault((name, key), []).append(contact)

    def candidates(self, incoming: Contact) -> list[Contact]:
        # A suffix added while reading duplicate card UIDs isn't an identity.
        original = incoming.remote_uid or incoming.id
        derived = incoming.id.startswith(original + "~") and incoming.id[len(original) + 1:].isdigit()
        by_id = () if derived else self._by_id.get(incoming.id.casefold(), ())
        by_uid = self._by_uid.get(incoming.remote_uid, ())
        if by_id or by_uid:
            return list({c.id: c for c in (*by_id, *by_uid)}.values())
        name = incoming.name.casefold().strip()
        return list({c.id: c for key in number_keys(incoming)
                     for c in self._by_name_number.get((name, key), ())}.values())


def _merge(existing: Contact, incoming: Contact) -> Contact:
    """The incoming data over the stored contact; the admin's own settings stay."""
    uris = incoming.sip_uris
    if not uris or uris == tuple(portable_sip_uris(existing.sip_uris)):
        uris = existing.sip_uris
    merged = replace(
        incoming,
        id=existing.id,
        share_override=existing.share_override,
        enabled=existing.enabled,
        extension=incoming.extension or existing.extension,
        organization=incoming.organization or existing.organization,
        sip_uris=uris,
        categories=incoming.categories or existing.categories,
        remote_uid=(existing.remote_uid if incoming.id == incoming.remote_uid == existing.id
                    else incoming.remote_uid or existing.remote_uid),
        photo=incoming.photo or existing.photo,
    )
    return merged.retain_local_settings(existing)


@dataclass(slots=True)
class ImportPlan:
    changes: dict[str, Contact] = field(default_factory=dict)
    target_ids: dict[str, str] = field(default_factory=dict)
    matches: list[tuple[Contact, Contact]] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    conflicts: list[dict[str, str]] = field(default_factory=list)

    def revision(self, store_revision: str, mode: str) -> str:
        """Invalidate a displayed plan if the store or routing decisions changed."""
        decisions = (store_revision, mode, list(self.changes), self.conflicts)
        return hashlib.sha256(json.dumps(decisions, sort_keys=True).encode()).hexdigest()


def plan_import(
    incoming: list[Contact],
    stored: dict[str, Contact],
    taken: set[str],
    *,
    merge: bool,
    check_routes: Callable[[list[Contact], set[str]], list[dict[str, str]]],
) -> ImportPlan:
    """Resolve identities first. Check the effective merged records against the PBX."""
    plan = ImportPlan()
    matcher = _Matcher(stored.values())
    if not merge:
        taken.difference_update(key.casefold() for key in stored)
    origins: dict[str, str] = {}
    seen_uids: dict[str, str] = {}
    for item in incoming:
        if item.remote_uid:
            if item.remote_uid in seen_uids:
                plan.conflicts.append({"incoming": item.id, "name": item.name,
                                       "field": "id", "with": seen_uids[item.remote_uid]})
                continue
            seen_uids[item.remote_uid] = item.display_name()
        candidates = matcher.candidates(item)
        if len(candidates) > 1:
            # Do not let import order choose whose private settings and SIP
            # assignments the incoming fields would inherit.
            plan.conflicts.append({"incoming": item.id, "name": item.name, "field": "id",
                                   "with": f"{item.display_name()} ({len(candidates)})"})
            continue
        match = candidates[0] if candidates else None
        if match:
            plan.matches.append((item, match))
        if merge and match:
            if match.id in origins:
                # A second match must never silently become a new contact.
                plan.conflicts.append({"incoming": item.id, "name": item.name,
                                       "field": "id", "with": match.display_name()})
                continue
            target = _merge(match, item)
        else:
            identity = unique_id(item.id, taken)
            target = item if identity == item.id else replace(item, id=identity)
            if match is not None:
                # External editors may discard sharing fields. Replacing the list
                # must never silently publish a previously hidden contact.
                target = replace(target, enabled=target.enabled and match.enabled,
                                 share_override="hide" if match.share_override == "hide" else target.share_override)
        origins[target.id] = item.id
        plan.target_ids[item.id] = target.id
        if merge and match == target:
            plan.unchanged.append(item.id)
        else:
            plan.changes[target.id] = target

    # A skipped update leaves its original routes occupied. Recheck dependent
    # changes before displaying the preview, just as when committing it.
    for _attempt in range(MAX_CONFLICT_PASSES):
        freed = set(plan.changes) if merge else set(stored)
        conflicts = check_routes(list(plan.changes.values()), freed)
        for conflict in conflicts:
            identity = conflict["incoming"]
            plan.changes.pop(identity)
            plan.conflicts.append({**conflict, "incoming": origins[identity]})
        if not merge or not any(c["incoming"] in stored for c in conflicts) or not plan.changes:
            return plan
    raise ValueError("The contacts keep conflicting after skipping")
