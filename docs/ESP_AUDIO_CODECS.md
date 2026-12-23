# ESP audio codecs, rates and packet times

The maintained FULL packages declare PCM explicitly. You do not need to change
anything to use them with VoIP Stack in Home Assistant. Optional codecs are
compiled only when they are declared in `voip_stack.audio.codecs`.

## The FULL PCM defaults

The FULL package already supplies this block. It documents the defaults; adding
a second `codec: pcm` entry to that package is rejected. When composing a custom
package, edit its existing PCM declaration. The G.722 example below adds a new
codec alongside the supplied PCM declaration.

```yaml
voip_stack:
  audio:
    codecs:
      - codec: pcm
        tx:
          # Prefer the native 16 kHz / 20 ms microphone stream.
          - {sample_rate: 16000, frame_ms: 20}
          - {sample_rate: 16000, frame_ms: 10}
          # This real alternative makes 48 kHz usable in both directions.
          - {sample_rate: 48000, frame_ms: 10}
        rx:
          # Prefer 48 kHz / 10 ms; accept 20 ms within the receive envelope.
          - {sample_rate: 48000, frame_ms: 10}
          - {sample_rate: 48000, frame_ms: 20}
          - {sample_rate: 16000, frame_ms: 20}
          - {sample_rate: 16000, frame_ms: 10}
```

Lists express preferences, followed by explicitly supported alternatives.
Home Assistant should send 48 kHz/10 ms toward this ESP and receive
16 kHz/20 ms from it when both sides support that profile. The 16 kHz receive
alternatives allow a compatible peer to avoid unnecessary transcoding.

PCM mono S16 produces 960 audio bytes at 48 kHz/10 ms, 1920 bytes at
48 kHz/20 ms, and 640 bytes at 16 kHz/20 ms. The default transmit RTP payload
budget is 1200 bytes. Receive storage is separate: the wire payload limit is
2036 bytes and the decoded PCM buffer is 2048 bytes, so mono S16 at 48 kHz/20 ms
fits the declared receive envelope. The preferred HA/ESP PCM path uses 100 packets per second from HA
to the ESP and 50 packets per second from the ESP to HA. The 10 ms TX alternative
remains available for compatible peers. Changing a preference does not remove
other declared packet times or make the two directions use the same duration.

TX and RX packet times are independent. SDP `ptime` describes the duration the
sender of that SDP prefers to receive; it does not impose an identical duration
in both directions. A remote `ptime` guides ESP transmission among its declared
formats; a remote `maxptime` limits the ESP's transmit packet duration.
Every advertised mapping must be executable in its stated direction. The
48 kHz TX alternative is supported by the existing PCM converter; omitting it
would leave only 16 kHz as a common sendrecv mapping. Ordinary registered SIP
phones and PBXs use this same SDP negotiation, without private capability
headers or SDP attributes. The advertised `maxptime` respects every receive
mapping on the audio m-line, including alternatives.
See [RFC 3264, section 6.1](https://www.rfc-editor.org/rfc/rfc3264.html#section-6.1).

One audio m-line has one shared `maxptime`. This FULL declaration admits up
to 20 ms for every receive mapping, including 48 kHz PCM. The G.722 example
includes both 20 ms and 10 ms RX alternatives within that same envelope.
TX can still use 20 ms when the peer accepts it. An unrepresentable receive set
is rejected with an SDP diagnostic.

## Add G.722 for a conventional PBX

PCM remains the default. For a PBX that permits G.722, this adds it alongside
the package's PCM formats and can be used with an optional
[registered account](ESP_REGISTRATION.md):

```yaml
voip_stack:
  audio:
    codecs:
      - codec: g722
        tx:
          - {sample_rate: 16000, frame_ms: 20}
          - {sample_rate: 16000, frame_ms: 10}
        rx:
          - {sample_rate: 16000, frame_ms: 20}
          - {sample_rate: 16000, frame_ms: 10}
```

Enable G.722 on the PBX account too. G.722 provides wideband mono audio from
16 kHz PCM. Its standard RTP clock is 8 kHz; the component handles that distinction.
The supported RTP profile uses 64 kbit/s. See
[RFC 3551, section 4.5.2](https://www.rfc-editor.org/rfc/rfc3551.html#section-4.5.2).

With PCM first in the RX list, compatible decoded G.722 uses that PCM rate
for local playback, such as the FULL mixer's 48 kHz. This conversion does not
change G.722 on the network: it still carries 16 kHz audio with its negotiated
packet time. A G.722-only profile keeps local playback at 16 kHz.

Declaring G.722 selects Espressif `esp_audio_codec` 2.7.0 on ESP32-S3 and
production ESP32-P4 (revision 3 or newer). Earlier P4 boards, including
revision 1.3, keep 2.5.0 because [newer releases require P4 revision 3](https://github.com/espressif/esp-adf-libs/blob/a5c20cf1a98c9a4c2cc2f8791a81b2dcb0578117/esp_audio_codec/CMakeLists.txt).
Both versions use the direct G.722 APIs. Select the [P4 target](P4_HARDWARE_AND_MEDIA.md)
that matches the board.

## Opus

Maintained S3 VoIP-only profiles already use Opus.

The [WS3 LCD BOX V2 telephone profile](../yamls/voip-only/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-voip.yaml)
supplies this configuration together with the phone interface, directory, BLF
and MWI. The headless S3 Audio board has its own
[VoIP-only profile](../yamls/voip-only/single-bus/waveshare-s3-voip.yaml).

The following describes an asymmetric local PCM boundary with 20 ms packets:

```yaml
voip_stack:
  audio:
    codecs:
      - codec: opus
        tx:
          - {sample_rate: 16000, frame_ms: 20}
        rx:
          - {sample_rate: 48000, frame_ms: 20}
```

Opus accepts PCM rates of 8, 12, 16, 24 or 48 kHz. Supported packet times are 10
and 20 ms. Its RTP announcement is always `opus/48000/2`, including mono use;
these values do not describe the microphone's actual rate and channels.
See [RFC 7587, section 7](https://www.rfc-editor.org/rfc/rfc7587.html#section-7).

Opus remains optional and requires PSRAM. The validator accepts it
only on supported S3 VoIP-only profiles and rejects FULL/P4 configurations.
Qualification for those profiles is pending. The commented FULL examples show
the proposed schema; they cannot currently be enabled. A VoIP-only success does
not establish safe coexistence with Assist, wake words, music and video.

### Opus licenses and firmware redistribution

ESPHome selects micro-opus for all components that request the codec, including SIP.
The library combines an
Apache-2.0 wrapper with the BSD-3-Clause Opus codec. The licenses permit use and
redistribution, including commercial use, subject to their conditions.
When distributing a compiled firmware, provide the copyright, license,
disclaimer and NOTICE texts with it. The upstream texts are listed in [Third-party notices](../THIRD_PARTY_NOTICES.md#opus-audio).
The firmware candidate bundler includes these materials; if sharing a binary
directly from another build tool, provide the notice and license files alongside
it. These texts do not need to be stored in the ESP's runtime memory.

## Waveshare S3 audio board with quiet calls

The [headless VoIP-only profile](../yamls/voip-only/single-bus/waveshare-s3-voip.yaml)
provides **Mic Gain** for processed speech and **Master Volume** for playback.
To adjust the microphone before echo cancellation, add the optional controls
below to your device YAML. Merge any existing `esp_audio_stack` and `number`
sections and keep your existing TDM level sensors.

Check your board revision first. The [Waveshare ESP32-S3-AUDIO-Board 1.1 schematic](https://files.waveshare.com/wiki/ESP32-S3-AUDIO-Board/ESP32-S3-AUDIO-Board_1.1.pdf)
routes the DAC output to ES7210 MIC3, physical channel `2` counting from zero.
The profile receives that signal in TDM slot `1`. Leave `tdm_ref_slot` unchanged.
For other revisions or the LCD Box, check the wiring and the board's own profile.

```yaml
esp_audio_stack:
  codec:
    input:
      ref_channel: 2
      ref_gain_db: 24.0

number:
  - platform: esp_audio_stack
    input_pga:
      name: Microphone input gain
    reference_pga:
      name: AEC reference gain
```

The profile starts all ES7210 inputs at 24 dB. This example keeps the same
starting gain when separating the reference. Previously saved control values
take precedence. During a call, change one setting at a time and listen at
the other end. If speech already clips at the microphone input, lower
**Microphone input gain** first. Increasing **Mic Gain** cannot restore clipped
speech. **AEC reference gain** adjusts the playback signal used for echo
cancellation. It does not set the speaker volume.

## Configuration and familiar PBX names

Each codec has its own ordered `tx` and `rx` lists. `sample_rate` and `frame_ms`
are explicit. `pcm_format` defaults to `s16le` and `channels` to 1. They can be
written explicitly when the hardware and codec support other values. A
microphone-only or speaker-only profile can declare just its applicable direction.

| ESP declaration | PCM rate | RTP clock | Familiar PBX name |
|---|---:|---:|---|
| `pcm`, 16000 Hz, 20 ms, S16 | 16 kHz | 16 kHz | FreeSWITCH `L16@16000h@20i`, Asterisk `slin16` |
| `g722`, 16000 Hz, 20 ms | 16 kHz | 8 kHz | FreeSWITCH `G722@20i`, Asterisk `g722` |
| `opus`, 16000 Hz TX PCM, 20 ms | 16 kHz input | 48 kHz | `opus`; SDP `opus/48000/2` |

FreeSWITCH's `i` suffix is the packet interval in milliseconds. Its `h` suffix
is a codec frequency selector, not a universal definition of RTP clock rate.
These PBX strings are documentation equivalents; ESP YAML uses structured fields.

G.722 is a useful optional choice when the PBX permits it. A route that only
allows G.711 needs PBX-side transcoding to an ESP codec that is actually declared.
Registration success alone does not prove there is a common media codec.

## Migrate an existing custom YAML

Replace `audio.tx`, `audio.rx`, `tx_formats` and `rx_formats` with
`audio.codecs`. Move each primary format and its alternatives into the applicable
codec's ordered direction list and remove `codec` from individual format entries.
Declare each codec once. The old syntax is rejected with migration instructions.

No codec or alternate format is inserted implicitly. A packet duration is not
an additional codec payload mapping. Formats outside the configured payload or
resource budget are rejected rather than silently replaced with another codec.
