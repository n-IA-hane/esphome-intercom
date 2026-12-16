# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed capabilities of one existing application attachment.

These ports describe the installed host, PCM consumer and preparation already
owned by a Call. They do not create an application or select a transport.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Protocol, TYPE_CHECKING, TypeVar

from ...core.audio_format import AudioFormat

if TYPE_CHECKING:
    from .answer import AnswerCommitResult
    from .control import CallControl
    from .session import CallSession, SessionHandoff
    from .termination import TerminationIntent
    from .application_receipt import ApplicationCommitReceipt
    from .route_receipt import ForwardAdmissionReceipt
    from .route_selection import DestinationSelection


class AudioStream(Protocol):
    """An application owns and closes each finite or repeated PCM stream."""

    def __aiter__(self) -> AsyncIterator[bytes]: ...
    async def __anext__(self) -> bytes: ...
    async def aclose(self) -> None: ...


class PlaybackHandle(Protocol):
    """The exact producer returned by the attachment's playback owner."""

    @property
    def task(self) -> asyncio.Task[None] | None: ...
    @property
    def current(self) -> bool: ...
    @property
    def interrupted(self) -> bool: ...
    def interrupt(self) -> None: ...
    async def stop(self) -> None: ...


class ApplicationOutput(Protocol):
    """Start a producer only on its existing application attachment."""

    def start(self, application: ApplicationHost, source: Callable[[], AudioStream], *,
              repeat: bool = False, source_format: AudioFormat | None = None,
              on_error: Callable[[Exception], None] | None = None,
              name: str = "attachment-playback") -> PlaybackHandle: ...


class ApplicationMedia(Protocol):
    """The PCM operations available to application policy, with no wire state."""

    @property
    def can_receive(self) -> bool: ...
    @property
    def can_send(self) -> bool: ...
    @property
    def counters(self) -> Mapping[str, int]: ...
    @property
    def output_playback(self) -> ApplicationOutput: ...
    def observe_pcm(self, callback: Callable[[bytes, AudioFormat], None]) -> Callable[[], None]: ...
    def discard_output(self) -> None: ...
    def schedule_dtmf(self, digit: str, *, duration_ms: int = 160) -> Awaitable[bool] | None: ...


class ApplicationReadiness(Protocol):
    """Readiness of the exact document output captured by a host."""

    async def wait_ready(self, *, fail_on_detach: bool = False) -> None: ...


class ApplicationRoutePort(Protocol):
    """Submit a current attachment to the common route admission owner."""

    async def forward(self, receipt: ApplicationCommitReceipt, selection: DestinationSelection, *,
                      on_failure: str, trunk_id: str,
                      ringing_timeout: float | None) -> ForwardAdmissionReceipt: ...


class ApplicationIdentity(Protocol):
    """The existing application identity to which Call input is bound."""

    @property
    def session(self) -> CallSession: ...


class ApplicationAttachment(ApplicationIdentity, Protocol):
    """The identity stored in a receipt, without interpreting a media owner.

    A mixer may attach a permanent PCM port directly; an application consumer
    and a paging parent have different media identities. The receipt only
    compares and owns those identities.
    """

    @property
    def resource_name(self) -> str: ...
    @property
    def media(self) -> object | None: ...


class ApplicationHost(ApplicationAttachment, Protocol):
    """Identity and operations of the actual installed application host."""

    @property
    def owner(self) -> str: ...
    @property
    def commit_receipt(self) -> ApplicationCommitReceipt | None: ...
    @property
    def application_media(self) -> ApplicationMedia | None: ...
    @property
    def answered(self) -> bool: ...
    @property
    def outgoing(self) -> bool: ...
    @property
    def playback(self) -> ApplicationReadiness | None: ...
    async def answer(self) -> None: ...


MediaT = TypeVar("MediaT", bound=ApplicationMedia)
MediaT_co = TypeVar("MediaT_co", bound=ApplicationMedia, covariant=True)
MediaT_contra = TypeVar("MediaT_contra", bound=ApplicationMedia, contravariant=True)


class PreparedApplication(Protocol[MediaT_co]):
    """One staged consumer; publication is synchronous and drain is separate."""

    @property
    def media(self) -> MediaT_co: ...
    @property
    def committed(self) -> bool: ...
    def validate(self) -> None: ...
    def commit(self, *, publish: Callable[[MediaT_co], None] | None = None) -> MediaT_co: ...
    async def rollback(self) -> None: ...


class ApplicationInstallerHost(ApplicationHost, Protocol[MediaT_contra]):
    """The host translates its concrete media descriptor during publication."""

    commit_receipt: ApplicationCommitReceipt | None
    answered: bool

    @property
    def connected_party(self) -> str: ...
    @property
    def prepared_control(self) -> CallControl | None: ...
    def require_current(self) -> None: ...
    def publish_media(self, media: MediaT_contra) -> None: ...


class ApplicationDriver(Protocol[MediaT]):
    """The application operations of the already selected permanent driver."""

    def require_current(self) -> None: ...
    async def prepare_application(self, on_complete: Callable[[TerminationIntent], Awaitable[None]], *,
                                  validate_source: Callable[[], None] | None = None,
                                  caller: str | None = None) -> PreparedApplication[MediaT]: ...
    async def answer(self, *, connected_party: str, route_kind: str,
                     owner: str | None = None, media: MediaT | None = None) -> AnswerCommitResult: ...
    def activate_membership(self) -> None: ...
    async def send_signaling_dtmf(self, digit: str, *, duration_ms: int) -> bool: ...


class ApplicationConnectionPublisher(Protocol[MediaT_contra]):
    """Publish the concrete consumer and return its exact predecessor drain."""

    def __call__(self, session: CallSession, media: MediaT_contra, *,
                 previous_connection: object | None) -> asyncio.Task[None] | None: ...


class ApplicationMembership(Protocol[MediaT_contra]):
    """The membership transaction already admitted by the route or topology owner."""

    @property
    def committed(self) -> bool: ...
    def validate(self) -> None: ...
    def preserve(self, handoff: SessionHandoff) -> None: ...
    def publish(self, media: MediaT_contra) -> None: ...
    async def retire(self, media: MediaT_contra, connected_party: str, *,
                     connection_retirement: asyncio.Task[None] | None = None) -> None: ...
