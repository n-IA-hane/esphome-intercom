# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Short-lived, single-use invitations for authenticated Companion clients."""

from __future__ import annotations

import asyncio
import logging
import secrets

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.helpers.http import KEY_HASS

from .mobile import push

_LOGGER = logging.getLogger(__name__)


class Invitation:
    def __init__(self, owner, phone, caller, timeout, handler):
        self.owner, self.phone, self.handler = owner, phone, handler
        self.key = secrets.token_urlsafe(24)
        self.caller = str(caller or "Incoming call")[:128]
        self.deadline = owner.hass.loop.time() + min(timeout or 90, 90)
        self.state = "ringing"
        self.peer = None
        self.lock = asyncio.Lock()
        self.timer = owner.hass.loop.call_at(self.deadline, self.terminate)

    def notify(self, action):
        async def failed(_data):
            if action == "ring" and self.state == "ringing":
                await self.finish(local=True)
        push(self.phone, action, self.key, failed)

    def describe(self):
        return {"call_id": self.key, "caller": self.caller, "state": self.state,
                "remaining_ms": max(0, int((self.deadline - self.owner.hass.loop.time()) * 1000))}

    def terminate(self):
        if self.state != "ended":
            self.owner.hass.async_create_task(self.finish(local=True), "companion-end")

    async def cancel(self):
        await self.finish(local=False)

    async def end(self):
        await self.finish(local=False)

    async def finish(self, *, local):
        if self.state == "ended":
            return
        prev, self.state = self.state, "ended"
        self.timer.cancel()
        self.owner.calls.pop(self.key, None)
        try:
            self.notify("cancel")
        except Exception as error:
            _LOGGER.debug("Could not clear mobile invitation (%s)", type(error).__name__)
        try:
            if local:
                if prev == "ringing":
                    await self.handler.async_decline()
                else:
                    await self.handler.async_hangup()
        finally:
            if self.peer:
                await self.peer.close()

    def authorize(self, user):
        if (not user or not user.is_active or user.id != self.phone.user_id
                or self.owner.calls.get(self.key) is not self):
            raise web.HTTPNotFound
        if not self.owner.matches(self.phone):
            self.terminate()
            raise web.HTTPGone

    async def update(self, user, data):
        action = data.get("action")
        self.authorize(user)
        if action in ("decline", "hangup"):
            if action == "decline" and self.state != "ringing":
                raise web.HTTPConflict
            await self.finish(local=True)
            return self.describe()
        async with self.lock:
            self.authorize(user)
            if action == "answer" and self.state == "ringing":
                if self.owner.hass.loop.time() >= self.deadline:
                    self.terminate()
                    raise web.HTTPGone
                self.state = "connecting"
                self.timer.cancel()
                self.timer = self.owner.hass.loop.call_later(25, self.terminate)
                await self.handler.async_answer()
            elif action == "offer" and self.state == "connecting" and self.peer is None:
                sdp = data.get("sdp")
                if not isinstance(sdp, str) or not 1 <= len(sdp) <= 65536:
                    raise ValueError("Invalid SDP")
                factory = await self.owner.audio_factory()
                self.authorize(user)
                self.peer = factory(self.owner.hass, self.handler, self.terminate)
                answer = await self.peer.negotiate(sdp)
                self.authorize(user)
                return answer
            elif action == "candidate" and self.peer:
                await self.peer.candidate(data)
                return {}
            elif action == "ready" and self.peer and self.state == "connecting":
                # The handset may finish its ICE transition one event before the server.
                await self.peer.connected.wait()
                self.authorize(user)
                if self.peer.connection_state != "connected":
                    raise web.HTTPConflict
                await self.handler.async_ready()
                self.authorize(user)
                self.state = "active"
                self.timer.cancel()
                await self.peer.activate()
            else:
                raise web.HTTPConflict
            self.authorize(user)
            return self.describe()


class CallView(HomeAssistantView):
    url = "/api/companion_phone/call/{key}"
    name = "api:companion_phone:call"
    requires_auth = True

    def _lookup(self, request, key):
        owner = request.app[KEY_HASS].data.get("companion_phone")
        call = owner.calls.get(key) if owner else None
        if call is None:
            raise web.HTTPNotFound
        call.authorize(request["hass_user"])
        return call

    async def get(self, request, key):
        call = self._lookup(request, key)
        _LOGGER.debug("Mobile client checked its invitation (%s)", call.state)
        return self.json(call.describe())

    async def post(self, request, key):
        call = self._lookup(request, key)
        if request.content_type != "application/json" or (request.content_length or 0) > 98304:
            raise web.HTTPBadRequest
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("Expected object")
            async with asyncio.timeout(15):
                result = await call.update(request["hass_user"], data)
            _LOGGER.debug("Mobile client action completed (%s)", data["action"])
            return self.json(result)
        except web.HTTPException:
            raise
        except asyncio.CancelledError:
            call.terminate()
            raise
        except Exception as error:
            _LOGGER.warning("Companion call could not proceed (%s)", type(error).__name__)
            await call.finish(local=True)
            raise web.HTTPBadRequest from None
