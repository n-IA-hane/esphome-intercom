# Dahua SIP door stations

Use the Dahua compatibility profile for a station that needs its legacy
20 ms audio preferences or PCM/16000. The same SIP video negotiation applies
to all phones. A browser can receive the door camera while **Send Camera**
is off. See [direct video and conversion](SIP_VIDEO.md#direct-media-and-conversion).

## Dahua registered with Home Assistant

For a door station configured to register with VoIP Stack, retain its existing
SIP account. The registrar identifies a `Dahua UAC/...` User-Agent automatically.
Turn on **Enable SIP video for browser clients** in **Reconfigure > General
settings**, and leave **Send Camera** off when the browser should only receive the
door station's image.

These stations can list PCMU first and then speak PCM/16000. VoIP Stack answers
in the codec the station is heard using, when both sides negotiated it. This
applies to calls from the door and to calls toward its registered account. No
setting is required.

What was measured on real devices:

| Model | Call | VoIP Stack sent | Heard at the door |
| --- | --- | --- | --- |
| VTO2211G-WP | From the door | PCM/16000 | Yes |
| VTO2211G-WP | To the registered account | PCMU | No |
| VTO4202F-P-S2 | From the door | PCMU | No |
| VTO4202F-P-S2 | From the door, with the codec followed | PCM/16000 | Yes |

Calls toward the registered account now follow the codec too. This was verified
with a software station that reproduces the reported offer, not yet on a VTO.

## Static door station with its own SIP server

Keep the VTO's built-in SIP server configuration when it is needed for VTH or
DMSS. A contact profile does not change those device settings.

1. In **Settings > Devices & services > VoIP Stack**, choose **Add call destination**,
   then **Number or SIP address**.
2. Enter a unique name and the device's complete **SIP address**. Include its real
   extension, host, port and transport.
3. Open the closed **Compatibility** section and select **SIP compatibility
   profile: Dahua**.
4. In the same section, start with **Dahua audio compatibility: Standard SIP codecs**.
5. In **Reconfigure > General settings**, turn on **Enable SIP video for browser
   clients**. Keep **Allow video calls** on for the calling SIP account. Leave
   **Send Camera** off for receive-only video.

The same fields are available when reconfiguring the contact. Equivalent
Developer tools action (replace the example URI with your device's address):

```yaml
action: voip_stack.add_contact
data:
  name: Front door
  sip_uri: "sip:8001@192.0.2.20:5060;transport=udp"
  sip_profile: dahua
  dahua_audio: standard
```

This is a direct call to the specified URI. Registering an optional trunk does
not by itself move this contact's calls onto that trunk.

The profile supplies common SIP audio at 20 ms. Video follows the same
negotiation as other SIP phones. When the card only receives video, a camera
that answers without H.264 `fmtp` can send single NAL units (mode 0).
Global video settings and the source phone's
video capability still apply. No camera capture is started for receive-only
calls. Physical confirmation of this configurable static-contact path on the
VTO3211D-P-S2 remains necessary.

## A Dahua destination reached through a trunk

Configure HA's trunk registration/authentication against the VTO's SIP server
as required by that device. Then create a contact with its **Number**, leaving
SIP URI and Address empty, so the existing dialplan selects the trunk:

```yaml
action: voip_stack.add_contact
data:
  name: Front door via PBX
  number: "8001"
  sip_profile: dahua
  dahua_audio: standard
```

Call the contact by name. Its audio settings apply to that destination.
The trunk must be enabled and ready. It keeps its routing, authentication
and codec policy. Check that the trunk allows H.264 before testing video.

## Audio choices and a controlled comparison

| GUI choice | Action value | What is offered |
| --- | --- | --- |
| Auto by User-Agent | `auto` | A real Dahua User-Agent enables PCM and matches transmission to the codec the station speaks. Without one, use standard SIP codecs. |
| Standard SIP codecs | `standard` | Offer standard codecs, excluding proprietary Dahua PCM. |
| Standard + Dahua PCM | `pcm` | Add PCM/16000 to the standard offer without requiring a User-Agent. |
| Dahua PCM, match received codec | `symmetric` | Offer PCM, then match transmission to a valid received codec when it is also negotiated for TX. |

`PCM/16000` in this profile is a legacy Dahua compatibility mapping for signed
16-bit little-endian mono samples. It differs from standard
[RFC 3551 L16](https://www.rfc-editor.org/rfc/rfc3551.html#section-4.5.11), which
uses network byte order. The real Dahua User-Agent or an explicit PCM choice
supplies this compatibility contract; the generic `PCM` label does not define
that byte order. Standard codec mappings continue to follow SDP negotiation
and fresh contact-scoped OPTIONS evidence.

Explicit audio choices require `sip_profile: dahua`. `standard` and `pcm`
change the offer without overriding the initial transmit selection from the
answer. `symmetric` additionally follows the codec of validated incoming audio,
using the transmit payload mapping from the answer. It never copies an incoming
payload number blindly. HA keeps the browser/application PCM contract stable
and converts audio before encoding if required. **Auto** does the same for a
station identified by its Dahua User-Agent. Other phones keep the codec chosen
by the negotiation.
Returning both settings to Auto removes the overrides.

To compare audio offers without modifying the station's registration:

1. Copy its active SIP URI exactly, including port and transport.
2. Create two ordinary contacts with different names and that same URI.
3. Select Dahua on both. Choose `standard` for one and `pcm` for the other.
4. Use the same browser phone, microphone and volume, with **Send Camera** off.
5. Call each contact, answer and speak the same short non-private phrase in
   both directions. Note which side can hear it. Hang up, then call again.

This changes the presence of proprietary PCM in the audio offer while keeping
the Dahua video profile and destination the same. The manual contact that was
already working can remain as a separate baseline. A difference in the result
would implicate the device's handling of that offer, but would not by itself
prove that it requires symmetric codecs.

Never reinterpret payload 97 solely by its number. It can mean PCM/16000 or
L16 at a different rate, depending on the SDP. An unnegotiated mapping remains
rejected. Incoming VTO calls keep their existing negotiation; these contact
settings select offers when HA originates a call to the contact.

## Test matching the received codec

A registered station identified by its User-Agent already matches the received
codec. For a static contact without that identity, create a separate contact
with the active SIP URI and choose **Dahua PCM, match received codec**. This
applies Asterisk-style symmetric codec selection to that contact only.

```yaml
action: voip_stack.add_contact
data:
  name: Front door symmetric test
  sip_uri: "sip:8001@192.0.2.20:5060;transport=udp"
  sip_profile: dahua
  dahua_audio: symmetric
```

Replace the example URI with the active door-station URI. Keep **Send Camera** off.
Once valid PCM arrives, HA can send PCM back if the answer permits it. If the
peer sends PCMU again, HA can follow it. A change of RTP clock starts a new
RTP source as recommended by [RFC 7160](https://www.rfc-editor.org/rfc/rfc7160.html#section-4).
Audio RTCP uses the integration's normal configured report interval, including
in symmetric mode; the audio leg keeps its reports aligned with the actual
RTP source and clock. Video feedback remains independent.
DTMF retains the correct event clock and
a codec change waits until an active telephone event finishes. The packet
duration must remain compatible with the current send cadence.

Compare this contact with the standard and PCM-offer-only contacts. Please
report which side hears speech, hangup from the VTO and an immediate second
call. This contact option is tested on software peers and still needs physical
confirmation.

## Verification and remaining hardware checks

Software tests compare the reported automatic and manual audio paths over UDP:
nonzero browser PCM is encoded to PCMU, independently decoded at the peer, and
checked for sample content, payload size, sequence, timestamps and destination.
Both paths produce identical transmit samples while receiving PCM or PCMU.
This verifies HA's test-path output; it does not prove that a physical VTO
renders those packets or that the reporter's browser supplies the same samples.

On the physical devices, please check:

- Both directions of speech for the standard/PCM offer comparison.
- Receive-only video on the static direct and actual trunk routes.
- Hangup initiated at the VTO, which the latest captures did not verify.
- An immediate second call after each direction of hangup.

Keep the SIP capture and media log for each named scenario. The integration's
**Capture SIP signaling** action excludes RTP. If transmission is still silent,
a short additional RTP capture of a non-private test phrase is needed to verify
the wire audio, destination and timing in the affected installation. Review
captures before sharing them; SIP authentication and real conversations must
not be published.

## Protocol basis and interoperability evidence

[RFC 3264 sections 6.1 and 7](https://www.rfc-editor.org/rfc/rfc3264.html)
allow different negotiated codecs in the two directions. The answer's first
codec guides HA's transmission; it does not restrict the peer to that same
receive codec. Payload mappings remain directional, including during updates.

[Asterisk's asymmetric_rtp_codec policy](https://docs.asterisk.org/Latest_API/API_Documentation/Module_Configuration/res_pjsip/#asymmetric_rtp_codec)
can follow a compatible received codec for transmission. That is a deliberate
interoperability policy, not proof that every Dahua requires symmetry.
[FreeSWITCH codec negotiation](https://developer.signalwire.com/freeswitch/media-and-codecs/codecs/)
also provides per-profile and per-call offer controls. Our explicit contact
choices follow that separation: choose advertised capabilities per destination
and continue validating the actual offer/answer exchange.

[Dahua lists G.711 and PCM for the VTO2211G-WP](https://material.dahuasecurity.com/uploads/cpq/prm-os-srv-res/smart/datasheetzipfiles/VTO2211G-WP_datasheet_20230223.pdf).
An [Asterisk community investigation](https://community.asterisk.org/t/dahua-vto4202f-p-s2-asterisk-dahua-vth5422h-no-video/94956)
also reports working G.711 without PCM on a different Dahua setup. These are
reasons to provide a standard-codec comparison, not evidence that the remaining
one-way audio on the reported firmware is fixed. Older forum reports involving
reordered SDP media sections or RTP/RTCP port collisions must be checked against
the actual capture rather than applied as generic Dahua workarounds.
