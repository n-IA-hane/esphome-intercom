# Media negotiation contract

VoIP Stack uses ordinary SIP offer/answer and RTP. Every phone is negotiated from
its enabled codecs, real implementation capabilities and the descriptions it sends.
An ESP, a desk phone and a trunk use the same rules. Home Assistant controls and
hardware provisioning do not supply a second media protocol.

## Ownership and data flow

`core/media` is the sole owner of codec, sample-rate, channel, packet-time,
payload-number and telephone-event decisions. Its codec registry describes the
implemented wire formats. Packet-time arithmetic and payload history are shared
primitives. SIP clients and listeners parse messages, run transactions and commit
the resulting contract; they do not select another format after negotiation.

The engine handles creating an offer, answering an offer, applying an answer and
renegotiating an established leg. A leg contract records transmit and receive
separately, including accepted alternatives. The bridge planner decides whether
each direction needs payload relay, reframing, PCM conversion or transcoding.
The media owner executes that plan.

The public SDP wrappers accept the same `MediaCompatibility` value as the
negotiator. A contact adapter translates its profile before calling
`build_offer_directional`, `negotiate_directional` or
`negotiate_answer_directional`; the core never imports that adapter. Parsing
optional wire mappings uses `offered_pcm_formats(..., optional_mappings=...)`.
The old internal `allow_dahua_pcm` / `include_dahua_pcm` wrapper arguments are
replaced by these neutral inputs. Contact settings and the SIP client adapter
retain their existing configuration behavior. The complete SDP API can be
imported and exercised with only the core package present.

A codec is usable only when enabled and its actual encoder or decoder is
available in the required direction. Codec availability is not inferred from a
library package name alone. Unsupported descriptions receive an explicit refusal.

## Standard descriptions and directional preferences

For an ordinary new two-way call, the PBX selects the highest-ranked mapping
that both parties can encode and decode. Without current capability evidence
or a supported wire-compatibility profile, the initial offer contains the
available codecs from Opus, G.722, PCMA and PCMU, in that order. Phones use
automatic negotiation without global or per-account codec preference lists.
A trunk allowlist only filters permitted codecs; its order never ranks them.
Explicit directional capabilities can select a different mapping in each
direction. Compatibility profiles can also request peer ordering. An
established leg prefers its current mapping while it remains feasible.
The receiver accepts the payloads it negotiated, including alternatives in
the answer. [SDP offer/answer, sections 5.1, 6.1 and 7](https://www.rfc-editor.org/rfc/rfc3264.html#section-6.1)

The maintained full profiles prefer 16 kHz speech in 20 ms packets for microphone
transmission and 48 kHz in 10 ms packets for speaker reception. They also implement
the alternatives they advertise. The receive envelope and its buffer capacity
are independent of the transmitter's preferred packet-size budget.

These are endpoint capabilities and preferences, not a PBX exception for ESPHome.
Compatible ordinary phones may choose G.711, G.722, Opus or another mutually
supported format. Different calls and directions may use different contracts.

`ptime` describes the local receiver's preferred packet duration. The value in an
offer and the value in its answer can differ. `maxptime` is a hard receive bound
for the media section. A fixed implementation packet set remains binding. An
advisory minimum does not force a codec downgrade when a valid shorter duration
exists. See [RFC 3264](https://www.rfc-editor.org/rfc/rfc3264.html#section-5.1) and
[RFC 8866](https://www.rfc-editor.org/rfc/rfc8866.html#section-6.5).

Packet durations use exact sample arithmetic. A candidate must have an integral
sample count, fit the applicable transmit budget and be producible by the local
implementation. The receiver separately validates wire size, framing and actual
duration. Preferred packet time is not a reason to discard a longer valid packet
inside the declared envelope.

## Capability evidence

SIP OPTIONS and negotiated SDP provide evidence for the individual Contact and
its signaling flow. Codec geometry, receive preferences and fixed packet-time
support are separate facts. A receiver's `ptime` does not prove the sender's packet
set. Incomplete evidence is not promoted into a complete declaration.

The initial offer to a registered Contact can be narrowed using a fresh
OPTIONS response from its signaling flow. The observation expires within five
minutes or at the end of the registration lease, whichever comes first.
Replacing the Contact or its credentials invalidates the observation. If discovery
finishes while a source is being prepared, the admitted cold Contact can use those
fresh media facts when its offer is built. Its identity, URI, priority, lease and
routing policy remain those of the admitted target; a different binding supplies
no replacement facts. On a
488 to this narrowed offer, the caller can retry once with the normal baseline
offer. The retry still honors any trunk allowlist and supported compatibility
mapping. A phone without usable OPTIONS can reject that baseline with 488 if
it supports only a disjoint linear format; registration does not supply the
missing capability declaration.

The HA card is a local client of an account using the integration's existing
WebSocket media transport. The browser sends 48 kHz, 16-bit mono PCM in 10 ms
frames and receives the same PCM format in 20 ms frames. The PBX converts
and reframes the media for the independently negotiated phone leg. A voice
application can receive 16 kHz while a browser or telephone uses 48 kHz.

Frame duration describes the number of samples in a message, independently of
packet arrival spacing. The existing connection clock forwards complete document
frames cooperatively, without filling an empty unpaced output with silence. The
browser's playback worklet owns its adaptive jitter buffer. Paced RTP outputs
retain their negotiated clock and existing playout policy; codec conversion and
reframing remain in the PBX.

## Payload mappings and renegotiation

Answers use the offer's payload mappings where required by offer/answer. Sending
uses the mapping declared by the receiver. Static assignments remain fixed;
dynamic allocation never evicts a live or previously used meaning.

Payload history is retained for each receiving namespace through re-offers and
offerer changes. Reusing a number for a different meaning is refused while the
old media contract remains intact. Invalid media inside an already accepted 2xx
is handled by the dialog owner with the required ACK and recovery or teardown,
not by sending a new 488 response.

An established primary mapping is preferred when still legal. New packet-time
or format limits are applied by the engine before commit; keeping a mapping does
not authorize retaining an obsolete `ptime` above a newly offered `maxptime`.
Media allocation, signaling acceptance, commit and rollback have one owner.

## Codec-specific rules

- G.722 has an 8 kHz RTP clock and 16 kHz decoded audio.
- L16 and L24 use network byte order. Vendor PCM byte-order differences require
  an explicit interoperability profile derived from SIP/configuration evidence.
- Opus uses `opus/48000/2` on the wire. Its sender hints, receiver preferences and
  hard limits have different meanings. An answer describes our receiver; the
  peer's receive limits constrain our encoder. See [RFC 7587](https://www.rfc-editor.org/rfc/rfc7587.html).
- Opus payload compatibility is directional. Unequal hint strings alone do not
  require transcoding, but a relay must satisfy the destination's receive bounds.
- Opus validation reads the packet framing and actual duration, including the
  hard 120 ms packet limit. Byte count alone cannot enforce `maxptime`.
- Optional codec implementations remain optional and are advertised only for
  directions supported by working adapters.

## RTP reception and forwarding

The receiver validates source address and negotiated payload before accepting a
stream. It tracks sequence numbers, duplicates, ordering and guarded SSRC changes.
A legitimate new SSRC requires validation; an arbitrary packet cannot replace a
current source. Decoder, converter and timestamp state change coherently.

A payload relay preserves sequence gaps and timestamp progression with a stable
mapping. It does not turn a duplicate into a fresh packet. It owns no audio decoder
or periodic playout timer. A decoding path uses bounded reordering and a one-shot
deadline only while an incomplete ordering window exists. The deadline is canceled
on close or reconfiguration. Recording observes native decoded PCM once.

PCM conversion preserves streaming phase and sample accounting across blocks.
Downsampling filter length follows the rate ratio. Quality is qualified from the
production converter using independent signals, not a copy of its filter kernel.

Audio RTCP is explicitly disabled in descriptions where the implementation does
not provide it. Video RTCP is handled separately. Reports and feedback must refer
to the RTP stream and SSRC actually presented to the peer.

## Telephone events

Transmit and receive each negotiate a payload, event set and clock. Prefer the
active audio clock when mutually offered; use the 8 kHz alternative only when
negotiated. SIP INFO is a fallback only on a leg that can carry it.

A bridged press retains progress, duration and end semantics. Long events use
RFC 4733 segments instead of clamping at 65535 clock ticks. IVR continues to receive
one logical digit per press. Duplicates and terminal repeats do not create new
digits. See [RFC 4733](https://www.rfc-editor.org/rfc/rfc4733.html).

## Video intent and feedback

Audio-only origination does not add video because a peer happens to support it.
Receiving video and sending a camera are separate call intents. A receive-only
video call does not require permission to capture the caller's camera. Incoming
answers respect the offer and the selected receive/send preferences.

Adding or removing video uses normal renegotiation and preserves unaffected audio.
When two participants already have usable accepted audio, connecting that audio
does not wait for optional video recovery or video-worker startup. The connection
first publishes its duplex audio consumers and held video streams. Its owned
optional operation can then negotiate and attach video on the same permanent legs.
An initial unanswered SIP offer still requires a complete admissible answer before
its connection can publish.

A successful optional re-INVITE carries a complete accepted SDP contract. Apply
its audio codec, packet time, target, direction, DTMF and RTCP changes to the current
permanent owner even when `m=video 0`, incompatible video with conversion disabled,
or video-worker failure leaves the conversation audio-only. Never restore the
preceding contract after that audio connection has committed. An optional operation
that becomes stale cannot replace or roll back a successor's attachment tokens.

`488` and `491` preserve the previous accepted contract and permit usable audio to
continue without an automatic retry loop. `NOT_SENT` exposes its specific blocker
(such as busy, closing, invalid offer, or unavailable transport/media); it is not a
peer refusal. `SUPERSEDED` and `DIALOG_ENDED` remain distinct. A SIP dialog whose
termination has started cannot authorize a new audio handoff merely because its
old SDP object and sockets are still awaiting the BYE response.

H.264 packetization mode and profile constraints remain binding. Feedback is routed
per stream and SSRC, including when only one direction is transcoded. A transcoder
without a working dynamic keyframe control must not claim that control; periodic
recovery remains distinct from a successfully executed request.

A newly configured browser Annex B decoder waits for a self-contained key
access unit containing SPS, PPS and IDR. It uses the existing keyframe feedback
while waiting. Once primed, the decoder retains its normal GOP and backpressure
behavior; complete chunks still undergo the decoder's bitstream validation.

## Verification

Qualification identifies exact coordinated source revisions, actual call route,
registration mode, negotiated descriptions and independent media evidence.
Compilation is not hardware evidence. A unit test is not an acoustic observation.

Coverage includes offer/answer in both roles, renegotiation, shared-account
forking, transfer, loss, duplicates, ordering, source changes, packet-time bounds,
DTMF, video intent, teardown and a subsequent call. Browser, SIP, firmware and
physical-panel observations are reported separately. Structural tests protect
composition and packaging; they do not prove a protocol or media result.
