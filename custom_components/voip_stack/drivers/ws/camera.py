# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Camera intent and its binding to an already admitted document."""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from ...pbx.call.session import CallSession


class CameraPermission(Protocol):
    def apply(self, *, compensating: bool = False, notify_worker: bool = True) -> bool: ...


@dataclass(frozen=True, slots=True)
class CameraIntentOutcome:
    """Result of one camera operation, distinct from the surviving audio Call."""

    accepted: bool
    failure_detail: str = ""
    sdp_committed: bool = False


class DocumentCameraRelation(Protocol):
    """The current audio relation's optional camera operation."""

    @property
    def current(self) -> bool:
        """Whether the captured permanent participants and receipt remain live."""
        ...

    def apply_camera(
        self,
        endpoint_id: str,
        enabled: bool,
        authorization: CameraPermission,
    ) -> CameraIntentOutcome | Awaitable[CameraIntentOutcome]:
        """Apply one intent and return its result without publishing a successor."""
        ...


def camera_send_authorized(session: CallSession | None, endpoint_id: str, fallback: object, *, owner: object) -> bool:
    state = session.camera_send_authorizations.get(endpoint_id) if session is not None else None
    return state.authorized if state is not None and state.owner is owner else fallback is True
