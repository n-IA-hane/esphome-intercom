# Component sources and compatibility

This reference explains the component selections used by the maintained
firmware. For installation, choose a board in the [firmware catalog](../yamls/README.md)
and follow the [package walkthrough](../packages/README.md). For an existing
configuration, see the [migration instructions](BREAKING_CHANGES.md).

## ESPHome builder

The firmware requires ESPHome 2026.12.0 or newer. The test builder
uses the official source revision
`96ac1ea5ace2297abaa705608b70e30861b324ae` (2026.12.0) in
[`requirements-firmware-test.txt`](../requirements-firmware-test.txt).
Use the existing board YAML in Device Builder; its shared packages select the
additional components it needs.

<a id="build-the-preview-recipes"></a>

### Build the maintained recipes

To use the same builder from the repository root:

```sh
uv venv .venv-esphome
uv pip install --python .venv-esphome/bin/python -r requirements-firmware-test.txt
.venv-esphome/bin/esphome config path/to/your-board.yaml
```

Replace the last argument with your board YAML. Use the same ESPHome executable
for `compile` and `upload`.

## Component sources

[`esphome/upstream_sources.json`](../esphome/upstream_sources.json) records
exact source revisions, adaptations, upstream contributions and the conditions
for using official replacements. The shared packages select these providers;
users do not need to copy their source into a device configuration.

| Source | Selection and purpose |
| --- | --- |
| `audio_http` | Native TLS reader sizing, [optional persistent buffers](https://github.com/esphome/esphome/pull/18708) and [worker cleanup before IDLE](https://github.com/esphome/esphome/pull/22787) |
| `micro_wake_word` | Native [model reload reset](https://github.com/esphome/esphome/pull/22781) and [optional inference core selection](https://github.com/esphome/esphome/pull/20126) |
| `ring_buffer` | Native [wait handling for oversized partial writes](https://github.com/esphome/esphome/pull/21058) |
| `spi` | Native [per-device PSRAM DMA](https://github.com/esphome/esphome/pull/18699), enabled on the Spotpear display |
| `voice_assistant` | Local noncontinuous IDLE, callback restart ordering and [retry of refused Assist stops](../esphome/components/voice_assistant/UPSTREAM.md#local-stop-retry). Retains the [configurable TTS start timeout](https://github.com/esphome/esphome/pull/18707), 15 seconds by default in this builder |
| `speaker_source` | Local terminal-error and replacement handling. Retains [playback accounting during writes](https://github.com/esphome/esphome/pull/19499) and [stopping pending sources without playlist advance](https://github.com/esphome/esphome/pull/19501) |
| `mipi_dsi` | Display-owner support for serialized transforms, UI/video writes and composed readback |
| Espressif H.264 | Pinned fork with an optional deblocking-buffer placement setting; reference and temporary DMA buffers retain their existing allocation policy |
| P4 SDK backports | Official PPA/SDMMC corrections applied inside supported build directories without modifying the installed SDK |
| GMF AFE | Immutable official dependency; no local vendor delta |

HTTP and Micro Wake Word now follow the builder. Remove any private
`external_components` entries for these two components before testing the
native versions. The remaining adaptations have individual removal criteria
in the source manifest.

[`qualification/sources.json`](../qualification/sources.json) is the common
component catalog used by qualification tooling. Candidate locks identify
package revisions and the ESPHome installer receipt. Firmware manifests retain
resolved SDK/dependency identities and configuration and binary hashes for
reproducible builds.

### Saved preferences

On ESP32, ESPHome 2026.12 can rewrite settings up to eight bytes in a
compact NVS format. If you downgrade to 2026.11 or earlier, changed values
such as volume or microphone gain may return to their defaults. Record the
settings you need before updating and check them again after a rollback.
See [ESPHome's release notes](https://esphome.io/blog/2026/12/16/esphome-2026-12/).

## Rendering and SDK compatibility

The independent P4 renderer sends decoded RGB/YUV through the MIPI display's
owned transform. The display driver composes rotation once and serializes video
with UI drawing and coherent readback. S3 uses LVGL image presentation. SIP/RTP
transport adapters belong to VoIP Stack. Camera transmission and receive-display
support remain separate capabilities; see the [video guide](SIP_VIDEO.md).

The S3 and P4 base packages both select ESP-IDF 6.1.1 by version.
ESPHome resolves the official SDK source.
P4 build-local SDMMC/PPA backports support the SDK versions listed in the source
manifest. That support does not select a different SDK for the public profiles.
See [P4 hardware and media](P4_HARDWARE_AND_MEDIA.md) for board-specific details.

## Home Assistant compatibility

The integration requires Core 2026.11.1 or newer. Repair
ownership uses the subentry argument when the installed official API supports
it, retaining entry ownership otherwise.

Telephone Assist waits for first speech with pre-roll before starting Core STT,
then delegates utterance completion to the existing Core pipeline. Voice
processing belongs to that pipeline. This avoids a second integration-owned
utterance segmenter. See [Assist voice commands](ASSIST_INTENTS.md) for setup.

## Verification scope

Provider snapshots and wake-word model assets under `tests/fixtures` are
hash-checked test inputs, separate from production component selection.
Streaming-model tests use a substituted inference backend to check input and
lifetime contracts; they do not measure acoustic recognition accuracy. Fixed
historical negative controls preserve the original regression witness.

Compilation establishes build compatibility. Host tests, captured digital media,
acoustic observations and physical display observations establish different
claims. See [testing and debug](TESTING_AND_DEBUG.md#full-qualification-tooling-limits)
for the supported tooling and its limits.
