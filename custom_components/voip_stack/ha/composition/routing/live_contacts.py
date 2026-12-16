# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Reconcile authenticated SIP destinations while an account is being called."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
import logging
from typing import TYPE_CHECKING, Any

from ....core.sip import sip_default_port
from ....core.task_cleanup import async_wait_for_cleanup
from ....drivers.sip.outbound_attempts import sip_candidate_id
from ....pbx.dial.live import LiveAddition
from ....pbx.dial.offers import DialCandidate, LegCloseMode

if TYPE_CHECKING:
    from ....drivers.sip.outbound_attempts import OutboundLeg
    from ....drivers.sip.sip_registrar import SipRegistrar, SipRegistration

_LOGGER = logging.getLogger(__name__)
ProbeTasks = Mapping[tuple[str, str], asyncio.Task[Any]]
# Allow one short OPTIONS round trip for all newly arrived contacts combined.
# Existing ringing branches and the enclosing Dial deadline run independently.
_LATE_OPTIONS_WINDOW = 0.25
Destination = tuple[str, str, str, int]
DeviceFlow = tuple[str, str, int]
Prepare = Callable[[str, "SipRegistration", tuple[DialCandidate, ...]], Awaitable[DialCandidate | None]]


def _destination(binding: SipRegistration) -> Destination:
    return (binding.username.casefold(), binding.transport.upper(),
            binding.source_host.casefold(), binding.source_port)


def _identity(binding: SipRegistration) -> DeviceFlow | None:
    if binding.outbound and binding.instance_id and binding.reg_id > 0:
        return binding.username.casefold(), binding.instance_id, binding.reg_id
    return None


async def _discard(candidates: list[DialCandidate]) -> None:
    if candidates:
        results = await async_wait_for_cleanup(asyncio.gather(
            *(item.close(LegCloseMode.CANCEL_OR_BYE) for item in candidates),
            return_exceptions=True,
        ))
        for result in results:
            if isinstance(result, BaseException):
                _LOGGER.error("Failed to retire an unadmitted SIP candidate", exc_info=result)


class LiveContacts:
    """One dial's destination history, shared across its successive steps."""

    def __init__(
        self,
        registrar: SipRegistrar,
        accounts: dict[str, str],
        initial: list[OutboundLeg],
        prepare: Prepare,
        current: Callable[[str], bool],
        *,
        registered: frozenset[tuple[str, str]] = frozenset(),
        probes: ProbeTasks | None = None,
        try_retire: Callable[[str], bool] | None = None,
    ) -> None:
        self._registrar = registrar
        self._probes = probes
        self._accounts = dict(accounts)
        self._prepare = prepare
        self._current = current
        self._try_retire = try_retire
        self._lock = asyncio.Lock()
        self._destinations: dict[str, Destination] = {}
        self._reserved: dict[Destination, str] = {}
        self._registered: set[str] = set()
        self._identities: dict[str, DeviceFlow] = {}
        # Reserve even later tiers so that a refresh cannot dial them early.
        for leg in initial:
            username = accounts.get(leg.endpoint_id)
            if not username:
                continue
            key = sip_candidate_id(leg)
            uri = leg.uri
            transport = next((value for name, value in uri.params if name.casefold() == "transport"), None)
            self._destinations[key] = (username.casefold(), (transport or "UDP").upper(),
                                       uri.host.casefold(), sip_default_port(uri))
            matches = [row for row in registrar.registered_contacts(username) if row.contact_uri == str(uri)]
            # The original binding can disappear while the dial plan is being prepared.
            if matches or (username.casefold(), str(uri)) in registered:
                self._registered.add(key)
            if len(matches) == 1:
                self._remember(key, matches[0])

    def _remember(self, key: str, binding: SipRegistration) -> None:
        self._destinations[key] = _destination(binding)
        identity = _identity(binding)
        if identity:
            self._identities[key] = identity

    def stale(self, candidate: DialCandidate) -> bool:
        """Check planned SIP legs when their turn arrives, without invalidating refreshes."""
        key = candidate.candidate_id
        if key not in self._registered:
            return False
        identity = self._identities.get(key)
        if any(
            _destination(row) == self._destinations.get(key)
            and (identity is None or _identity(row) == identity)
            for row in self._registrar.registered_contacts(self._accounts[candidate.endpoint_id])
        ):
            return False
        # The scheduler will use a placeholder instead of dialing this leg.
        # Release only this slot so a new device can reuse its former address.
        self._destinations.pop(key, None)
        return True

    def subscribe(self, wake: Callable[[], None]) -> Callable[[], None]:
        names = {username.casefold() for username in self._accounts.values()}

        def changed(usernames: set[str]) -> None:
            # Registrar callbacks run synchronously inside REGISTER handling.
            if any(name.casefold() in names for name in usernames):
                wake()

        unsubscribe = self._registrar.subscribe_contact_changes(changed)

        def stop() -> None:
            unsubscribe()
            # A step can end before the scheduler consumes a prepared batch.
            self._reserved.clear()

        return stop

    def _valid(self, endpoint: str, binding: SipRegistration) -> bool:
        account = self._registrar.accounts.get(binding.username.casefold())
        if not self._registrar.enabled or account is None or not account.enabled:
            return False
        return self._current(endpoint) and any(
            row.capability_generation == binding.capability_generation
            for row in self._registrar.registered_contacts(self._accounts[endpoint])
        )

    def _admit(self, candidate: DialCandidate, binding: SipRegistration, previous: tuple[str, ...]) -> bool:
        """Commit routing history only after the scheduler accepts the new leg."""
        dest = _destination(binding)
        if self._reserved.get(dest) != candidate.candidate_id:
            return False
        del self._reserved[dest]
        if not self._valid(candidate.endpoint_id, binding):
            return False
        for key in previous:
            self._identities.pop(key, None)
            self._destinations.pop(key, None)
        self._remember(candidate.candidate_id, binding)
        return True

    async def refresh(self, active: tuple[DialCandidate, ...]) -> list[LiveAddition]:
        """Hand off only candidates that still have a current lease and claim."""
        async with self._lock:
            pending: dict[Destination, tuple[DialCandidate, SipRegistration]] = {}
            try:
                endpoints = dict.fromkeys(item.endpoint_id for item in active
                                          if not item.candidate_id.startswith("preflight:"))
                arrivals = [
                    (endpoint, binding)
                    for endpoint in endpoints
                    if (username := self._accounts.get(endpoint)) and self._current(endpoint)
                    for binding in self._registrar.registered_contacts(username)
                    if _destination(binding) not in self._destinations.values()
                    and _destination(binding) not in self._reserved
                ]
                if self._probes:
                    # REGISTER already owns discovery. Never launch a second probe,
                    # cancel the shared task, or carry evidence across generations.
                    probes = {
                        task for _, binding in arrivals if not binding.capabilities_fresh
                        and (task := self._probes.get((binding.username.casefold(),
                                                      binding.capability_generation))) is not None
                    }
                    if probes:
                        await asyncio.wait(probes, timeout=_LATE_OPTIONS_WINDOW)
                for endpoint, binding in arrivals:
                    dest = _destination(binding)
                    if dest in pending or not self._valid(endpoint, binding):
                        continue
                    try:
                        candidate = await self._prepare(endpoint, binding, active)
                    except Exception:
                        _LOGGER.exception("Could not prepare an additional SIP contact")
                        continue
                    if candidate is not None:
                        pending[dest] = (candidate, binding)

                # Any await during preparation can invalidate earlier offers.
                while stale := [dest for dest, (candidate, binding) in pending.items()
                                if not self._valid(candidate.endpoint_id, binding)]:
                    await _discard([pending.pop(dest)[0] for dest in stale])

                additions = []
                for candidate, binding in pending.values():
                    identity = _identity(binding)
                    previous = tuple(leg.candidate_id for leg in active if identity
                                     and self._identities.get(leg.candidate_id) == identity)
                    admit = partial(self._admit, candidate, binding, previous)
                    additions.append(LiveAddition(candidate, previous, admit, try_retire=self._try_retire))
                self._reserved.update((dest, item.candidate_id) for dest, (item, _) in pending.items())
                return additions
            except BaseException:
                await _discard([item for item, _ in pending.values()])
                raise
