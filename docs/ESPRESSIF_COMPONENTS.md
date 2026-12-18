# Espressif components and licenses

This project is MIT-licensed, but maintained VoIP YAMLs can also use audio
components from the split
[`esphome-audio-stack`](https://github.com/n-IA-hane/esphome-audio-stack)
repository. Those audio features use Espressif components that are resolved by
ESPHome's IDF Component Manager when users build their own firmware.

The repositories ship YAML, ESPHome components and source code. They do not
ship prebuilt firmware binaries for these Espressif audio components.

## ESPHome integration and compatibility

Maintained profiles use the complete official ESPHome source recorded in
[the stabilization baseline](STABILIZATION.md). Upstream `spi` and `audio_http`
include PSRAM DMA and persistent HTTP ring buffers through PRs
[#18699](https://github.com/esphome/esphome/pull/18699) and
[#18708](https://github.com/esphome/esphome/pull/18708).
Spotpear enables `psram_dma: true` on its display, rather than changing SPI
behavior for every device.

Keep `psram_dma: false` on the Waveshare S3 LCD V2 (ST77916, quad SPI at
80 MHz). Direct transfers from PSRAM caused repeated `DMA TX underflow`
errors during 360×360 MJPEG playback on ESP-IDF 6.1.1. The LVGL screenshot
still looked correct because it captures the image before SPI transmission.
Check the serial log as well as the display when qualifying this setting.

Audio, HTTP, Micro Wake Word, mixer, resampler, microphone, speaker and OTA
use the native ESPHome providers. The local `speaker_source` and Voice
Assistant adaptations preserve terminal error handling and callback ordering.
Voice Assistant also retries a stop when the native API send buffer is full.
The ESPHome 2026.12.0 builder supplies esp-audio-libs 4.1.0, micro-decoder 0.4.0,
micro-flac 0.3.2 and sendspin-cpp 0.10.0. Tests compare these versions with
the dependencies emitted by the ESPHome generator.

The audio path adds the project-owned `esp_audio_stack`, optional `esp_aec` or
`esp_afe`, `voip_stack` and `runtime_controller`. Feature selection and its
dependencies are resolved by the YAML packages. Selected components use their
normal ESPHome schemas, without a separate feature-name validator.

During a native ESPHome OTA update, profiles with LVGL show the received
percentage on a temporary overlay. The transfer blocks the main loop, so
the existing LVGL display refreshes from the OTA callbacks. Only the progress
area changes during transfer. The screen shows 100% and "Restarting" after
the image is accepted. An error or abort removes the overlay and restores the
configured backlight and normal maintenance recovery. The overlay uses the
existing fonts and a small RGB565 icon stored in flash. It shares the
display framebuffer and runs without a dedicated task. Profiles without
LVGL omit the display callbacks.

P4 uses an explicitly recorded `mipi_dsi` adaptation of the official ESPHome
provider for serialized UI/video writes and composed-frame readback. Its
[upstream notes](../esphome/components/mipi_dsi/UPSTREAM.md) describe the remaining
delta and removal condition. The standalone
[ESP Screenshot component](ESP_SCREENSHOT.md) selects coherent public readback
when that display advertises it, and uses normal LVGL capture on other displays.
The separate optional [`p4_framebuffer_capture`](../esphome/components/p4_framebuffer_capture/README.md)
diagnostic requires a driver with the proposed public rendered-frame copy API;
it is rejected during configuration when that capability is absent.
`runtime_diag` remains optional. Neither diagnostic owns production media.
The GMF dependency constraint used by AFE also remains separately documented
below; retiring ESPHome audio providers does not remove that vendor pin.

### P4 SDK policy

The S3 and P4 profiles select ESP-IDF 6.1.1. For the engineering-sample
P4, the [SDMMC reset](https://github.com/espressif/esp-idf/blob/v6.1.1/components/esp_system/port/soc/esp32p4/system_internal.c#L84-L116)
still follows MSPI reset. The build reorders it in a checksummed local copy.
The SDK's [PPA queue](https://github.com/espressif/esp-idf/blob/v6.1.1/components/esp_driver_ppa/src/ppa_core.c#L483-L544)
and [rotation workaround](https://github.com/espressif/esp-idf/blob/v6.1.1/components/esp_driver_ppa/src/ppa_srm.c#L164-L200)
already include the corresponding corrections.

On ESP-IDF 5.5.6 and 6.0.3, the P4 build includes Espressif's corrections
for SDMMC reset order, PPA engine completion and DMA completion of rotated
rectangles. The build verifies the source and patch checksums before applying
each missing fix to local copies on the original IDF targets.

| Official fix | ESP-IDF 5.5 branch | ESP-IDF 6.0 branch |
| --- | --- | --- |
| SDMMC reset order | [dd47ea36](https://github.com/espressif/esp-idf/commit/dd47ea3696b419fdb19cf747a6b96e2c4f6abcc5) | [2c454e88](https://github.com/espressif/esp-idf/commit/2c454e88e7439d872659f5ffa4e409988c9e37b3) |
| PPA engine completion | [9da8ff53](https://github.com/espressif/esp-idf/commit/9da8ff53f751f6682f69897d886f3a9946deed31) | [9e43423b](https://github.com/espressif/esp-idf/commit/9e43423b2b9fab1c363b4ba9361527513de17255) |
| PPA 90° and 270° rotation (DIG-734) | [e106b16b](https://github.com/espressif/esp-idf/commit/e106b16b9adf5af60785a3ee8032cf6e877edfe4) | [8e4e73b0](https://github.com/espressif/esp-idf/commit/8e4e73b0ddd98f2423490c45423d54fe2370d576) |

The 6.0.3 reference is the official tag at `76f5dedd9950a3012fee8fb7d5586df21fc67802`.
Unrecognized SDK versions use the installed driver. Each backport can be removed when
the recommended SDK includes it and passes the corresponding P4 workload.

Sendspin uses the native ESPHome client, including its pairing controls and
stream-generation handling. See [Music Assistant pairing](../packages/README.md#pair-sendspin-with-music-assistant).
For a copied configuration, follow the [native provider migration](BREAKING_CHANGES.md#development-firmware-native-audio-providers).

![ESP audio-stack architecture](images/audio-stack.png)

For repository-wide attribution, ESPHome-derived component notes and the
license terms used by the remaining ESPHome-derived code, see
[`../THIRD_PARTY_NOTICES.md`](../THIRD_PARTY_NOTICES.md).

## Runtime components

The current audio stack uses these Espressif components:

| Component | Used by | License family | Notes |
|---|---|---|---|
| `espressif/esp-sr` | `esp_aec`, `esp_afe`, pulled directly or through GMF | Espressif MIT-style license, restricted to Espressif products | Provides AEC, AFE, SE/BSS, VAD, NS and AGC libraries. Some DSP implementation is shipped by Espressif as precompiled target libraries. |
| `espressif/gmf_ai_audio` | `esp_afe` | Espressif Modified MIT, restricted to Espressif products | Provides the official `esp_gmf_afe_manager`; `esp_afe` uses its input/result callbacks directly, without the `esp_gmf_afe` element or a GMF pipeline. ESPHome keeps the microphone consumer facade. |
| `espressif/gmf_core` | Transitive dependency of GMF components | Espressif Modified MIT, restricted to Espressif products | Base GMF object and support layer required by GMF audio/AI/IO components. |
| `espressif/esp_audio_effects` | `esp_audio_stack` | Espressif MIT-style license, restricted to Espressif products | Provides `esp_ae_rate_cvt`, `esp_ae_bit_cvt` and data weaver APIs used for RX/TX conversion and layout. |
| `espressif/esp_codec_dev` | `esp_audio_stack` codec-backed builds | Apache-2.0 | Provides codec control and shared I2S device configuration; Audio Stack owns TX DMA refill and completion. P4 and WS3 use ES7210/ES8311 through it; Spotpear single-mic uses ES8311 input/output through it. The generic codec wrapper also exposes ES8388, ES8374 and ES8389 where the board wiring matches those drivers. Generic no-codec builds use `esp_driver_i2s` directly. |

The optional P4 H.264 profile selects the
[maintained candidate branch](https://github.com/n-IA-hane/esp-h264-component/tree/fix/hw-encoder-db-spiram)
at `176cda67716c24deef0e76e4451048981e154bd4`, based on official
`08a0b6588fa02bc1b16351fa7a0afc7ade1dc657` (`esp_h264` 1.5.0). Its one
technical Kconfig delta, `ESP_H264_HW_ENCODER_PREFER_DB_SPIRAM`, defaults off and
prefers SPIRAM only for the hardware encoder's deblocking buffer. Reference and
db_tmp allocations remain internal DMA. A one-time allocation-placement log
reports the chosen memory; codec, alignment and allocator APIs stay at that
base. The branch is public. Default-SDK P4 boot, internal-memory recovery and duplex
wire media are qualified; the optional vendor Unity case has not been run on
hardware. Return to an official revision when the same placement policy is
available and qualified. Keep the producer option while its default remains
INTERNAL-first; removing the fork does not imply removing that option.

The profile also resolves
`espressif/esp_image_effects` 1.2.2 for its optimized I420-to-O_UYY_E_VYY
conversion. `p4_video_renderer` hands that PPA-native layout to the display
owner's ESP-IDF scale/rotate/color-conversion transaction; JPEG and audio-only
profiles do not resolve either H.264 dependency. `esp_h264` is Apache-2.0;
`esp_image_effects` uses Espressif Modified MIT and is restricted to Espressif
products. The corresponding notices are retained under `licenses/`.

Each wrapper declares its supported version range or exact dependency pin.
Both AEC and AFE select ESP-SR 2.6.2 and its required ESP-DL 3.3.13.
ESP-DL 3.3.16 removed the registration file used by older ESP-SR builds.
AFE uses the official GMF 1.2.0 manager at commit `622c7e1e`.
Audio Stack uses esp_audio_effects 1.4.6 on S3 and production P4. Early P4
silicon requires 1.3.0~1. ESPHome supplies the mixer. The wrapper uses
the official Manager API rather than the element pipeline. The firmware's generated
`dependencies.lock` records the complete resolved versions and source hashes.
Do not infer automatic use of the latest registry release from the component
name, or substitute a new major API without checking its wrapper and lifecycle.

There is no P4 downgrade pin for `esp-sr`. The P4 full AFE target uses the same
GMF/ESP-SR generation as the S3 dual-mic target, including the `esp32p4` and
`esp32p4_less_v3` headers and prebuilt libraries shipped by Espressif.

WakeNet stays disabled through the official AFE configuration
(`wakenet_init=false`, no WakeNet models). The element's wake-up state machine
and MultiNet command handling are not instantiated. ESPHome Micro Wake Word
(MWW) remains the wake-word consumer of processed microphone audio. ESP-SR's
precompiled archives can still retain unused WakeNet code in the linked image;
that does not mean its detector runs. No WakeNet linker stubs or vendor-library
patches are used to remove those inactive symbols.

## Component boundaries

The Espressif integrations are internal backends of existing ESPHome
components, not new mandatory external components layered on top of each other.
The public composition stays modular:

| ESPHome component | Espressif backend it owns | Required project components | Optional peers |
|---|---|---|---|
| `esp_audio_stack` | IDF `esp_driver_i2s` for I2S ownership, `esp_codec_dev` for codec/data devices, RX acquisition and descriptor-owned TX refill, `esp_audio_effects` for rate/layout conversion | internal audio core shared primitives and ESPHome `microphone`/`speaker` surfaces | `esp_aec` or `esp_afe` through `processor_id`; `voip_stack`, MWW and VA as consumers |
| `esp_aec` | `esp-sr` low-level `afe_aec` API | internal audio core | `esp_audio_stack` or standalone `voip_stack` as the caller |
| `esp_afe` | `gmf_ai_audio` `esp_gmf_afe_manager` input/result callbacks plus `esp-sr` | internal audio core | `esp_audio_stack` as the required steady-frame caller |
| `voip_stack` | none of the new Espressif audio libraries directly | ESPHome network/audio surfaces | native ESPHome audio, or `esp_audio_stack` as the recommended mic/speaker owner for AEC/AFE/full voice builds |

`esp_audio_stack` does not depend on `voip_stack`. A user can install only
`esp_audio_stack` and optionally `esp_aec` or `esp_afe` for
a Voice Assistant, media-player, microphone/speaker, or custom callback build.
The cross-component validation only runs when both `esp_audio_stack` and
`voip_stack` appear in the same YAML, to prevent double ownership of AEC or
DC-offset correction.

![Shared music, TTS, wake word, Voice Assistant and VoIP audio pipeline](images/shared-audio-aec-pipeline.png)

_Shared audio paths for music, TTS, wake word, Voice Assistant and VoIP._

## Naming and license boundaries

Most GMF/audio components used by the audio backend are not generic MIT
libraries.
`gmf_ai_audio` and `esp_audio_effects` use Espressif's
modified MIT-style license: they may be used
with Espressif products, their copyright/permission notice must stay with copies
or substantial portions, and redistribution for non-Espressif products is
prohibited. `esp-sr` has the same practical hardware restriction. `esp_codec_dev`
is Apache-2.0.

Project policy:

| Area | Policy |
|---|---|
| Runtime target | Audio firmware using these components is for Espressif SoCs/products only. |
| Vendoring | Do not vendor Espressif source or binary blobs into this repository unless the license is reviewed again. Let ESPHome/IDF Component Manager resolve them during the user's build. |
| Notices | Keep this document and upstream component names/links current. If distributing prebuilt firmware, include the relevant Espressif notices/licenses with the firmware distribution. |
| Public component naming | Prefer a descriptive compatibility name that does not imply official Espressif ownership or endorsement. `esp_audio_bridge` or `esp_audio_stack` is safer than `espressif_audio`; if `espressif_audio` is used, documentation must state that it is an ESPHome/community component using Espressif libraries, not an official Espressif product. |
| Branding | Do not use Espressif logos or trade dress in the component UI/docs. If a logo is ever used, follow Espressif's logo guidelines and include their trademark disclaimer. |
| API wording | It is fine to say "uses Espressif ESP-IDF/GMF/ESP-SR components" when that is factually true. Avoid wording such as "official Espressif component" for this repository's own ESPHome component. |

## Reference components

These components are used as official reference material for board and codec
conformance, but are not currently a replacement for `esp_audio_stack`:

| Component or BSP | Used for | License family | Notes |
|---|---|---|---|
| `espressif/esp_board_manager` / `periph_i2s` | Reference for Espressif board-level I2S ownership | Espressif Modified MIT, restricted to Espressif products | Audited but not used by the active backend. The adapter uses official `esp_driver_i2s` internally, but currently hides DMA channel config and enables channels during peripheral ref, which does not fit this ESPHome lifecycle. |
| Waveshare `esp32_p4_wifi6_touch_lcd_x` BSP | Reference for Waveshare P4 pinout, ES8311/ES7210 setup and PA control | See upstream BSP package | The BSP uses `esp_codec_dev` and standard I2S examples. Our full-duplex TDM path still needs custom ESPHome integration for mic/ref staging, mixer, VoIP calls and Home Assistant entities. |

## Generated-code coverage

FULL AEC/AFE profiles expose SR low-cost and SR high-performance modes, with
high-performance as the default. Their DSP and user selector share one
initial-mode setting. Select low-cost when the board's memory budget requires
it. Phone-only profiles keep their existing FD/VoIP modes independently.

The current generated-code snapshots confirm:

- Waveshare P4 landscape AFE: TDM ES7210 input and ES8311 output go through
  `esp_codec_dev`; both microphones are averaged before AFE. VAD and AEC start enabled.
  It uses `gmf_ai_audio` and the
  same ESP-SR v2 generation as the S3 dual-mic target, not the historical
  standalone P4 ESP-SR 2.3.x override.
- Waveshare S3 full AFE: TDM ES7210 input and ES8311 output also go through
  `esp_codec_dev`; both microphones feed mono AFE with noise suppression.
- Spotpear FULL AFE: ES8311 stereo RX supplies one microphone and the separate
  right-channel DAC reference. AFE uses a single microphone without SE/BSS,
  with SR high-performance as the default.
- Spotpear phone-only AEC: ES8311 input and ES8311 output go through
  `esp_codec_dev`; stereo RX supplies mic plus playback reference, and the
  processor is standalone `esp_aec` over Espressif's `afe_aec_create("MR", ...)`
  contract.
- Generic S3 AEC: remains no-codec and uses standalone `esp_aec` over the same
  `esp_audio_stack` bus facade, with `previous_frame` as the light reference
  profile for voip-only and full AEC presets.
- Generic S3 AFE: remains no-codec but uses `esp_afe` over the same bus facade,
  with the TYPE2-style software reference path for larger flash layouts.
- Generic S3 dual-bus VoIP: remains no-codec and uses the same
  `esp_audio_stack` facade, but creates separate ESP-IDF I2S simplex channels
  for RX and TX. This path is only compiled when YAML uses `rx_bus` and `tx_bus`.

For the earlier Home Assistant entity layout, see the
[historical AFE runtime controls capture](https://github.com/n-IA-hane/esphome-intercom/blob/ded4014ab83e1c73333b377e867490450afaa24b/docs/images/afe-controls.png).

![Wake-word barge-in and media ducking](images/ducking-barge-in.gif)

## Source audit findings

The current integration has been checked against the Espressif component sources
resolved in the generated builds:

- `esp_codec_dev` accepts `codec_if = NULL` as long as `data_if` is present and
  `dev_type` is not `ESP_CODEC_DEV_TYPE_NONE`. That remains a valid upstream
  pattern, but the current `esp_audio_stack` no-codec backend intentionally uses
  direct `esp_driver_i2s` read/write so 4 MB Generic AEC profiles do not pull
  codec or GMF IO dependencies.
- The shared I2S data interface plus separate IN and OUT device handles is an
  official pattern. Espressif's `codec_dev_test` creates one `data_if`, one
  ES8311 DAC device and one ES8311 ADC device, then opens, closes and reopens
  record and playback in both orders.
- Spotpear's single physical ES8311 does not need to be forced into one
  `ESP_CODEC_DEV_TYPE_IN_OUT` device. Espressif's ES8311 driver tracks paired
  ADC/DAC codec instances internally, and the official test covers the same
  split-device shape we use for ESPHome's separate microphone and speaker
  surfaces.
- The TDM ES7210 plus ES8311 flow is also covered by Espressif tests: playback
  uses ES8311 OUT, record uses ES7210 IN, both share one I2S `data_if`, and the
  record side can select a non-contiguous TDM channel mask.
- Single-mic plus playback-reference AEC is covered by Espressif's low-level
  `afe_aec` contract: the input format `MR` means one microphone channel and
  one playback reference channel. Spotpear uses this direct official path after
  runtime testing showed the full AFE manager feed/fetch path saturating on the
  single-mic codec topology.
- Dual physical I2S buses are handled at the IDF channel layer, not by changing
  the ESP-SR audio contract. ESP-IDF supports simplex channel allocation by
  passing only one channel handle to `i2s_new_channel()`. The dual-bus no-codec
  path uses one RX simplex channel and one TX simplex channel on different I2S
  ports, then feeds the same mono mic plus playback reference frames to
  `afe_aec`.
- `esp_gmf_afe_manager` exposes runtime feature toggles for AEC, VAD and SE
  that are relevant to this ESPHome integration. It does not expose NS or AGC in
  its feature enum, so keeping NS/AGC changes as AFE recreate operations is
  deliberate while staying on the stock manager.
- `esp_gmf_afe_manager_get_chunk_size()` exposes the feed chunk size only. The
  adapter stages input to that native size and accepts processed output using
  the result's byte count. Its existing bounded FIFO separates native AFE
  output blocks from the stable ESPHome consumer frame size; receiving a
  larger result does not require changing the consumer's frame contract.

## PSRAM policy

Do not treat all Espressif components the same:

- `esp-sr` AFE exposes `memory_alloc_mode` in `afe_config_t`. Public YAMLs can
  choose `more_internal`, `internal_psram_balance` or `more_psram`; the current
  default stays aligned with Espressif's PSRAM-friendly AFE profile unless a
  board-specific test proves otherwise.
- GMF AI Audio 1.1.1 exposes the official `stack_in_internal` setting separately
  for the Manager's feed and fetch tasks. The integration selects internal
  stacks on P4 and preserves the default placement on S3. This setting does
  not relocate AFE models or audio buffers. The Manager object and feed buffer
  still use `heap_caps_calloc_prefer(..., MALLOC_CAP_SPIRAM,
  MALLOC_CAP_INTERNAL)`; default task stacks use PSRAM when available.
- `gmf_core` OAL helpers generally allocate from PSRAM when
  `CONFIG_SPIRAM_BOOT_INIT` is enabled. We currently use only the GMF AFE
  manager path, not a full GMF pipeline.
- `esp_codec_dev` does not expose a PSRAM policy in its public codec/data APIs.
  Our integration passes existing IDF I2S handles and the component mostly owns
  small codec/data interface objects plus codec register state.
- `esp_audio_effects` `esp_ae_rate_cvt` exposes quality/performance knobs
  (`complexity` and `perf_type`), but no public "allocate in PSRAM" knob. Our
  wrapper controls the scratch buffers it owns and opens all converter handles
  before the first realtime frame.
- Placement is profile-specific. Current P4 FULL keeps AFE feed scratch and
  staging ring internal; the headless Waveshare S3 AFE profile places both in
  PSRAM. P4 FULL also keeps VoIP frame buffers internal, while the S3 profile
  selects PSRAM for them. Other Audio Stack buffers and task stacks have their
  own settings. DMA descriptors and I2S driver buffers remain internal. Read the
  selected device/audio profile rather than applying one historical stress
  configuration to every board.

Runtime test interpretation: PSRAM use inside GMF/esp-sr is expected. If a test
crashes or glitches, first capture the stack and memory snapshot; do not fork or
override Espressif allocation policy without evidence.

Spotpear Ball V2 FULL sets the standard IDF
`CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL` threshold to `512`. Eligible generic
allocations above that size prefer PSRAM, leaving more internal memory available
for allocations that require it, including TLS/AES DMA buffers. Explicit DMA
requirements and the internal-memory reserve remain unchanged. With Sendspin
radio, a VoIP call and an Assist HTTPS reply running together, the measured
largest free DMA block after TTS increased from 7,424 to 21,504 bytes compared
with the previous `4096` threshold; a warm repeat retained 21,504 bytes. Both
policies completed TTS in that comparison, so this demonstrates additional
headroom rather than a guarantee against every allocation failure. See IDF's
[allocation policy](https://github.com/espressif/esp-idf/blob/v5.5.6/components/heap/heap_caps.c).

## Migration matrix

The current direction is to use Espressif code where it cleanly owns a problem,
and keep ESPHome code where it owns board wiring, callbacks, Home Assistant
entities or device-specific data routing.

| Candidate | Upstream role | Decision | Reason |
|---|---|---|---|
| `esp_gmf_afe` from `gmf_ai_audio` | Full GMF AFE element over the AFE manager | Not used | Its wake-up/command state machine and pipeline ports are unnecessary when ESPHome owns MWW/VA state. The direct Manager callbacks also avoid needing the element's custom immediate-output API. |
| `esp_gmf_afe_manager` from `gmf_ai_audio` | Owns esp-sr AFE feed/fetch tasks, suspend/resume and runtime feature toggles | Integrated now | ESPHome supplies input and result callbacks directly, retaining the existing bounded input/output FIFOs. No element, pipeline or additional GMF processing task is created. The I2S owner retains ESPHome microphone/speaker semantics. |
| `esp_gmf_aec` from `gmf_ai_audio` | GMF pipeline element for standalone AEC | Defer | It is relevant to future standalone AEC cleanup, but the current `esp_aec` path already uses the same low-level esp-sr `afe_aec` engine without importing GMF port ownership into ESPHome's microphone and speaker facade. |
| `afe_aec` from `esp-sr` | Low-level standalone AEC API | Integrated now | No-codec and Spotpear single-mic AEC devices keep a direct ESPHome-friendly processor while still using Espressif's current AEC implementation and official `MR` input format. |
| `gmf_audio` / `aud_rate_cvt`, `aud_bit_cvt`, `aud_deintlv`, `aud_intlv` | GMF audio pipeline elements for conversion and layout | Deferred | Official examples run codec at 48 kHz and insert GMF conversion elements before AEC. `esp_audio_stack` currently uses the lower `esp_audio_effects` primitives in-place; full GMF task/port ownership remains a future step. |
| `esp_audio_effects` / `esp_ae_rate_cvt`, `esp_ae_bit_cvt`, data weaver, channel convert | Standalone C API behind GMF conversion elements | Integrated now | RX bit/rate/layout conversion, mono-speaker duplication onto stereo STD TX, TDM TX layout, TX bit conversion and stereo-to-mono software AEC reference conversion use Espressif APIs. True `speaker_channels: 2` STD output is already ESPHome interleaved PCM and is written directly. `audio_effects.rate_cvt_complexity` and `audio_effects.rate_cvt_perf_type` expose the official rate-converter knobs in YAML. |
| `gmf_io` / `io_codec_dev` | GMF IO wrapper around codec-device read/write | Not used in `esp_audio_stack` | Sendspin / `speaker_source` need playback timestamps tied to I2S DMA completion. `esp_audio_stack` therefore owns RX acquisition and TX descriptor refill, and pairs the public ESP-IDF I2S completion callback with the exact descriptor and playback generation. Codec configuration remains with `esp_codec_dev`. |
| `esp_codec_dev` | Codec control plus I2S read/write abstraction | Integrated now | `esp_audio_stack` now creates one shared I2S data interface and separate IN/OUT codec devices, matching Espressif's test pattern. ES7210, ES8311, ES8388, ES8374 and ES8389 control/gain/volume/mute/data read/write go through the official component while ESPHome keeps mic/speaker callback routing. |
| `esp_board_manager` / `periph_i2s` | Board/peripheral lifecycle manager for I2S TX/RX STD/TDM/PDM | Audited, not active | Official adapter, but it currently hides `i2s_chan_config_t` DMA/auto-clear policy and enables channels on ref. Active backend stays on official `esp_driver_i2s` direct ownership. |
| `esp_capture` audio sources | High-level capture sources, including codec AEC capture | Do not integrate now | It owns a capture pipeline and source lifecycle intended for recording/streaming. It conflicts with ESPHome's microphone, speaker, mixer and VoIP ownership. Useful as reference only. |
| Waveshare BSP | Board pinout, codec, PA and display/touch setup | Copy patterns only | It validates hardware constants and codec setup style. Its audio examples are standard I2S/codec flows, not our 48 kHz full-duplex TDM with two mics plus reference. |

## Exposed capability checklist

The public `esp_audio_stack` surface is deliberately broad enough for custom
audio boards while still keeping fake knobs out:

1. **STD stereo speaker output** is exposed through `esp_audio_stack.speaker_channels: 2` plus `num_channels: 2` and the standard ESPHome speaker platform. `num_channels` alone stays a physical bus setting so codec-feedback boards can keep mono media playback on a stereo TX bus.
2. **TDM layout** exposes `tdm_total_slots`, one or two mic slots, `tdm_ref_slot` and `tdm_tx_slot`. RX slot extraction and TDM TX layout use Espressif audio-effects primitives.
3. **Codec selection** exposes ES7210 input plus ES8311/ES8388/ES8374/ES8389 generic input/output through `esp_codec_dev`.
4. **Rate and bit conversion** expose official `esp_ae_rate_cvt` complexity/performance and automatic bit-depth conversion for 24/32-bit bus formats.
5. **Processor integration** stays behind the `AudioProcessor` facade so users can pick `esp_aec`, `esp_afe`, or no processor without depending on `voip_stack`.
6. **Lifecycle/power hooks** expose audio, mic, speaker and amplifier-required edges for board-level PA and power policy.

Not exposed as YAML switches yet: PDM full-duplex, arbitrary GMF element graphs,
codec-private analog register scripts, and raw multi-channel microphone output
as a standard ESPHome microphone. Those require separate backend/component work;
exposing them as inert options would make custom builds harder to debug.

## Stereo microphones and software reference

The existing STD I2S path supports `rx_slot_mode: stereo` with
`rx_mic_slots: [left, right]`. The BOX-3 AFE profile uses two microphone channels
plus the software playback reference, with `mic_num: 2`. It does not use the
ES8311 stereo DAC-reference mode or a hardware TDM reference slot. Its current
configuration is documented in the [experimental BOX-3 guide](../yamls/experimental/esp32-s3-box-3/README.md);
implementation support is not physical qualification of every stereo MEMS board.

## Practical rule

When adding or updating audio features, prefer Espressif-provided managers and
codec helpers when they fit the ESPHome architecture. Keep copyright and license
notices intact, cite the component dependency in the relevant ESPHome component,
and do not vendor Espressif source or binaries into this repository unless the
license is reviewed again.
