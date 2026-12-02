# Routing context and terminal cause ownership

This checkpoint completes the destination-selection and terminal-cause parts of
the consolidation. It does not qualify the other parallel changes or the final
integrated tree. Integration must run the final software, HA and independent-peer
selection on that exact tree.

## Responsibilities and boundaries

| Responsibility | Authority and inputs | Removed responsibility | Intentional distinction | Behaviour and boundary gates |
| --- | --- | --- | --- | --- |
| Call origin | The session's `CallOrigin`; ingress and originating trunk enter at call admission. A topology change inherits the selected source's origin. | Destination selection cannot promote the call to an internal caller. | Origin is not a permission grant and is not the selected destination. | `test_routing_inheritance.py`, `test_routing_selection.py`, `test_routing_selection_admission_ha.py` |
| Account authorization | Session `CallPermissions`; retained participant identities survive topology changes. | `allow_external_numbers` cannot discard account restrictions. | An authorized keypad choice can still be rejected by account policy. | Restricted retained participant and external-origin tests; existing trunk policy tests |
| One destination choice | Immutable `DestinationSelection` owns target, source and admission scope. The HA forward adapter creates it; `RouteChoice`, `ForwardRequest` and the resulting route retain it. | `_collected_local_only`, its policy module, private dictionary keys and feature-local policy branches are removed. Proposal and routing caches retain the choice itself. | Explicit actions, configured forwarding and collected digits are distinct sources. The public opt-in authorizes only the current collected selection. | `test_routing_context_boundary.py`; collected-forward/local-policy HA suites; immutable/ambiguous proposal tests |
| Redirect and REFER inheritance | The selected operation is attached to its real `CallLeg`; a derived redirect retains the same source and scope before target admission. | A remote redirect can no longer erase the keypad restriction by rebuilding an unqualified destination. | Configured phone forwarding creates a new configuration-owned choice. Remote DTMF transport remains independent from local digit collection. | Redirect admission and REFER rejection tests; retained C2 leg transferred into C1; existing configured-forward and external-IVR suites |
| Terminal cause | `TerminationIntent` and `RouteAbortIntent` require `TerminalReason`; outcome adapters provide that enum and a separate diagnostic. | Lifecycle core no longer accepts an arbitrary string and normalizes it later. Application completion callbacks pass the intent directly. | Public cause, UI state, SIP status, remote phrase and diagnostic remain separate. Existing public vocabulary and SIP mappings are unchanged. | `test_terminal_cause_boundary.py`, `test_terminal_causes.py`, `test_terminal_causes_ha.py`, route-abort and endpoint-termination tests |
| External/legacy cause input | Explicit service, phone-control and protocol-result boundaries parse legacy text once. `DialOutcome` and `SipInviteResult` expose the typed outcome. | Features do not parse diagnostic sentences to decide a lifecycle cause. Unknown external text retains the existing `protocol_error` normalization and its diagnostic. | A failed attempt can be recovered without ending the conversation; no new public cause is introduced for every feature result. | Parser allowlist in the global AST gate; exact public key/status/detail assertions |

The route-decision cache belongs to generation-scoped `CallArtifacts`, not an
unstructured session metadata dictionary. It is cleared on settlement and is not
inherited from an absorbed consultation. The retained leg keeps its selection
when C2 is absorbed into C1; C2 remains invalid for subsequent control commands.

## Comparison with established PBX logic

Asterisk makes inheritance a deliberate operation: its single-underscore channel
variables cross one channel creation, while double-underscore variables continue
to descendants. That is a useful comparison for defining what follows a new leg,
but it is not an instruction to copy an arbitrary metadata dictionary. Here the
session owns caller and participant facts, the leg retains the choice that admitted
it, and an operation owns its immutable selection. The propagation rule is
expressed by those relationships and verified at handoff.

FreeSWITCH distinguishes setting a variable on the current leg from exporting it
to a future leg. Its public dialplan context also separates inbound admission from
trusted internal routing. Re-entering another context is an explicit routing
decision. The equivalent safety property here is that an inbound provider call
remains an inbound provider call even when the dialplan permits one external
destination. Configured forwarding is a separate authorized choice; arbitrary
remote redirects retain the restriction of the choice that produced their leg.

Asterisk exposes technology-specific and translated hangup causes separately per
channel. FreeSWITCH documents different incoming SIP-to-cause and outgoing
cause-to-SIP mappings. The two directions are not inverses. This product therefore
preserves the real SIP status and phrase alongside the canonical cause; an
application completion or a BYE does not manufacture a final INVITE response.
Operation outcomes such as transfer completion or losing a fork race do not
automatically become new public conversation causes.

Primary references checked for this change:

- [Asterisk variable inheritance](https://docs.asterisk.org/Configuration/Dialplan/Variables/Channel-Variables/Variable-Inheritance/)
- [Asterisk hangup causes](https://docs.asterisk.org/Configuration/Miscellaneous/Hangup-Cause/)
- [Asterisk cause mappings](https://docs.asterisk.org/Configuration/Miscellaneous/Hangup-Cause-Mappings/)
- [FreeSWITCH public context](https://developer.signalwire.com/freeswitch/dialplan/public-context/)
- [FreeSWITCH channel variables](https://developer.signalwire.com/freeswitch/reference/channel-variables/)
- [FreeSWITCH hangup causes](https://developer.signalwire.com/freeswitch/reference/hangup-causes/)

## Checkpoint evidence

The boundary tests were committed before implementation and failed on the old
marker and open cause constructor. The implementation then passed a targeted
151-test software selection with 20 subtests, 45 HA cases for collected forwarding
and public causes, and 57 HA adapter/admission/route-abort cases. These are focused
development regressions, not a substitute for one qualification run on the final
integrated tree. Test fixtures that intentionally supply legacy strings now use
the explicit input adapter; their expected public results remain unchanged.

No firmware compilation, installation, SIP registration for browser cards, or
physical-device result is included in this checkpoint.

## Integration review: accepted media and browser lifecycle

The integration review also removed independent UI authority from remote browser
re-offers. `browser_dialog_updates` and `media_renegotiation` now publish only a
`MediaObservation` on the current browser participant after the signaling owner
has installed the accepted contract. They do not format or push a card payload.
The permanent RTP owner, prepared codec work, generation checks, cancellation
and rollback remain the same. Unused `media_projection` properties were removed
from `PreparedBrowserAnswerMedia` and `BridgeCommitResult`.

| Responsibility | Authority | Inputs | Removed path | Retained distinction | Behavioral guard |
| --- | --- | --- | --- | --- | --- |
| Browser media view | Committed projector reading accepted contracts | SIP UAC/UAS commit notifications and camera observations | Direct store writes and event formatting in both re-offer features; unused secondary renderers | Audio comes from the audio owner, video from the accepted signaling contract | Real HA projector plus UAC/UAS media; accepted video survives audio-only contract normalization; remote video withdrawal clears cache and event while duplex audio continues |
| Browser outbound ownership | Current session, browser participant and endpoint claim | Originate, RFC 4916 identity update, outgoing attempt watcher | UI cache state/call-id checks as authorization | Historical source identity scopes cleanup only; a still-active transferred call is preserved | Real registry/projector tests for busy cleanup, answered media, late watcher, retired generation, exact endpoint identity and a deliberately stale UI cache |

The camera fixture now installs the real registry/projector and observes the HA
bus. Late-operation cases change canonical claims, participant retirement or the
captured generation; changing a cache is no longer treated as changing a call.
The wire format assertion remains 16 kHz/20 ms; browser capture/playback assertions
use the actual common browser audio contract (48 kHz capture and independent RTP
cadence). These focused development checks do not replace qualification on the
final integrated tree.

## Browser destination continuity

The independent integration review reproduced a missing authority on a browser
group offer: the SIP branch retained its `DestinationSelection`, while the HA
candidate and canonical browser participant did not. A subsequent pickup could
therefore lose the original keypad restriction.

| Responsibility | Authority | Inputs | Removed path | Retained distinction | Behavioral guard |
| --- | --- | --- | --- | --- | --- |
| Destination authority across browser replacement | Immutable selection on the actual `CallLeg` | Common candidate preparation, admitted 302 Contact, direct forward, application handoff and local connection commit | Browser offers created without the selected operation's authority; SIP-only assignment during redirect expansion | A configured route remains a distinct selection; replacing the signaling adapter does not replace the origin or permission subjects | Four real SIP ingress → browser offer → SIP pickup cases cover account/group and direct/302; local same-receiver rollback restores the exact former selection and media lease |

`BrowserLeg` carries the same immutable preparation value as `OutboundLeg`.
Candidate preparation binds it once; registration on the canonical participant
preserves it through ringing, answer, pickup and reattachment. A local connection
changes the value inside its existing session handoff, so preparation and failed
publication cannot silently rewrite the preceding participant's authority.
The focused four-case wire run and 51-case software run are development evidence,
not an aggregate qualification of the final delivery.

## Previously answered outbound ingress

The review reproduced a second audio commit barrier in
`outbound_bridge_commit`: when an ingress had already answered and no prepared
connection was supplied, a video re-offer ran before publishing the established
audio call. Refusal raised an exception and terminated the conversation. That
branch is removed. Delayed-offer and other already answered ingresses now enter
`PreparedMediaConnection.prepare_outbound`, exactly as retained forwarding and
pickup do. The common connection commits audio, then owns optional video recovery
and applies every accepted SDP revision through its permanent participant.

The regression pauses the remote video result at the signaling boundary and
requires an established session plus real UDP audio in both directions before
releasing either acceptance or refusal. The full outbound bridge module passes
22 cases; the direct and group delayed-offer wire cases also preserve their
published sockets and first RTP packets. These are development receipts.

The provisional-video test deliberately checks the permanent stream, RTP/RTCP
file descriptors, lease and participant identity. Its old offered connector may
be replaced by the common committed connector: retaining a superseded connector
object is not the lifetime contract. No assertion on stream identity, port
ownership, packet direction, termination or cleanup was removed.

## Ring-group terminal authority

`publish_ring_group_origin_state` was a remaining competing terminal path. It
observed a terminal browser leg without the final cause, immediately before the
same failure reached `RouteAbortIntent` and session termination. It had no
nonterminal caller. The helper and all orchestrator calls have been removed;
candidate settlement remains separate, while the origin's final state, cause
and actual SIP response now come from the single termination intent.

| Responsibility | Authority | Inputs | Removed path | Retained distinction | Behavioral guard |
| --- | --- | --- | --- | --- | --- |
| Group origin termination | Session termination intent and committed projector | Empty candidates, failed attempts, invalid winner, cancellation and exception | Feature-specific prepublication of the origin terminal state | Individual losing participants still settle; cancellation does not invent a final INVITE response | Real HA bus cases for busy, unreachable, protocol error and cancellation; an empty-group orchestrator run asserts exactly one source terminal event with cause and 480 status |

The former ring-group tests used standalone publisher mocks. They now install
the actual endpoint directory, call registry and projector, and also verify
browser candidate selection, exact generation, media presentation, and continued
settlement after one observation fails. These are development regressions;
final integrated-tree qualification remains separate.

Re-running the empty-group regression with the two preceding production files
restored produces two terminal events: one with stale `INVITE` method and one
with the final `SIP_RESPONSE`. The corrected production files pass all 22 cases
across the group, orchestrator-startup and inbound-browser routing modules.

## Delayed outbound transport outcomes

The final review reproduced another authority leak after an outbound watcher's
await: an old immediate failure or established dialog ending could terminate a
replacement attached to the same wire Call-ID. Both regressions failed against
the preceding implementation. The watcher now captures the admitted `CallLeg`,
checks that exact participant after each awaited outcome, and resolves a valid
dialog ending through that participant's current session. It does not use a
display cache, an owner label, or merely the continued existence of a Call-ID.

The 13-case lifecycle module includes late final/terminal results, replacement
clients, a changed control owner that retains the physical participant, and a
UAC with a distinct permanent identity. A genuine BYE still closes the retained
conversation; detached BYE or error outcomes leave its replacement untouched.

## Cancellation of an admitted automation action

The session records termination synchronously, before its asynchronous cleanup
task can cancel every owned action. A queued or just-resumed automation action
could previously observe that interval as a validation error. The application
now treats its exact admitted operation task as cancelled once the session has
committed termination. A newly submitted service request, or a control change
while the call remains live, still raises a validation error. No arbitrary
exception is translated and no cleanup path is added.

Both scheduling orders were reproduced: termination before the admitted task
first executes, and termination after its wakeup is queued but before cleanup
runs. The full automation-call module passes 52 cases, including the independent
control-revocation and late-service rejection checks.

## Receiver direction for an application request

An automation request is an incoming occurrence for its receiving application.
Its direction must not inherit the caller's outgoing phone projection. The
projector now renders that distinction from `AUTOMATION_REQUESTED`; routing
origin, account restrictions and the immutable destination selection do not
change. A regression uses the real registry, projector, HA event bus, VoIP
trigger and native Script for both a browser and an authenticated SIP account.
The trigger starts the unanswered wait and closes it with its existing timeout
cause, without answering or allocating media. No feature publishes a UI payload.

## Assist cutover and failed-route diagnostics

The forward authority remains current while Assist prepares its replacement
media. `AssistEndpoint` installs the Assist control at the actual media commit;
the earlier speculative owner transition is removed. Previously a rejected
flush restored that speculative Assist owner, so the guarded route rollback
could not restore its admitted predecessor. Faults before and after the first
media flush now preserve the exact control, frame connection, permanent streams,
file descriptors, leases, claims and queued audio. The same source can retry and
commit Assist afterward.

`TransferResult.detail` retains the exact diagnostic text independently of its
canonical `reason`, including resumed, terminal, and fallback route receipts.
The existing local browser and local-route fault tests now require both the
closed `PROTOCOL_ERROR` cause and the original injected diagnostic. They retain
all prior assertions on rollback, SIP retirement, media identity and retry.
The 21 relevant development cases pass, including the two new actual Assist
cutovers without a SIP listener. These receipts are not final-tree qualification.

## Retained browser offers

The REFER browser driver now admits its candidate claim, pending decision and
ringing participant in one `SessionHandoff`. The former split publication exposed
an `in_call` event for a destination that had not answered. An unsuccessful offer
records its own cancellation or no-answer cause with the common participant
release operation. It no longer publishes a generic forwarded departure.

After the awaited decision, the driver checks the same control and pending-route
identity. A cancelled old attempt cannot remove the successor's route or claim.
Four regressions fail against the preceding driver: cancellation, timeout,
publication failure, and revocation by a same-session successor. The six actual
SIP REFER outcomes and the typed-selection boundary pass after the change. The
tests also follow the old offer through the eventual source BYE, so a terminal
session projector cannot overwrite that participant's already committed cause.

Assist also validates the exact admitted control when publishing its prepared
connection. A new control of the same type and name installed during media
preparation revokes the old attempt. The regression reproduces the former stale
commit, then checks that the successor and the unchanged original media survive;
its rejected route receipt retains the exact validation detail. This is separate
from rollback to the old control, which is permitted only while that attempt's
route authority remains current.

## Automation admission and an outgoing retarget

A selected automation contact starts from its admitted application occurrence.
The initial routing projection may already name that contact while its media and
application do not yet exist. Destination-name fallback can no longer start a
second Script for that live, unadmitted request. Historical observations and
subsequent occurrences of the actual application keep their existing matching.

An announcement owns its outgoing attempt while a queued forward decision is
being processed, including a failure that resumes its original destination.
Queueing the decision and installing the next candidate preserve that exact
control and application; neither creates a replacement control from an owner
label. The wire regression checks the identity before and after the retarget,
alongside the original CANCEL, distinct new SIP dialog, audio and cleanup checks.

The route-abort regressions now use actual sessions, controls, pending invites,
media resources and the termination operation. They preserve the original
resume, consume-once, cleanup-order and cancellation assertions. Injections of
route failures separately require the closed cause and the exact diagnostic.
The targeted retarget and abort run passes 19 cases; these development receipts
remain separate from qualification of the final integrated tree.

## Public lifecycle and connected identity observations

The single HA writer fills `event_type` from the normalized lifecycle `type`
when no more specific occurrence was supplied. It preserves `state_changed` and
application occurrences. The first accepted answer therefore still wakes real
consumers that attach playback and send READY. Three existing voicemail paths
reproduced the omission; their answer, recording and race assertions remain
unchanged and pass after the correction.

The RFC 4916 observer commits the accepted identity and its UPDATE observation
together on the current browser participant. An identity-only UPDATE preserves
the media revision, video request and diagnostic; it does not pretend to have
renegotiated SDP. A stale observer cannot change the removed participant. The
retirement fixture now admits its browser leg explicitly and still checks two
distinct asynchronous retirement tasks and cancellation-safe draining.

The focused integrated development run passes 67 cases. Three attended REFER
cases requiring Baresip are explicitly excluded from that run after setup failed
because that executable was absent from its PATH. This exclusion is not a pass
or a qualification of independent-peer behavior.

## Manual filters and the same admitted application

The admission check for an automation request is shared by native device/entity
selection and manual destination filters. A SIP account calling an automation
contact previously started two Scripts: one from its early routing projection
without an admitted media source, and one from the application occurrence. The
existing collected-digit wire tests now run one Script, accept the caller, and
retain the original account's rejection of the later provider call even with
`allow_external_numbers`. Historic observations remain matchable; a current
request must belong to the exact admitted application and generation.

## HA transfers retain the same destination authority as REFER

Independent review found a path around the inherited selection: an HA command
could transfer an existing browser conversation directly to another browser,
before the common forward operation checked the departing participant's scope.
That local cutover also replaced the previous destination in the session's
authorization subjects. The new receiver therefore lost both its keypad scope
and a preceding account restriction. A regression uses the real local connection,
registry, transfer ingress and participant objects to reproduce the loss.

The current control selects the participant's unambiguous admitted selection;
command and REFER ingress use the same canonical admission check before changing
ownership or media. The local redirect installs that choice on its new leg and
preserves the prior authorization subjects in its existing SessionHandoff.
Forwarding to a SIP destination passes the same selection to RetainedTransfer.
A local alias may change the selected target spelling, never its source or scope.

Both local-only and explicit external scopes survive the browser handoff. The
test then attempts a provider transfer through the real HA transfer ingress:
local-only returns its original 403 cause before any connection/control change.
The preceding account's external-call restriction remains independently active,
and the retained participant, frame transport and origin stay identical.

## Accepted browser audio precedes optional local video preparation

The retained-browser outbound commit had a remaining blocking path: after the
independent SIP destination accepted its INVITE, `PreparedBrowserConnection`
still prepared the video codec before publishing the audio connection. The
regression pauses the actual video-relay preparation after that 200 response.
It requires the forward to finish and fresh PCM to flow in both directions while
the video worker remains paused. The preceding implementation times out there.

Only the already-answered outbound path defers these local video consumers.
Incoming pickup still prepares the complete answer before its UAS response.
The optional task belongs to the committed connection and session, checks the
exact control, generation, participant, signaling contract and media owners after
every await, and publishes its attachments in the common media transaction.
Video publication rollback restores the old descriptor and audio connection
before the state operation exposes any change. An accepted SIP contract is never
rolled back by a decoder failure or a superseded local consumer.

Five outcomes exercise this same real connection: successful video, a failing
codec worker, failure after attachment flush, a successor installed while video
waits, and retirement without releasing the paused worker. The last case first
reproduces a blocked retirement; cancellation now drains only the obsolete local
preparation. The permanent audio leg, stream, socket, lease and browser
participant retain their identities, the successor retains its exact attachment
tokens, and fresh duplex PCM still flows after settlement. Final termination must
leave no session, account claim or RTP allocation. These are development receipts;
the integrated candidate still requires its own recorded-tree qualification.
