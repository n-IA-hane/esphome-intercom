# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Queue prompts on the caller's existing, revocable playback attachment."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
import logging
import math
from typing import TYPE_CHECKING

from ....apps.queue.policy import QueuePolicy, QueuePrompt
from ....core.waiting_tone import WAITING_TONE_MS, waiting_tone
from ....core.clock import Clock, sleep_until
from ....pbx.application import ApplicationCall
from ....pbx.call.application import AudioStream
from ....pbx.call.operations import OperationRevoked
from ...automation.automation_services import AutomationServices
from ...configuration.duration_policy import resolve_service_timeout

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


_LOGGER = logging.getLogger(__name__)
_TONE_INTERVAL = 10.0


def prompt_audio(hass: HomeAssistant, policy: QueuePolicy, item: QueuePrompt, name: str, position: int) -> AudioStream:
    """Resolve the same native audio or TTS stream as an Automation contact."""
    content = AutomationServices(hass)
    if item.media:
        return content.audio(item.media)
    message = item.message.replace("{position}", str(position)).replace("{queue}", name)
    return content.speech(message, policy.announcement_tts, policy.announcement_language or None)


async def announce(call: ApplicationCall, hass: HomeAssistant, policy: QueuePolicy, event: str,
                   name: str, position: int = 0, remaining: float | None = None) -> None:
    """Bound a finite greeting, exit or operator prompt. Content failure is optional."""
    item = policy.prompt(event, position)
    if item is None or not call.can_send:
        return
    try:
        limit = resolve_service_timeout(hass, "media_timeout")
        if remaining is not None:
            limit = min(remaining, limit)
        if limit <= 0:
            return
        stream = prompt_audio(hass, policy, item, name, position)
        async with aclosing(stream):
            playback = call.spawn(call.play(stream), name="queue-prompt")
            try:
                await call.wait_operation(playback, timeout=limit)
            finally:
                if not playback.done():
                    playback.cancel()
                await asyncio.gather(playback, return_exceptions=True)
    except OperationRevoked:
        raise
    except Exception as error:
        _LOGGER.warning("Queue %s announcement failed (%s)", event, type(error).__name__)


async def waiting_audio(hass: HomeAssistant, policy: QueuePolicy, name: str, position: Callable[[], int],
                        clock: Clock, enqueued: float) -> AsyncGenerator[bytes]:
    """Interleave prompts with the selected recording or optional waiting cue.

    The caller's playback lease owns this generator, including while agents
    ring. Closing the lease closes the current recording and speech stream.
    The recording stays open during a prompt and continues where it paused.
    """
    next_update = enqueued + policy.announcement_interval if policy.has_waiting_prompts else math.inf
    next_tone = clock.time() if policy.use_waiting_tone else math.inf

    async def updates(current: int) -> AsyncGenerator[bytes]:
        for event in ("position", "periodic"):
            item = policy.prompt(event, current)
            if item is None:
                continue
            try:
                async with aclosing(prompt_audio(hass, policy, item, name, current)) as prompt:
                    async for chunk in prompt:
                        yield chunk
            except Exception as error:
                _LOGGER.warning("Queue %s announcement failed (%s)", event, type(error).__name__)

    music = policy.hold_media
    while music:
        try:
            async with aclosing(AutomationServices(hass).audio(music, repeat=True)) as source:
                produced = False
                async for chunk in source:
                    if chunk:
                        produced = True
                        yield chunk
                    if clock.time() >= next_update:
                        if not (current := position()):
                            return
                        async with aclosing(updates(current)) as prompts:
                            async for chunk in prompts:
                                yield chunk
                        next_update = clock.time() + policy.announcement_interval
                if not produced:
                    raise ValueError("Empty queue recording")
        except Exception as error:
            _LOGGER.warning("Queue hold recording is unavailable (%s)", type(error).__name__)
            music = ""
    while True:
        if clock.time() >= next_update:
            if not (current := position()):
                return
            played = False
            async with aclosing(updates(current)) as prompts:
                async for chunk in prompts:
                    played |= bool(chunk)
                    yield chunk
            next_update = clock.time() + policy.announcement_interval
            if played and policy.use_waiting_tone:
                next_tone = clock.time() + _TONE_INTERVAL
        now = clock.time()
        if now >= next_tone:
            if not position():
                return
            if now + WAITING_TONE_MS / 1000 < next_update:
                yield waiting_tone()
            next_tone = now + _TONE_INTERVAL
        await sleep_until(min(next_update, next_tone), clock=clock)
