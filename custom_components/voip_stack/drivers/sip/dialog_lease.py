"""One-shot restart state for direct UDP BLF, personal DND and mailbox subscriptions."""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import ip_address
import math
import re
from typing import TYPE_CHECKING

from ...core import sip

if TYPE_CHECKING:
    from .event_methods import SipEventSubscription
    from .sip_registrar import SipRegistration

RESTART_EVENTS = frozenset({"dialog", "as-feature-event", "message-summary"})


def _direct_uri(value: str, *, local_gruu: str = "") -> sip.SipUri:
    """Keep SIP identities and direct UDP Contacts, never URI headers or routing hints."""
    if (not isinstance(value, str) or len(value) > 1024 or not value.lower().startswith("sip:")
            or any(c in value for c in '<>?"') or any(ord(c) < 33 or ord(c) == 127 for c in value)):
        raise ValueError("Invalid subscription URI")
    uri = sip.parse_sip_uri(value)
    if (not uri.user or ":" in uri.user or any(ord(c) < 32 or ord(c) == 127 for c in uri.user)
            or any((key.lower(), (param or "").lower()) not in {("transport", "udp"), ("user", "phone")}
                   and not (key.lower() == "gr" and local_gruu and param == local_gruu)
                   for key, param in uri.params)):
        raise ValueError("Unsupported subscription URI")
    return uri


@dataclass(frozen=True, slots=True, repr=False)
class DialogLease:
    """The next NOTIFY counters belong to the same dialog, even after restart."""

    resource: str
    uri: str
    local_uri: str
    remote_uri: str
    contact: str
    event: str
    call_id: str
    local_tag: str
    remote_tag: str
    remote_cseq: int
    next_cseq: int
    next_version: int
    expires_at: float

    @property
    def package(self) -> str:
        return self.event.partition(";")[0].lower() if isinstance(self.event, str) else ""

    @classmethod
    def capture(cls, subscription: SipEventSubscription, binding: SipRegistration, expires_at: float, local_gruu: str):
        dialog = subscription.dialog
        if (subscription.transport != "UDP" or not binding.matches_source(*subscription.addr, "UDP")
                or subscription.subscriber != binding.username or subscription.outbound_flow is not None
                or dialog.route_set or subscription.request.header_values("Record-Route")
                or subscription.request.header_values("Route") or any(subscription.dialog_filter)):
            return None
        resource = subscription.dialog_endpoint_id or subscription.feature_endpoint_id or subscription.mailbox_id
        lease = cls(resource, subscription.request.uri, dialog.local_uri,
                    dialog.remote_uri, dialog.remote_target_uri, subscription.request.header("Event"),
                    dialog.key.call_id, dialog.key.local_tag, dialog.key.remote_tag, dialog.remote_cseq,
                    dialog.local_cseq, subscription.dialog_version, expires_at)
        lease.validate(binding, local_gruu)
        return lease

    def validate(self, binding: SipRegistration, local_gruu: str) -> str:
        """Check the same allowlist on export and import. Never infer a missing counter."""
        if (binding.transport.upper() != "UDP" or binding.outbound or not binding.call_id
                or not isinstance(self.resource, str) or not 1 <= len(self.resource) <= 512
                or not re.fullmatch(r"[a-zA-Z0-9.!%*_+~'@=:-]{1,255}", self.call_id)
                or any(not isinstance(tag, str) or len(tag) > 255 or not sip.is_sip_token(tag)
                       for tag in (self.local_tag, self.remote_tag))
                or self.package not in RESTART_EVENTS
                or not re.fullmatch(r"[a-z-]+(?:;id=[a-zA-Z0-9.!%*_+~'-]{1,128})?", self.event, re.I)
                or type(self.remote_cseq) is not int or not 1 <= self.remote_cseq < 0x7FFFFFFF
                or type(self.next_cseq) is not int or not 2 <= self.next_cseq <= 0x7FFFFFFF
                or type(self.next_version) is not int
                or not (1 <= self.next_version <= 0xFFFFFFFF if self.package == "dialog" else self.next_version == 0)
                or type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at)):
            raise ValueError("Invalid subscription lease")
        # A refresh addresses our Contact, often with our GRUU. The dialog's
        # original To URI still identifies the monitored destination.
        target = _direct_uri(self.local_uri).user
        contact = _direct_uri(self.contact)
        if (_direct_uri(self.uri, local_gruu=local_gruu).user != target
                or _direct_uri(self.remote_uri).user.casefold() != binding.username.casefold()
                or contact.user != sip.parse_sip_uri(binding.contact_uri).user
                or ip_address(contact.host) != ip_address(binding.source_host)
                or sip.sip_default_port(contact) != binding.source_port):
            raise ValueError("Subscription address does not match the registration")
        return target

    def request(self, expires: int) -> sip.SipMessage:
        """Restore the watch, never the body of a previous feature command."""
        return sip.SipMessage(method="SUBSCRIBE", uri=self.uri, headers=(
            ("From", f"<{self.remote_uri}>;tag={self.remote_tag}"), ("To", f"<{self.local_uri}>"),
            ("Contact", f"<{self.contact}>"), ("Call-ID", self.call_id),
            ("CSeq", f"{self.remote_cseq} SUBSCRIBE"), ("Event", self.event), ("Expires", str(expires)),
        ))
