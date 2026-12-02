# Conference participants and PCM transport

A room owns memberships and one mixing clock. Each common `CallLeg` owns its
permanent media transport. An attachment connects that transport to the mixer;
the attachment does not own the participant, signaling lifetime or socket pair.
Browser document reconnection replaces a lease on the same transport.

## One mixer connection

`ConferenceRoom._connect_member` commits a `MediaConnection` for every accepted
member. Its consumer contract is `PcmAudioPort`: prepare an application consumer,
receive PCM, advance a receive tick, and send PCM. `_input_frame` and `_mix_loop`
contain no endpoint-kind selection. Both RTP participants and browser PCM
participants enter the same input FIFO, 16 kHz / s16le / mono / 20 ms N−1 mixer
and output operation.

The RTP adapter remains `AudioMediaLeg`. It retains its accepted SDP, RTP/RTCP
sockets, codec resources, packet clock, comfort-noise handling and directions.
The adapter installs SIP application offer handling. Moving a participant into
the room does not allocate another UDP pair or replace its codec owner.

The browser adapter is `FrameAudioPort`, a `MediaPort` with real PCM input/output
formats. It converts and reframes PCM at the adapter boundary. It has no SDP,
RTP payload type or RTP socket. The descriptor contains `frame_audio`; its
`input_format` and `output_format` are the formats advertised to the browser.
The former `conference_queue`, `local_out`, `push_ha_audio` and conference-only
WebSocket worker are removed, rather than retained behind a new facade.

## Independent lifetimes

The shared HA WebSocket ownership layer continues to admit and pin the browser
document. The PCM adapter does not introduce another account, login or SIP
registration. The admitted owner token leases the existing `CallLeg.frame_transport`.
Every ingress frame checks that token and the current call generation and leg.
Replacement wakes old readers; late release cannot remove a successor lease.
A document disconnect releases its lease and buffered PCM, while the call,
member, transport and mixer remain available for the same document to reconnect.

Output queued for a consumer carries that exact attachment. A later connection
cannot transmit the retired destination's queued samples. An atomic rollback
restores the previous attachment and therefore its valid queued samples, while
samples from the failed destination are discarded. The mixer also checks its
input attachment before consuming a previously queued microphone frame.

Explicit hangup still closes the common participant through its call lifetime.
Quiescing its transport revokes the document and wakes the WebSocket workers.
Independent conference calls keep independent Call-IDs and membership resources;
removing one does not remove another account's membership. The last member
closes the room and joins its existing mixer task.

Admission also captures the member's exact call generation and revocable
`CallControl`. The common outbound driver may finish after an invited member
has ended, and media start may yield after a successful SIP answer. Both
boundaries recheck that authority before committing a mixer connection.
Media attachment and membership ownership cannot create a missing session.
The old lazy session lookup in those paths could recreate a terminated member;
its exception cleanup could also terminate a newer call reusing the Call-ID.

Every membership retains its control, and asynchronous member cleanup presents
the captured generation to the common `EndpointTerminationHandler`. The common
termination service retains that generation between synchronous claim and
asynchronous drain. It cannot redirect a late teardown to a successor. If the
same live participant has moved to another application, the old conference
attempt releases its reservation without closing the retained transport.

## Occurrences and lifecycle

Room and membership occurrences pass through `fire_call_occurrence`. The
application supplies the occurrence name and room details; the common adapter
reads the committed session/participant snapshot after a state batch. Room
occurrences without a Call-ID have no invented call state or terminal cause.
They do not arm phone policies or claim the logical call's terminal summary.
Delayed membership removal supplies its captured generation, so even an
occurrence cannot be attributed to a successor that reused the Call-ID.

The former `state=conference_participant_joined` publication was a functional
bug: SIP normalization interpreted that label as `transport_unreachable`,
which caused an answering card to release its valid media ownership. The
lifecycle publisher now rejects noncanonical state labels before any side
effect. Membership events retain their own event/type and the actual committed
state, so an application event cannot masquerade as an answered/failed call.
The HA Event Entity adapter preserves this distinction with the browsable
`application_occurrence` type instead of deriving another `answered` occurrence
from an already established member's snapshot.

## Primary-source comparison

Primary documentation was read on 2026-12-02:

- [Asterisk Bridges](https://docs.asterisk.org/Fundamentals/Key-Concepts/Bridges/)
  separates the channel's communication path from the bridge that exchanges
  media among channels. A channel can leave a bridge and continue its lifetime.
- [Asterisk ConfBridge configuration](https://docs.asterisk.org/Configuration/Applications/Conferencing-Applications/ConfBridge/ConfBridge-Configuration/)
  gives the bridge its internal sample rate and mixing interval, independently
  of participant technology. Its default interval is 20 ms.
- [FreeSWITCH conferencing](https://developer.signalwire.com/freeswitch/applications/conferencing/)
  describes named rooms, separate members, room mixer rate/interval, and separate
  speak/hear controls. Room cleanup follows member lifetime, with configurable
  application policies such as closing after an end-conf member leaves.

The applied inference is limited: transport ownership belongs to the participant,
while membership, mixing rate and cadence belong to the room. The project's
sticky browser document and common Call-ID/cleanup contracts are its own
requirements. Documentation comparison is not an interoperability run or a
claim that this PBX implements all Asterisk/FreeSWITCH conference policy.

## Verification

The boundary test scans production Python for the removed entry points and
checks that the common connection/input/mixer code does not branch on endpoint
identity or choose an implementation with `isinstance`.

Behavioral tests exercise N−1 mixing, codec/socket identity, comfort noise,
receive/transmit directions, bounded queues, input quanta, a deterministic 20 ms
clock under burst ingress, stale queued data, exact attachment rollback,
revoked documents, stale call generations and cleanup after failed WebSocket
startup. Native HA services and HTTP WebSockets exercise three accounts in two
complete conference cycles, concurrent hangups and immediate account reuse.
Three real Chromium documents additionally supply distinct microphone tones;
an independent FFT checks each received N−1 mix from CDP-captured PCM. A real
reload verifies the same participant, port and mixer with a new document lease,
followed by concurrent hangups and resource quiescence. It uses HA control and
signed media URLs, without SIP registration or forced media readiness.
The SIP media transition suite checks accepted hold/reoffers and two-way PCM on
both incoming and outgoing conference participants. Test receipts name the
exact commit or worktree diff and distinguish development runs from the final
integrated-tree qualification.
The independent SIP peer additionally verifies CANCEL followed by a late 200,
with ACK/BYE cleanup while the room owner remains live. Real media-start
barriers cover termination after answer, reuse of the Call-ID, and a committed
application handoff. A stale completion must neither rejoin the room nor close
the successor's session, attachment, socket pair or codec owners.
