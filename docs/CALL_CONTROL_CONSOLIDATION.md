# Call control and participant boundaries

This document describes the ownership rules implemented by the consolidation.
A green subset of tests is development evidence, not qualification of a delivered
commit. The delivery report must identify the exact source tree and the commands
executed on it, including independent-peer and browser cases that could not run.

## Authority is an object belonging to the existing session

`CallSession` in [`pbx/call/session.py`](../custom_components/voip_stack/pbx/call/session.py) remains the conversation owner. Its `control` is a revocable
operation authority, not a second call registry or lifecycle. A concrete local
application binds to that authority. Handoffs save and restore the exact control
object along with the participant graph, media attachments, claims and state.

An asynchronous operation captures the control before waiting and checks object
identity afterwards. Two applications of the same kind do not share authority.
Restoring a previous application after failed publication restores its original
authority; changing a descriptive label cannot substitute for that restoration.

`owner` remains a compatibility/diagnostic description. Production operations
use `expected_control` or `CallPrecondition.capture` from `pbx/call/snapshots.py`;
feature code must not select behavior by comparing owner labels. The global architecture test rejects
new such comparisons, including in newly added modules.

A session observation can update an admitted browser leg. It cannot create a
participant from `owner="ha_softphone"`, revive a closed leg, or recreate a
released claim. Browser origination, inbound reception, group admission and
conference admission materialize their participants explicitly. An active frame
attachment retains control of that participant's media state.

## Responsibility map

| Responsibility | Authoritative operation | Boundary-specific work |
| --- | --- | --- |
| Park a conversation | `pbx/park.py::park_call` and `ha/composition/participant_control.py::ApplicationHandoff` | Participant drivers prepare the retained SIP or browser source and retire only the leaving participant. |
| Receive a ringing or parked call through a service | `pbx/pickup.py::run_pickup` | The receiving phone driver supplies an ordinary route offer or an offer into the existing fork. A parking slot contributes its reservation. |
| Receive an incoming SIP pickup offer | `ha/sip/pickup.py::prepare_incoming_pickup` | One SIP answer adapter prepares the existing media connection for either a directed target or a reserved slot. |
| Admit and settle pickup ownership | `PickupClaim.install`, `require_current`, `complete`, `release` | Shared by service offers and incoming SIP offers; a slot lease is a reservation, not another call authority. |
| Transfer an established participant locally | `pbx/transfer.py::blind_transfer` and `attended_transfer` | Retained-source drivers stage and restore their own membership; the forward operation owns destination routing. |
| Delegate a SIP transfer | `drivers/sip/transfer.py` and `drivers/sip/sip_leg_control.py::SipLegControl` | Exact live leg, wire identity, dialog direction, URI and REFER transport stay inside the signaling boundary. |
| Record current audio | `pbx/bridge/recording.py::recording_connection` | The participant driver attaches a tap to the committed connection; it does not allocate another receiver. |
| Forward through a public phone service | `ha/services/softphone_forward.py::async_forward_phone_call` | Existing phone adapters translate the selected phone's authorization and active-call selection. |
| Compose destination offers | Existing account/fork and endpoint dialer | Actual HA bindings and SIP Contacts supply offers; group policy does not inspect a configured phone kind. |

## Parking is one topology operation

The three former topology implementations, `park_local_browser_call`,
`park_browser_sip_call` and `park_established_sip_call`, are removed. A parking
command selects the leaving participant and slot. The common operation prepares
replacement media, commits one `SessionHandoff`, attaches `ParkingCall`, and then
drains the retired transport. SIP caller/callee differences remain in participant
and signaling drivers. `pbx/park.py` does not choose client/server, reconstruct
role-dependent dialog addresses, or manage independent media sequences.

The retained participant is not redialled. Its existing leg, signaling identity,
media ownership and conversation identity survive the cutover. Failure before
commit rolls back prepared resources and restores the original authority.
Failure after a committed cutover follows terminal cleanup rather than attempting
to resurrect a transport already retired.

## Pickup separates a reservation from a receiving transport

A directed service pickup and a slot service pickup enter the same `run_pickup`
operation. That operation admits one `PickupClaim`, prepares the destination
through the normal forward/fork machinery, waits for the committed receipt,
checks the exact session generation and selected endpoint, settles the reservation
and releases its claim. The slot ingress no longer has a separate forward/wait/
answer algorithm. `ParkingCall.restore_failed_pickup` owns only restoration of
its retained media and slot after routing failure.

An already active fork keeps its existing answer arbiter. Pickup contributes an
offer through a SIP or browser candidate driver. It does not create another fork
or replace the group's business deadline. `None`, zero and configured ring
limits retain their established meanings.

An incoming SIP INVITE already supplies the receiving offer. Its one answer
adapter uses the same pickup admission/settlement claim and the existing
`prepare_pickup_connection`/`AnswerTransaction` machinery. Directed and parked
SIP ingress differ only in target lookup and an optional slot reservation. This
adapter must preserve accepted media, source answers, rollback, retirement and
cancellation cleanup; it is not a second implementation for UAC versus UAS.

The claims also protect answer authorization. A browser pickup authorizes only
its selected browser endpoint and exact call token. SIP pickup admission grants
no browser answer authority. HA user/controller identities remain attached to
the retained participants.

A phone's command membership is its current session claim, not historical
source/destination metadata. Media admission also requires the actual live
browser participant. The HTTP ownership boundary captures that participant's
identity and session generation before waiting; it rechecks them after owner
handoff and WebSocket upgrade. A released participant cannot reclaim media while
the retained conversation continues, and an absorbed consultation identifier
cannot serve as a command alias. A retained user's reconnect and document
ownership remain governed by the existing per-participant controller contract.

## Origination returns the completed operation's identity

The browser phone adapter serializes the origination result returned by the
operation. Local calls, groups, conferences, SIP calls and pickup each provide
their own accepted conversation identity and participant state. Group startup
returns the session it admitted, so the caller does not resolve a possibly newer
call after an await. Pickup reports the retained conversation it recovered.
The service does not reread card state or infer an identity from the most recent
active call on that account. A deliberately stale card render is covered through
the public Home Assistant call service for both local and SIP destinations.

## Transfer and permanent legs

`pbx/transfer.py` and `pbx/park.py` operate on permanent participants and their
prepared connection contracts. `drivers/sip/transfer.py` resolves REFER and
Replaces against the actual SIP participants; `SipLegControl` owns their native
signaling and retirement. Retained media negotiation belongs to
`drivers/sip/retained_offer.py`, and HA composition supplies routing ports without
creating another conversation owner.

The temporary command adapter does not store call state or register another
call. Its validity is the existing session token, current control, permanent leg
and accepted dialog. A reference to an absorbed consultation remains invalid.
The original conversation identity survives an attended transfer; protocol wire
Call-IDs continue to identify their own SIP dialogs.

## What the boundary tests enforce

`tests/test_call_control_boundary.py` scans every production Python module with
`rglob`, not a list of previously known feature files. It rejects operational
owner comparisons, endpoint-kind dispatch in policy, and legacy label guards
at feature call sites. It also scans metadata `endpoint_kind` comparisons and
contains a synthetic new-module test so a new feature is checked by default.

Configured kinds remain necessary at explicit boundaries: configuration and
migration, directory decoding, native authentication, physical/HA control
adapters, transport admission and read-only diagnostics. The allow-list documents
those responsibilities individually. It is not permission to move feature
orchestration into one of those modules. Actual media attachment identity checks
(`attachment.owner is connection`) are distinct from call-owner string selection.

Dedicated gates prevent role internals from returning to the three topology
features and prevent a slot-specific service forwarding algorithm from returning.
Behavioral tests additionally cover exact-control rollback, stale callbacks,
retained browser identity, trunk access rules, public transfer routing,
preliminary-session retirement, fork pickup, deadlines and media cleanup.

## Pickup preserves the replaced destination's admission

A pickup changes the receiving participant, so its `PickupClaim` retains the
immutable `DestinationSelection` of the ringing destination. Conflicting active
offers cannot silently choose a less restrictive scope. A parking application
retains the selection of the participant that departed at the parking cutover;
the slot itself remains only a reservation. SIP INVITE and service pickup both
read that application fact, redirect the same choice to the receiving account,
and install it on the new permanent leg. An explicit external opt-in survives,
while a local keypad selection still rejects an external REFER after recovery.
The session's origin and account restrictions remain independent.

The parking regression exercises actual SIP/media, both incoming and service
pickup, opt-in and local scopes, and an injected cutover failure followed by
retry. It rejects the later provider REFER while duplex audio continues. This
was found during independent integration review: before the fix, successful
slot pickup produced a leg with no selection, even though directed SIP pickup
already preserved it.

## Browser preparation and delayed rollback

`BrowserConnectionPlan` captures the exact control of both the destination
session and the retained source session. A second application of the same type,
with the same owner label, call generation and permanent media, still revokes
the previous preparation. Descriptor staging and connection commit reject it.

`forward_application_to_browser` validates its captured control after the
answer, media reservation, browser readiness and media preparation waits. A
rollback rechecks the current control and exact staged resources after document
release and after media rollback. It cannot remove claims, restore metadata or
replace playback retained by a successor that committed during either wait.
Descriptor cleanup likewise preserves a descriptor adopted by the successor.
If the original preparation still owns its resources, cancellation, claim
release and restored application metadata publish in one state operation with
an explicit `TerminalReason.CANCELLED`, never an inferred forward occurrence.

The HA regression uses real sessions, application media, playback, document
owners and `SessionHandoff`. Deterministic readiness failure and both suspended
cleanup boundaries reproduce the former false `forwarded` event and successor
mutation. The same-type control replacement test also proves that the media
plan rejects stale admission without changing its retained socket/codec owners.

Browser admission commits its scoped descriptor, playback and actual browser
participant together before awaiting document readiness. The endpoint claim is
not enough: a generic destination/SIP leg cannot authorize a browser WebSocket.
The selected document opens the prepared consumer and sends its ordinary
`audio_ready`; only then is the source attachment replaced. Tests cover a new
participant and an existing ringing participant with an absent or stale HA
view, while preserving the original socket, codec and RTP sender identities.

## Shared account fork settlement

One logical account can own several native SIP offers and a browser offer.
`ForwardGroup.settle` commits claim release and the browser leg's terminal
outcome in one registry operation across all those offers. It cannot publish a
departure after the native offers release the account but before the browser
offer supplies its cause. The group still preserves the selected account's
claim when a different transport of that account wins.

The settlement regression varies zero, one and two SIP offers against cancelled,
busy and declined outcomes. It requires exactly one account departure, its actual
state and cause, and continuity of the source application and permanent audio.
These are real HA/registry and media-object tests; no SIP transaction is sent by
this isolated settlement test.
### Camera operation on a retained browser gateway

A gateway may outlive a call-control handoff while retaining the same audio
leg and browser descriptor. That permanent identity does not authorize an old
camera command to complete under the successor's control. `apply_camera`
captures the current `CallControl` and exact browser participant for the
operation, validates them through preparation and commit, and suppresses late
publication or consent compensation after revocation. A complete AV answer
already applied before a worker-finalization handoff remains with its current
owner; the old operation cannot roll it back.

The parked-camera race uses the production SIP peer and a synchronous
`SessionHandoff` while the source's re-INVITE is pending. It asserts the old
command is rejected, the successor's explicit camera grant survives cleanup,
and the existing audio owners, transports, sender and leases remain intact.

### A route abort retains its admitted control

`RouteAbortContext` captures the actual session and `CallControl` when the route
admits its rollback. A late abort cannot reacquire authority from a reused
public ID, an absorbed consultation or a replacement control with the same
diagnostic name. Settlement, source-resource removal, resume callbacks and
terminal publication require that captured authority. An intentional resume
uses the explicitly retained control and checks it again after its callback.

Cleanup still drains detached physical attempts. A participant already adopted
by another control keeps its signaling owner and reserved sockets. After the
asynchronous drain, termination rechecks the control and passes the captured
generation to the common terminal service. Forward-group aborts retain their
parent operation's control instead of looking up a new one at failure time.

Control identity alone does not grant ownership of the current routing slot:
admission from one router operation to another can retain the same control.
The abort context also captures its pending-route object. Group preparation
binds its own route before publication, and a late group abort keeps that
reference instead of recapturing a successor's route. A different pending
route revokes the old abort before settlement or after asynchronous cleanup.

An admitted routing operation also has an opaque lease on the same session.
`CallControl.admit_route` renews it only after the forward's source transition
succeeds, in the same graph publication. The lease is neither another call nor
another controller: it identifies work permitted under the current control.
Consuming a decision window does not erase it. An old abort therefore remains
revoked when a successor has already consumed its own window and is awaiting
media commit under the same `CallControl`. Nested browser decision windows and
the outgoing application's windows do not renew the parent operation's lease.

The negative regressions replace a generation or control before abort, during
attempt cleanup, and during a failed resume. A moved consultation signaling leg
cannot redirect the obsolete abort to the surviving conversation. The physical
resource case binds RTP/RTCP sockets: the adopted candidate keeps its exact FD
and lease while the detached candidate is closed and released.
The same-control regressions use the production forward admission and group
offer publication to install the successor, and require its route, source
invite and provisional media to survive the obsolete abort.
Publishing a browser candidate is an observation of that group's participant,
not an authority handoff. It preserves the group's control; cancellation after
publication must still drain and terminate through the admitted abort context.
The consumed-successor regression reproduces that routing ABA sequence before
releasing the old cleanup barrier. Additional checks preserve the lease when
source admission fails and retain the parent's abort after a child window is
published and consumed.
