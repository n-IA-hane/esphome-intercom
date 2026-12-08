# Outgoing attempt completion

## Ownership

Every production initial outgoing INVITE and final-response observation enters
`outbound_dial.py`. The protocol implementation retains its transaction task,
early-dialog branches, provisional SDP callbacks, PRACK and CANCEL/late-200
handling. `OutboundDial` owns the application attempt and final result, not a
second call, media transport, port reservation or routing policy.

`async_start_outbound_dial` returns at the first progress response. Browser
origination can publish its state/media descriptor before the lifecycle joins
`dial.wait()`. An inbound bridge can register its owner and return 180/183 before
the final answer. The wire transaction continues in both cases. Calling `wait`
more than once joins the same task and result; it never creates another wire
reader. Cancelling its owner requests cancellation of the physical attempt.
The existing session/candidate still retires the leg and releases its leases.

`async_dial_outbound_leg` uses that same operation for consumers which need a
final result before arbitration. Its `OutboundLeg.dial_attempt` records the
operation used by the physical candidate. Existing first-answer, sequential,
conference and paging selection policies remain in their current owners.

Ringing budgets remain explicit. `None` and configuration zero mean unlimited;
a positive budget starts at first progress, or actual INVITE transmission for
paging. The deadline is absolute, so delayed publication cannot restart it.
An answer already accepted when the deadline fires wins the race. Application
expiry is `no_answer`; a transport timeout remains `timeout`. Final outcomes
retain the original result, SIP status and phrase alongside a closed public
`TerminalReason` and diagnostic detail.

The two response waits formerly inside `outbound_bridge_commit` are removed.
All four callers already select an answered candidate before media commit.
Trying to publish an unanswered candidate now fails before resource adoption;
its original candidate owner retains responsibility for cleanup.

## Primary-source comparison

The primary documentation was re-read on 2026-12-02:

- [Asterisk, Early Media and the Progress Application](https://docs.asterisk.org/Configuration/Applications/Early-Media-and-the-Progress-Application/)
  distinguishes progress from answer: media can be delivered before the call
  is answered, and sending audio without coherent progress signaling leads to
  different terminal behavior.
- [FreeSWITCH, Media Handling](https://developer.signalwire.com/freeswitch/media-and-codecs/handling/)
  describes `pre_answer` sending 183 with SDP while the call remains unanswered.
  It separately describes independent RTP termination on both legs in normal
  media mode.

The design inference is narrow: observable progress and usable early media must
not be blocked behind the final answer or treated as acceptance. This motivates
the two-stage attempt interface and preservation of the existing provisional
media commit callbacks. Neither source defines this project's browser READY
contract, stable call identity or timeout-zero semantics. Those remain project
requirements verified by its own tests. Reading these documents is not an
interoperability run against either PBX.

## Verification boundaries

`test_outbound_dial_boundary.py` scans every production Python module, including
lifecycle and media commit code. Only the application driver and protocol
implementation may invoke INVITE or observe its final response. The scan is
not a list of selected migrated features.

Driver tests exercise first progress, immediate and delayed final responses,
back-to-back 180/200, shared result/diagnostic snapshots, unlimited zero,
INVITE-based paging deadline, cancellation, publication failure and answer/expiry
races. Runtime tests cover the existing browser lifecycle, stale ownership and
remote BYE. `test_outbound_dial_paths_ha.py` drives both browser origination and
inbound routing with a real listener and a controlled UDP peer, withholding the
final response while checking publication, then answering, rejecting or
cancelling. Existing early-media PCM, RTCP, browser and trunk suites provide the
media regression checks; an absent test execution is not a passing result.

## Accepted answer and media publication

An immediate `200 OK` previously let the public originate action return and
publish `in_call` while the detached lifecycle task still had to acquire the
permanent audio owner. A camera action in that interval could see an accepted
SIP dialog without audio. The wire camera tests reproduced this both with and
without an initial video stream.

The lifecycle now uses one completion operation for immediate and delayed
answers. It admits the accepted contract on the existing signaling leg before
committing `in_call`. An already answered originate waits only for that local
media admission. Ringing still returns immediately, final completion stays in
its watcher, and neither path waits for browser READY. The origination feature
no longer publishes the same result ahead of this completion boundary.

The two admission-barrier cases in `test_outbound_lifecycle_runtime.py` suspend
media preparation and verify that no `in_call` observation escapes before a
bound audio owner exists. The existing camera wire cases retain their queued
PCM checks across `488` and successful camera changes, including permanent
socket, codec, sender and lease identity. The preanswered explicit-UAC witness
in `test_source_video_updates_ha.py` observes the common `MediaConnection`,
actual bidirectional UDP PCM before optional video settlement, and video
packets afterwards; an attempted UAS lookup fails that test.
