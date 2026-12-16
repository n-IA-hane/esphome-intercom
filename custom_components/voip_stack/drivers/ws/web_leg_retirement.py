# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Captured document teardown for a committed membership change."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .web_participation_driver import WebLegDriver

from ...pbx.call.participation import commit_leg_retirement
from ...pbx.call.retirement import AfterRetirement, RetirementActions
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.transactions import after_commit, on_rollback, preserve


class WebLegRetirement:
    def __init__(self, driver: WebLegDriver) -> None:
        self.driver, self.registry, self.session, self.leg = driver, driver.registry, driver.session, driver.leg
        driver.require_current()
        self.name = f"retired_document:{self.leg.leg_id}:{id(self):x}"
        self.committed = False
        self._task = None
        self._actions = RetirementActions()
        document = self.leg.media_client_id
        endpoint = self.leg.endpoint_id
        descriptors = tuple(resource.value for resource in self.session.resources
            if isinstance(resource.value, dict) and resource.value.get("endpoint_id") == endpoint
                and resource.value.get("media_client_id", document) == document)
        captured = (*descriptors, *(value.get("browser_playback") for value in descriptors),
                    driver.bound_source)
        self.resources = tuple(resource for resource in self.session.resources
            if any(value is not None and resource.value is value for value in captured))
        self.media = driver.services
        self.owners = tuple(owner for _owners, _key, owner in self._owner_entries())

    def _owner_entries(self):
        prefix = f"{self.leg.endpoint_id}|{self.session.call_id}"
        return tuple((owners, key, owner) for kind in ("audio", "video")
            for owners in (self.media.owners_for(kind),) for key, owner in tuple(owners.items())
            if (key == prefix or key.startswith(prefix + "|")) and owner.client_id == self.leg.media_client_id)

    def validate(self):
        self.driver.require_current()
        if self.committed or any(not any(item is resource for item in self.session.resources)
                                 for resource in self.resources):
            raise RuntimeError("The retiring document ownership changed")

    def preserve_handoff(self, handoff):
        handoff.preserve(self, "committed")

    def commit(self):
        self.validate()
        entries = self._owner_entries()
        preserve(self, "owners")
        self.owners = tuple({id(owner): owner for owner in (
            *self.owners, *(owner for _owners, _key, owner in entries))}.values())
        commit_leg_retirement(self.registry, self.session, self.leg, self,
            name=self.name, closer=self.close)
        for resource in self.resources:
            self.session.release_resource(resource.name, value=resource.value)
        for owners, key, owner in entries:
            if owners.get(key) is owner:
                owners.pop(key)
                on_rollback(lambda owners=owners, key=key, owner=owner: owners.__setitem__(key, owner))
        for owner in self.owners:
            after_commit(owner.revoke)
        self.committed = True

    def retire(self, *, after: AfterRetirement | None = None) -> None:
        if not self.committed:
            raise RuntimeError("The document membership has not retired")
        self._actions.add(after)
        if self._task is None:
            self._task = self.session.create_cleanup_task(self._close(),
                name=f"document-retirement:{id(self):x}")

    async def _close(self):
        try:
            if self.driver.session is not self.session or self.session.legs.get(self.leg.leg_id) is self.leg:
                self._actions.dismiss()
                return
            await self._actions.run(self._drain)
        finally:
            if self.session.live:
                self.session.release_resource(self.name, value=self)

    async def _drain(self):
        for owner in self.owners:
            owner.revoke()
        await asyncio.gather(*(owner.released.wait() for owner in self.owners))
        await self.leg.close("forwarded")
        for resource in self.resources:
            await resource.close("forwarded")

    async def close(self, _reason="forwarded"):
        if not self.committed:
            return
        self.retire()
        if self._task is not asyncio.current_task():
            await async_wait_for_cleanup(self._task)
