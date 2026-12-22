# SIP audio negotiation

VoIP Stack HA uses one SDP selection engine for incoming calls, outgoing
answers and re-INVITEs. A registered ESP, a regular SIP phone and an unknown
caller use the same local backend capabilities. Identifying a device does not
run a second audio negotiation.

## Capabilities and preferences

`core/audio_capabilities.py` describes the local codec, packetization and wire
budgets. The PCM lists in `core/audio_format.py` order preferences; they are not
an exhaustive table of accepted rate/packet-time combinations. The normal HA
preferences start with 48 kHz mono TX at 10 ms and 16 kHz mono RX at 20 ms.
The advertised receive packet time follows the local receive policy for that
mapping and the negotiated bounds; it is independent of the transmit preference.
PCM processing quanta do not set compressed-codec packetization. New Opus
calls default to 20 ms packets when the peer gives no receive preference; an
explicit preference or maximum still applies. PCMA and PCMU have equal quality, so the peer's order
breaks their tie without taking precedence over higher-quality common codecs.

Discovery and OPTIONS can rank an outgoing proposal. They cannot add an
unsupported local codec or invalidate a compatible authoritative INVITE or
answer. The same shared profile builder keeps local PCM preferences separate
from discovery ordering of RTP candidates.

An SDP answer may select only mappings present in its offer. Receive limits
come from the local receiver and the actual local offer, not the peer's receive
limits. `ptime` describes a receive preference; the two directions need not use
the same packet duration. `maxptime` bounds packet duration for that receiver.

The engine uses standard payload mappings, direction, `ptime` and `maxptime`
attributes. Every accepted sendrecv alternative must be usable in both
directions. No private per-payload attributes, identity headers or ESP discovery
are required for directional preferences.

A sendrecv description listing both L16/48000 and L16/16000 does not by itself
identify a 16 kHz-only microphone. These are alternative mappings, not separate
microphone and speaker declarations. HA can request 16 kHz/20 ms for its own
receiver while accepting both negotiated payloads. The actual RTP payload
mapping and decoded PCM establish what the peer transmits.

Home Assistant initializes optional codec capabilities in its executor before
SIP listeners use them. Configuration forms do not probe native codec libraries. Subsequent SDP and capability checks
share the cached results, including unavailable backends. Stock HAOS does not
provide the optional SpanDSP library: G.726 transmission is unavailable, while
G726-16/24/32 reception can use the existing PyAV decoder. G726-40 requires
SpanDSP in both directions. Unavailable directions are rejected by local
capability checks, and codecs missing either direction are excluded from
bidirectional offers and new codec choices. Phones use automatic negotiation;
trunk allowlists filter permitted encodings without assigning preference order. The normal HAOS installation requires no manual system packages.

## Implemented media envelope

PCM format values support positive finite durations up to 1000 ms, integer
sample rates from 1 through 192000 Hz, one or two channels and whole PCM sample
counts. This is a bounded local implementation envelope, not an RFC requirement.
RTP negotiation further applies the codec's actual rules and transport budgets:

- L16 and L24 use their declared RTP sample clock and network byte order.
- PCMA and PCMU use the G.711 8 kHz clock.
- Legacy G.726-32 on payload 2 is accepted only with an explicit
  `a=rtpmap:2 G726-32/8000` mapping. Payload 2 alone remains ambiguous and is
  not inferred; new local G.726 offers use dynamic payload numbers.
- G.722 uses 16 kHz decoded PCM with an 8 kHz RTP clock. Its HA encoder is not
  restricted to the 20 ms default.
- Opus uses `opus/48000/2` in SDP and the existing HA mono PCM adapter. TX uses
  the libopus durations 2.5, 5, 10, 20, 40 and 60 ms; RX supports valid Opus
  packets through 120 ms. Opus receiver `maxaveragebitrate` and
  `maxplaybackrate` reach the actual encoder. Invalid optional values are
  ignored according to RFC 7587.
- The existing nonstandard Dahua `PCM/16000` little-endian compatibility
  profile remains explicitly scoped; it does not change standard L16.

HA's conservative RTP TX payload budget remains 1200 bytes. RX remains bounded
by the existing 12 KiB audio payload limit. A preferred duration may be reduced
within the peer's bounds when needed to fit the sender budget. An incompatible
hard bound is rejected rather than silently changing to an unoffered format.

The browser validates the negotiated PCM format numerically and resamples to
or from its AudioContext. Its WebSocket ingress limit is derived from that
session's actual PCM frame plus its framing byte, retaining the 4096-byte base
for ordinary control/conference sessions. Exact frame-size validation remains
in force. PCM conversion preserves rational resampler phase across packets.

A bridge keeps an already selected source receive geometry when a new choice
would only move a PCM conversion to the other direction. A strict reduction in
conversions remains usable; packet-time repacketization stays independent.
The audio sent to the caller follows the destination's codec when that avoids
coding compressed audio twice. Uncompressed audio is never lowered to the
destination's transmit rate: the caller keeps the rate it negotiated to receive
and the bridge resamples.

## Keeping the original audio through the bridge

For each direction the bridge checks the payload actually received. A phone
can send 10 ms of G.711 and ask to receive 20 ms. If both endpoints use the
same encoding, rate, channel layout and compatible parameters, the bridge
can join two 10 ms payloads verbatim. It can also split a 48 kHz mono L16
packet containing 20 ms into two 960-byte packets of 10 ms at the same rate.
A longer packet that already fits both declared limits can pass through.

The RTP sender keeps its own sequence numbers and clock. The receiver orders
packets before joining them and keeps a gap or a new talkspurt separate.
For G.722 the RTP clock is 8 kHz. G.726 uses complete octet-aligned groups
of codewords. Each G.723.1 speech or silence descriptor frame represents
30 ms, even though its size varies. Opus retains its own packet format and
duration checks. A change of rate, channels or codec still uses the normal
conversion path. Recording can decode the audio independently.

See [RTP audio framing](https://www.rfc-editor.org/rfc/rfc3551.html#section-4.3),
[G.723.1 restrictions](https://www.rfc-editor.org/rfc/rfc4856.html#section-2.1.3)
and [receiver limits](https://www.rfc-editor.org/rfc/rfc8866.html#section-6.5).

## Verification

`test_sip_negotiation_capabilities_runtime.py` covers generic formats, decimal
packetization, actual codec adapters, receiver bounds and complete UDP dialogs.
`test_ha_generic_negotiation_ha.py` exercises the public HA call service against
an independent registered L16/8000-only phone at 32 ms. Fresh standard OPTIONS
SDP allows the compatible linear offer. An OPTIONS 405 response declares no
such capability: the initial offer uses the available Opus/G.722/PCMA/PCMU
baseline, and this L16-only peer rejects it with 488. Registration alone does
not broaden unknown initial offers. Supported wire-compatibility profiles stay
separately scoped; an incoming peer offer is evaluated from its actual SDP.

Existing community regressions retain their actual media bytes, payload types,
RTP timestamps, call cleanup and lifecycle checks. An old preset exclusion is
not evidence that the backend cannot handle a valid format.

References: [RFC 3264](https://www.rfc-editor.org/rfc/rfc3264.html),
[RFC 3551](https://www.rfc-editor.org/rfc/rfc3551.html),
[RFC 7587](https://www.rfc-editor.org/rfc/rfc7587.html).
