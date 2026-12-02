# Conversation identity and participant ownership

`EndpointCallSession` owns the public conversation identity and lifecycle.
`CallLeg` owns one participation and its permanent signaling and media resources.
Account identity, public conversation ID, SIP wire Call-ID, participant ID and
browser document ID have different lifetimes and must remain distinct.

## Accounts and browser controls

A card, popup or dashboard controls an existing account through the user's
normal Home Assistant session. It does not use a SIP password, send REGISTER
or become an additional account. Rendering another card does not create a
participation. Cards in one document share their media engine; another page
can observe the account without acquiring its media.

The answered participation retains its HA user and its authorized document.
Closing its WebSocket releases that transport lease, not the document pin.
The same document can obtain a fresh lease on reload while the call and its
permissions remain valid. Another document cannot take over merely because
the previous socket disconnected. Controller ownership remains scoped to the
participant's account when a local connection becomes a SIP or application
connection. A transfer carries the answered participant's controller with it.

## Public and protocol identifiers

The public `call_id` is immutable. Forwarding, parking and pickup retain their
conversation. An attended transfer retains C1 and absorbs the consultation C2;
it does not create a third public conversation. Events expose
`absorbed_call_ids` on C1 and `absorbed_into_call_id` on C2. Terminal events for
C2 retain C2's own generation and participants.

A SIP dialog can move under C1 while keeping its original wire Call-ID and
tags. `resolve_session_id` is protocol lookup. Public control uses
`control_session` and rejects an absorbed ID before dispatch, including an
obsolete `replaces_call_id`. Consequently a delayed hangup or DTMF command for
C2 cannot act on C1 even when a surviving SIP wire happens to use C2's string.
Incoming signaling operations resolve the current UAS participant rather than
assuming that the public ID still names the original wire dialog.

An RFC 3891 INVITE stages its new incoming CallLeg under C1 without publishing
its wire ID in protocol lookup. Until the common commit, a CANCEL of that
pending transaction cannot end the established C1. The accepted cutover moves
the retained destination from C2 to C1 and only then indexes the new wire.
Rollback removes the exact staged participant and keeps both existing calls.

## Permanent transports and replaceable consumers

RTP and RTCP sockets, codec state and allocation leases belong to their
permanent `MediaLeg`. Browser frame queues and document leases belong to the
actual `CallLeg.frame_transport`. Both use `MediaPort` and the same exact
attachment protocol. `MediaConnection` changes consumers synchronously; it
does not manufacture RTP ports for a local frame connection.

`BrowserMediaConnection` borrows the session's actual participants. It has no
separate call registry, participant state machine or claim authority. Its
snapshots read those participants. Local projection listeners publish already
committed facts and cannot reconstruct a departed leg.

A ring-group call uses that same participant from its first outgoing
projection. Selecting an HA recipient adopts the actual ringing winner and
caller in the common transaction. It neither creates a second browser-origin
leg nor removes and recreates the two participants when their media connects.

Moving an answered browser from C2 to C1 keeps the same CallLeg and frame
transport. A document lease issued for C2 is replaced by a proof for C1 at
successful publication. Failure preserves the original lease and queued
frames. Closing C2 releases only consumers that still belong to C2; the
surviving participant and its new lease remain live. A media allocation's
internal identity can retain its original allocation namespace. Runtime lookup
uses the actual CallLeg's owner after reparenting, without relocating sockets.

## Publication, rollback and retirement

`SessionHandoff` encloses membership, claims, resource ownership, controller
changes and correlation in one synchronous operation. The media commit accepts
all participating sessions, so an outer state flush cannot fail after an inner
connection has already declared success. Every call snapshot is prepared before
any event sequence or committed projection in that batch advances. A failure
restores participants, claims, pending media promotion and exact attachments.

Rollback is fenced by the exact installed attachment. An older operation cannot
detach or restore over a newer connection. A failed operation closes only its
new resources; borrowed transports remain with their original owners. Once
publication succeeds, descriptor release, WebSocket handoff and predecessor
cleanup run after that boundary.

`SipLegControl` contains the UAC/UAS distinction for participant retirement.
Its prepared retirement removes the departed participant at commit and keeps
its closer session-owned. Normal retirement waits for the existing REFER usage
to settle; terminal session cleanup does not wait back on that REFER task.
Retired signaling IDs fence late callbacks for the rest of the conversation.
The CallLeg closer quiesces its transports before running its signaling closer
and closes its frame adapter even if its RTP adapter reports a cleanup error.

## Behavioral evidence

The focused regressions cover immutable IDs and stale commands, real HA service
authorization, real Chromium media admission and reload, participant adoption,
SIP Replaces, both transfer orientations and injected publication failures.
Tests assert exact retained objects, descriptors, media state and leases, plus
PCM delivery and complete cleanup where the scenario uses live media.
See `tests/README.md` for the separate software, native HA, browser and
independent peer lanes and their dependency boundaries. A laboratory witness
does not qualify physical phones or a deployed PBX.
