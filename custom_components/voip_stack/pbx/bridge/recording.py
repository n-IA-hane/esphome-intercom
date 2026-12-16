# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Acquire the established conversation bridge for a read-only audio recording."""

from collections.abc import Callable
from typing import Protocol, runtime_checkable

from ...core.audio_format import AudioFormat
from ..call.phases import SessionPhase
from ..call.session import CallSession


@runtime_checkable
class ObservableConversation(Protocol):
    def observe_audio(
        self,
        callback: Callable[[str, bytes, AudioFormat], None],
        on_error: Callable[[str], None] | None = None,
    ) -> Callable[[], None]: ...


def recording_connection(session: CallSession) -> ObservableConversation:
    session.control.require_current()
    if session.control.application is not None or session.phase is not SessionPhase.ESTABLISHED:
        raise RuntimeError("Select an established conversation to record")
    registry = session.state_runtime
    relay = registry.resource_for(session.call_id, "relay") if registry is not None else None
    if not isinstance(relay, ObservableConversation):
        raise RuntimeError("The call has no observable audio connection")
    return relay
