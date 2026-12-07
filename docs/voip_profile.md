# voip-pcm/1

`voip-pcm/1` is the VoIP Stack profile.

It is a SIP/SDP/RTP profile, not a proprietary intercom protocol. ESP devices
act as SIP user agents and exchange RTP PCM media. Home Assistant may provide
roster distribution, routing, bridging and optional provider trunk registration,
but direct ESP-to-ESP calls must work when a SIP URI is known.

## Security and registration

The direct ESP profile can operate without registration. Maintained
firmware can additionally compile manual SIP accounts or receive a managed HA
account through its existing private ESPHome API. Registered lines use bounded
Digest MD5/SHA-256 authentication, renewal and UDP/TCP signaling in the same SIP
worker. Account capacity, persistence and line selection are described in
[registered ESP accounts](ESP_REGISTRATION.md). Older stable firmware without
this optional support retains its direct-call contract.

An account challenge is not a new call state: a configured account may retry
401/407 authentication within its transaction; an unconfigured direct route
cannot invent credentials. SIP signaling and RTP remain unencrypted. Use the
existing trusted LAN/VPN and admission policies rather than treating directory
membership or registration as transport encryption.

Home Assistant supports multiple named provider/PBX trunks and separately acts
as a Digest-authenticating registrar for local SIP endpoints. ESP registered
accounts and HA trunks have different settings and lifecycles. HA's SIP clients
use the shared RFC 7616/8760 Digest implementation with MD5, SHA-256 and
SHA-512-256, including `auth` and `auth-int` where the request body is available.
The local registrar currently challenges phones with MD5 and `auth` only.
Stale nonces are challenged explicitly; authentication retries use a new client
transaction.

The phonebook supplies dialing destinations. Incoming calls follow a separate
admission policy. HA identifies a configured trunk, an existing locally owned
SIP leg or a Digest-authenticated account before creating a new call. ESP
firmware recognizes its configured PBX bindings; a direct caller requires
`registration.accept_direct_calls: true`. Routing, busy/DND and SDP checks
follow admission. Keep unencrypted SIP/RTP inside the intended LAN/VPN trust
boundary. See [account registration](ESP_REGISTRATION.md).

Configured local SIP accounts are retained by the PBX as logical endpoints so
their group membership and settings survive disconnects. Cards expose such an
account as an online contact when it is enabled and has a valid SIP registration
or a live associated HA document. A saved HA client association alone does not
keep it online. Browser presence does not create or remove the saved account;
without a receiving client, routing applies its unavailable rule. See
[accounts and clients](ACCOUNTS_AND_CLIENTS.md).

Outbound audio/video offers remain video-capable. A standards-compliant answer
retains rejected media sections with port zero. For PSTN interoperability, the
outbound client also accepts a gateway answer that keeps the leading compatible
audio section but omits only trailing video sections; those omitted sections
are treated as rejected without disabling video offers or later video
re-INVITE negotiation.

## SIP core

Required SIP methods:

- `INVITE`
- `ACK`
- `CANCEL`
- `BYE`
- `OPTIONS`
- `REGISTER` on HA trunks, the HA local registrar and optional configured ESP
  accounts; the direct ESP profile does not require a registration
- `INFO` carries in-dialog `application/dtmf-relay` digits when negotiated by
  the peer; RTP `telephone-event` remains the preferred media-plane transport
- `UPDATE` and in-dialog `INVITE` refresh or renegotiate HA-owned dialogs
- `PRACK` confirms reliable provisional responses when `100rel` is negotiated
- `REFER` and its `NOTIFY` subscription transfer established HA-owned calls
- `MESSAGE` accepts UTF-8 `text/plain` messages from the authenticated signaling
  flow of an active local registration and publishes `voip_stack_sip_message`
  on the Home Assistant event bus
- `PUBLISH`, `SUBSCRIBE` and `NOTIFY` implement authenticated local-account
  presence with PIDF bodies, entity tags, refresh, expiry and atomic removal

Required responses:

- `100 Trying`
- `180 Ringing`
- `200 OK`
- `405 Method Not Allowed`
- `486 Busy Here`
- `487 Request Terminated`
- `488 Not Acceptable Here`
- `500 Server Internal Error`
- `501 Not Implemented`
- `603 Decline`

Unsupported methods are rejected explicitly. Unsupported media is rejected with
`488 Not Acceptable Here`.

Out-of-dialog `MESSAGE` is intentionally limited to registered local accounts.
The event sender is the authenticated account, never the untrusted SIP `From`
header. UDP requests larger than the RFC 3428 safe-path limit are rejected with
`513 Message Too Large`; TCP messages are not subject to that UDP limit.

Presence is a bounded local PBX profile. A registered account may publish only
its own `presence` event package and may subscribe to local phones, including
SIP accounts, by username or extension. Publications use `SIP-ETag` and
`SIP-If-Match`. An available phone's active publication supplies the PIDF
document; an unavailable phone is reported as closed without deleting or
changing its publication lease. Without a publication, the PBX derives basic
availability from the monitored phone's canonical state.
Subscribers receive initial and changed-state PIDF `NOTIFY` requests. A SIP
account remains available without an open card when it has a valid SIP
registration, another live HA document or an enabled popup receiving association. Call activity is reported
separately through `Event: dialog`. Publication and subscription timers are
cancelled when the PBX runtime stops.

SIP event usage is limited to 2048 simultaneous owners overall and 132 per
subscriber. Active subscriptions and notification owners still finishing a
termination share this budget, including dialog BLF, presence, MWI and REFER
notifications. For example, 20 phones with 30 separate BLF subscriptions each
need 600 usages before any MWI or presence subscriptions are counted. A new
subscription above the limit receives `503 Service Unavailable` with
`Retry-After` increasing through 5, 10, 20, 40 and 60 seconds per authenticated
subscriber. An existing subscription can still refresh. Successful admission
resets that subscriber's refusal history. Size monitored keys against the shared
budget when planning an office PBX.

Current ESP video profiles handle compatible in-dialog video changes through
the existing dialog and media owner. They can add/remove video or update its
direction while retaining the established audio format, payload mappings and
RTP destination. Unsupported audio renegotiation, video codec replacement and
active-video endpoint retargeting are rejected without replacing the established
media. Compatible endpoint changes while video is inactive have a separate
bounded commit path. Acceptance is conditional on the actual offer, not a rule
that every re-INVITE receives 200. BYE remains authoritative throughout.

HA-owned dialogs accept compatible peer-initiated UPDATE or re-INVITE offers.
They may update audio direction, supported audio format and RTP endpoint, and
may hold or resume an already negotiated compatible video stream. A peer may
also add video to an audio-only SIP bridge. HA then sends the corresponding
re-INVITE on the destination dialog and commits the direct or transcoded relay
only after both offer/answer exchanges succeed. HA does not initiate an
unsolicited media upgrade.

HA-owned dialogs also accept an offerless re-INVITE. The `200 OK` contains a
new local offer and ACK must carry the compatible SDP answer. Media ownership
changes only after that ACK is validated; a missing or invalid answer closes
the dialog instead of leaving a half-negotiated call alive.

The HA listener and persistent trunk flow also accept an initial INVITE without
SDP. HA sends a locally reserved audio offer in `200 OK`; ACK supplies the
answer before routing and media ownership are committed. This delayed initial
offer uses the ordinary dial plan and the same source RTP reservation as the
winning browser, Assist or SIP bridge route.

HA-owned dialogs negotiate RFC 4028 session timers through `Session-Expires`
and `Min-SE`. The negotiated refresher sends UPDATE or re-INVITE before expiry;
an expired dialog is terminated through the same authoritative cleanup path as
a remote BYE. Reliable provisional responses use RFC 3262 RSeq, RAck and PRACK,
including SDP offer-answer carried by PRACK when required.

SIP signaling transports:

- UDP on the configured SIP listen port
- TCP on the same configured SIP listen port

RTP audio remains UDP in the current profile, even when SIP signaling is TCP.

The browser client path has an optional SIP video extension to this profile.
It does not change the ESP media contract and is disabled by default. When
enabled, standard SIP endpoints may negotiate direct H.264, VP8 or JPEG over
RTP/AVP, or RTP/AVPF when the remote offer selects feedback. A separate
opt-in can receive H.263, H.263-1998 or H.265 through the FFmpeg binary already
available to Home Assistant. HA-owned SIP bridges first preserve exact-codec
RTP and RTCP. When the two legs have no direct match, the same bounded opt-in
can convert an incompatible active direction to the H.264 or JPEG contract
negotiated by its receiver. See [SIP Video](SIP_VIDEO.md) for the exact
capability and security boundaries.

## SDP and RTP

PCM and Opus are separate compile-time firmware choices. FULL and P4 profiles
use PCM. Maintained ESP32-S3 VoIP-only profiles can use Opus, advertised as
`opus/48000/2` even when the captured audio is mono. The RTP clock is 48 kHz.

For PCM profiles:

- Mandatory: RTP `L16`
- Optional: RTP `L24`, only when packed as RTP L24
- Dynamic payload types: `96..127`
- SDP uses `a=rtpmap`, `a=ptime`, `a=maxptime`
- SDP must not use `a=fmtp` for packet time
- Default maximum RTP payload is 1200 bytes

ESP must convert at the RTP boundary:

- internal `S16LE` to RTP `L16` network byte order
- internal `S24LE_IN_S32` to packed RTP `L24` network byte order

ESP does not implement PCMU, PCMA, Speex, GSM or G.722. A direct SIP peer must
offer a format supported by the selected firmware. A call through HA may use
its transcoding bridge instead. See the [component codec matrix](https://github.com/n-IA-hane/esphome-voip-stack#codec-profiles-and-media-route).

Audio-only profiles do not advertise video. Supported P4 profiles add their
configured JPEG or H.264 source/sink. S3 camera transmission and JPEG receive
display are separate configured roles; S3 does not decode H.264. A camera
entity alone is not an advertised SIP receive display. See [SIP video](SIP_VIDEO.md).

## Roster

Home Assistant owns one canonical directory. Its public sensor/JSON view and
LDAP service project that same data. Current managed ESP profiles receive shared
contacts through LDAP, the sole dynamic ESP directory provider. Manual static
contacts remain available. Directory records and the selected call
line resolve names, extensions and numbers into SIP destinations or HA routes.

Direct calls use SIP URIs such as:

- `sip:Kitchen@192.168.1.51:5060;transport=tcp`
- `sip:Salotto@192.168.1.52:5060;transport=udp`

Phone numbers and unresolved names route through the Home Assistant SIP bridge when
configured. Unresolved external targets can use the selected available HA
trunk, either registered or static. Missing endpoint metadata must
not invent a direct SIP route.

Inbound trunk calls follow the configured DID and destination rules. An
Automation contact can run an explicit menu and forward collected DTMF digits
to a central phonebook extension. This is separate from a provider-side account
or registration. See the [Welcome menu](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu).

## State

SIP events are the source of truth for VoIP phone state.

- outgoing `INVITE` -> calling
- incoming `INVITE` accepted -> ringing
- `180` -> remote ringing
- `200` + `ACK` -> connecting/in_call
- `CANCEL` before answer -> cancelled, never in_call
- `BYE` -> disconnected
- `486` -> busy
- `488` -> media incompatible
- `401`/`407` -> an account authentication challenge, retried only when the
  selected account has applicable credentials; otherwise setup fails

Cards render the state of their owner only:

- SIP account card mirrors the SIP account.
- ESP mirror card mirrors one ESP.

HA trunk registration status is observability data on the account state snapshot;
it is not an ESP phone state.

Dialog BLF leases keep a 60-second maximum until changed explicitly in
Reconfigure. The configurable range is 60-3600 seconds; shorter requests are
honored. Renewals and immediate state notifications remain standard SIP.
This lease does not change REGISTER expiry or account availability. Idle leases
use TimerHandle callbacks, while only pending NOTIFY transactions need tasks.
See [notification recovery](NOTIFY_TRANSPORT_RECOVERY.md).
