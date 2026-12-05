"""Per-media SRTP/SRTCP ownership over the public pylibsrtp 1.1 API.

No cipher, authenticator, replay window or rollover counter is implemented here.
Only this adapter imports pylibsrtp; ordinary RTP does not instantiate it.
"""

from __future__ import annotations

import importlib
import secrets
from threading import RLock


SUITE = "AES_CM_128_HMAC_SHA1_80"
KEY_SALT_BYTES = 30
RTP_OVERHEAD = 10
RTCP_OVERHEAD = 14
# pylibsrtp 1.1 reserves its maximum trailer in a 1500-byte public buffer.
MAX_RTP_PLAINTEXT_BYTES = 1356
MAX_RTCP_PLAINTEXT_BYTES = 1352
MAX_CIPHERTEXT_BYTES = 1500


class SrtpError(ValueError):
    """A secure-media operation cannot be admitted."""


class SrtpUnavailable(SrtpError):
    """The configured SRTP backend is unavailable."""


class SrtpPacketRejected(SrtpError):
    """An invalid, expired, unauthenticated or replayed packet was rejected."""


class SrtpKey:
    """Opaque key+salt, deliberately not a dataclass or diagnostic DTO."""

    __slots__ = ("_value", "_lifetime")

    def __init__(self, value: bytes, *, lifetime: int = 2**48) -> None:
        if not isinstance(value, bytes) or len(value) != KEY_SALT_BYTES:
            raise SrtpError("Invalid SRTP master key length")
        if isinstance(lifetime, bool) or not isinstance(lifetime, int) or not 1 <= lifetime <= 2**48:
            raise SrtpError("Invalid SRTP master key lifetime")
        object.__setattr__(self, "_value", value)
        object.__setattr__(self, "_lifetime", lifetime)

    @property
    def lifetime(self) -> int:
        return self._lifetime

    def __setattr__(self, name, value) -> None:
        raise AttributeError("SRTP keys are immutable")

    @classmethod
    def generate(cls) -> SrtpKey:
        return cls(secrets.token_bytes(KEY_SALT_BYTES))

    def export(self) -> bytes:
        """Export only to an authenticated key exchange or the SRTP adapter."""
        return self._value

    def matches(self, other: SrtpKey) -> bool:
        return isinstance(other, SrtpKey) and secrets.compare_digest(self._value, other._value)

    def __repr__(self) -> str:
        return "<SrtpKey redacted>"


class _Context:
    __slots__ = ("key", "_session", "_error", "_inbound", "_rtp_count", "_rtcp_count")

    def __init__(self, key: SrtpKey, *, inbound: bool) -> None:
        try:
            backend = importlib.import_module("pylibsrtp")
        except (ImportError, OSError):
            raise SrtpUnavailable("SRTP requires pylibsrtp 1.1.0") from None
        try:
            policy = backend.Policy(key=key.export(),
                ssrc_type=backend.Policy.SSRC_ANY_INBOUND if inbound else backend.Policy.SSRC_ANY_OUTBOUND,
                srtp_profile=backend.Policy.SRTP_PROFILE_AES128_CM_SHA1_80)
            policy.window_size = 128
            policy.allow_repeat_tx = False
            self._session = backend.Session(policy)
        except (backend.Error, TypeError, ValueError):
            raise SrtpUnavailable("The SRTP context could not be created") from None
        self.key, self._inbound, self._error = key, inbound, backend.Error
        self._rtp_count = self._rtcp_count = 0

    def process(self, packet: bytes, *, rtcp: bool) -> bytes:
        count = self._rtcp_count if rtcp else self._rtp_count
        limit = min(self.key.lifetime, 2**31 if rtcp else 2**48)
        if count >= limit:
            raise SrtpPacketRejected("The SRTP key lifetime has expired")
        if self._inbound:
            operation = self._session.unprotect_rtcp if rtcp else self._session.unprotect
        else:
            operation = self._session.protect_rtcp if rtcp else self._session.protect
        try:
            result = operation(packet)
        except (self._error, TypeError, ValueError):
            raise SrtpPacketRejected("The SRTP packet was rejected") from None
        if rtcp:
            self._rtcp_count += 1
        else:
            self._rtp_count += 1
        return result


class SrtpWire:
    """Stable packet boundary, inactive until its key transaction commits."""

    __slots__ = ("media_id", "_lock", "_tx", "_rx", "_revision", "_closed", "_retired")
    rtp_overhead = RTP_OVERHEAD
    rtcp_overhead = RTCP_OVERHEAD
    max_rtp_plaintext_bytes = MAX_RTP_PLAINTEXT_BYTES
    max_rtcp_plaintext_bytes = MAX_RTCP_PLAINTEXT_BYTES
    max_ciphertext_bytes = MAX_CIPHERTEXT_BYTES

    def __init__(self, media_id: int) -> None:
        self.media_id = media_id
        self._lock = RLock()
        self._tx: _Context | None = None
        self._rx: _Context | None = None
        self._revision = 0
        self._closed = False
        self._retired: list[SrtpKey] = []

    @property
    def ready(self) -> bool:
        return not self._closed and self._tx is not None and self._rx is not None

    def stage(self, tx_key: SrtpKey | None, rx_key: SrtpKey | None) -> PreparedSrtp:
        with self._lock:
            if self._closed:
                raise SrtpError("The SRTP media owner is closed")
            if tx_key is None or rx_key is None:
                if tx_key is not None or rx_key is not None:
                    raise SrtpError("SRTP directions must be admitted together")
                return PreparedSrtp(self, self._revision, self._tx, self._rx, None, None)
            if tx_key.matches(rx_key):
                raise SrtpError("SRTP directions require distinct master keys")
            contexts = []
            for key, current, inbound in ((tx_key, self._tx, False), (rx_key, self._rx, True)):
                if current is not None and current.key.matches(key):
                    if current.key.lifetime != key.lifetime:
                        raise SrtpError("Changing a key lifetime requires a new master key")
                    contexts.append(current)
                else:
                    if any(previous.matches(key) for previous in self._retired):
                        raise SrtpError("A retired SRTP master key cannot be reused")
                    opposite = self._tx if inbound else self._rx
                    if opposite is not None and opposite.key.matches(key):
                        raise SrtpError("An SRTP master key cannot change direction")
                    contexts.append(_Context(key, inbound=inbound))
            return PreparedSrtp(self, self._revision, self._tx, self._rx, *contexts)

    def _process(self, packet: bytes, *, inbound: bool, rtcp: bool) -> bytes:
        with self._lock:
            context = self._rx if inbound else self._tx
            if self._closed or context is None:
                raise SrtpPacketRejected("SRTP media has no committed keys")
            minimum = (8 if rtcp else 12) + ((RTCP_OVERHEAD if rtcp else RTP_OVERHEAD) if inbound else 0)
            maximum = MAX_CIPHERTEXT_BYTES if inbound else (MAX_RTCP_PLAINTEXT_BYTES if rtcp else MAX_RTP_PLAINTEXT_BYTES)
            if not isinstance(packet, bytes) or not minimum <= len(packet) <= maximum:
                raise SrtpPacketRejected("The SRTP datagram is outside the backend envelope")
            return context.process(packet, rtcp=rtcp)

    def protect_rtp(self, packet: bytes) -> bytes:
        return self._process(packet, inbound=False, rtcp=False)

    def unprotect_rtp(self, packet: bytes) -> bytes:
        return self._process(packet, inbound=True, rtcp=False)

    def protect_rtcp(self, packet: bytes) -> bytes:
        return self._process(packet, inbound=False, rtcp=True)

    def unprotect_rtcp(self, packet: bytes) -> bytes:
        return self._process(packet, inbound=True, rtcp=True)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._revision += 1
            self._tx = self._rx = None
            self._retired.clear()

    def __repr__(self) -> str:
        return f"<SrtpWire media={self.media_id} ready={self.ready}>"


class PreparedSrtp:
    """Synchronous key cutover; rollback retains the predecessor's ROC/replay state."""

    __slots__ = ("_wire", "_revision", "_before", "_after", "_state")

    def __init__(self, wire, revision, old_tx, old_rx, tx, rx) -> None:
        self._wire, self._revision = wire, revision
        self._before, self._after = (old_tx, old_rx), (tx, rx)
        self._state = "prepared"

    def validate(self) -> None:
        with self._wire._lock:
            if (self._state != "prepared" or self._wire._closed
                    or self._wire._revision != self._revision):
                raise SrtpError("The prepared SRTP update is stale")

    def commit(self) -> None:
        with self._wire._lock:
            self.validate()
            self._wire._tx, self._wire._rx = self._after
            self._wire._revision += 1
            self._state = "committed"

    def rollback(self) -> None:
        with self._wire._lock:
            if self._state in {"rolled_back", "finished"}:
                return
            if self._state == "committed":
                if self._wire._closed:
                    self._state = "rolled_back"
                    self._before = self._after = ()
                    return
                if self._wire._revision != self._revision + 1:
                    raise SrtpError("A successor owns the SRTP media")
                for context in self._after:
                    if context is not None and context not in self._before:
                        self._wire._retired.append(context.key)
                self._wire._tx, self._wire._rx = self._before
                self._wire._revision += 1
            self._state = "rolled_back"
            self._before = self._after = ()

    def finish(self) -> None:
        with self._wire._lock:
            if self._state == "finished":
                return
            if self._state != "committed":
                raise SrtpError("The SRTP update has not committed")
            for context in self._before:
                if not self._wire._closed and context is not None and context not in self._after:
                    self._wire._retired.append(context.key)
            self._state = "finished"
            self._before = self._after = ()

    def __repr__(self) -> str:
        return f"<PreparedSrtp state={self._state}>"
