# Third-party notices

Project-authored code in this repository is MIT-licensed unless a file states
otherwise. ESPHome-derived runtime files retain ESPHome's GPLv3 terms; Python
and non-runtime files in those component families retain MIT terms.

This file only records the third-party code or build-time dependencies that
matter for normal source and firmware redistribution.

## ESPHome-derived code

ESPHome's license is included in `licenses/ESPHOME-LICENSE.txt`.

| Local path | Upstream | Notes |
|---|---|---|
| `esphome/components/voice_assistant/` | ESPHome `96ac1ea5ace2297abaa705608b70e30861b324ae` | Noncontinuous idle completion, callback ordering and retry of stop requests refused by the native API. |
| `esphome/components/speaker_source/` | ESPHome `96ac1ea5ace2297abaa705608b70e30861b324ae` | Terminal source error cleanup through the existing player owner. |
| `esphome/components/mipi_dsi/` | ESPHome `96ac1ea5ace2297abaa705608b70e30861b324ae` | Display-owned transforms, serialized UI/video writes and composed readback. |
| `tests/fixtures/official_esphome/` | Exact official revisions and file hashes in its `sources.json` | Historical Micro Wake Word regression fixture from before the model reload fix. |

The local lifecycle/display adaptations above are loaded through the maintained
`ext_components_source` includes. Their `UPSTREAM.md` files describe the bounded
deltas. HTTP, Micro Wake Word, audio, mixer, resampler, speaker and OTA
come from the installed official distribution. Its license applies to
generated firmware and the copied runtime and Python files.

The host tests use the canonical ESPHome test entrypoint. CI retrieves
micro-decoder and micro-flac sources at specific revisions for those tests.

`tests/fixtures/wake_word_models/` contains byte-preserving base64 copies of the
official Alexa and Stop model assets by Kevin Ahrendt for offline schema tests.
The fixture `sources.json` records source URLs and decoded SHA256 identities.
These assets retain Apache License 2.0; see `licenses/APACHE-2.0.txt`.

## Optional LVGL LZ4 decoder

The optional `lvgl_lz4` static image platform enables the
[LZ4 decoder bundled with LVGL 9.6.0](https://github.com/lvgl/lvgl/blob/80ca777e37a2b176770726a02e07a6fb79ef0b39/src/libs/lz4/lz4.c).
Its notice follows.

```text
   LZ4 - Fast LZ compression algorithm
   Copyright (C) 2011-2023, Yann Collet.

   BSD 2-Clause License (http://www.opensource.org/licenses/bsd-license.php)

   Redistribution and use in source and binary forms, with or without
   modification, are permitted provided that the following conditions are
   met:

       * Redistributions of source code must retain the above copyright
   notice, this list of conditions and the following disclaimer.
       * Redistributions in binary form must reproduce the above
   copyright notice, this list of conditions and the following disclaimer
   in the documentation and/or other materials provided with the
   distribution.

   THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS
   "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT
   LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR
   A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT
   OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
   SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT
   LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE,
   DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY
   THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT
   (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
   OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

## Contributed camera component

| Build source | Origin | License |
|---|---|---|
| `Psix-anp/esphome-esp-video-camera` external component | Repository maintained by GitHub user `Psix-anp`, derived from ESPHome PR 16944 and retaining `@youkorr` as code owner | ESPHome split license, GPLv3 for C/C++ runtime files and MIT for Python and other files. The external repository includes its complete `LICENSE` and `NOTICE`; this repository also includes the ESPHome license in `licenses/ESPHOME-LICENSE.txt`. |

## Runtime Python dependency

| Dependency | Used by | License |
|---|---|---|
| `numpy>=2.0.0` | Home Assistant audio conversion paths | BSD-3-Clause |

`numpy` is installed by Home Assistant from the package index; it is not
vendored in this repository.

## IDF Component Manager dependencies

ESP firmware builds may resolve these dependencies through ESPHome/ESP-IDF
Component Manager. They are not vendored here; their upstream licenses apply.

| Component | Used by |
|---|---|
| `esphome/esp-audio-libs`, `esphome/micro-decoder`, `esphome/micro-flac`, `esphome/micro-mp3`, `esphome/micro-opus`, `esphome/micro-wav` | ESPHome audio/media decoder paths. |
| `espressif/esp_audio_effects` | ESP Audio Stack rate/format/channel conversion. |
| `espressif/esp_codec_dev` | ESP Audio Stack codec-backed I2S paths. |
| `espressif/esp-dsp`, `espressif/esp-sr`, `espressif/gmf_ai_audio` | ESP AEC/AFE profiles. |
| `espressif/esp_video` 2.6.0, `esp_ipa` 2.5.x | P4 V4L2 camera, ISP and image-processing pipeline. Espressif MIT license; see `licenses/ESPRESSIF-MIT.txt`. |
| `esp_cam_sensor` 2.7.x, compatible `esp_sccb_intf` | P4 camera-sensor and SCCB drivers. Apache-2.0; see `licenses/APACHE-2.0.txt`. |
| `espressif/esp_h264` 1.3.6 | Optional P4 hardware H.264 encoder and software decoder. Apache-2.0; see `licenses/APACHE-2.0.txt`. |
| `espressif/esp_image_effects` 1.1.0 | Optional P4 H.264 I420-to-PPA color-layout conversion. Espressif Modified MIT; see `licenses/ESPRESSIF-MODIFIED-MIT.txt`. |

Firmware using Espressif-restricted components is intended for Espressif
products/SoCs.

## Opus audio

ESPHome selects micro-opus for SIP and media playback. The December beta
selects 0.4.1. Check the resolved version and its upstream notices before
distributing a firmware binary.

| Component | License and original notices |
|---|---|
| micro-opus wrapper | Apache-2.0: [license](licenses/MICRO-OPUS-LICENSE.txt) and [NOTICE](licenses/MICRO-OPUS-NOTICE.txt). |
| Opus encoder and decoder | BSD-3-Clause: [copyright, conditions, disclaimer and patent-license references](licenses/OPUS-COPYING.txt). |
| microOggDemuxer | Apache-2.0: [license and copyright](licenses/MICRO-OGG-DEMUXER-LICENSE.txt). |

These files reproduce the upstream texts without modification. Paths inside the
original NOTICE refer to the upstream layout; the table maps them to our copies.
Both source and binary redistributions must retain the applicable notices. When
redistributing firmware containing these components, include these texts in the
documentation or other materials provided with the binary. A bare firmware
binary does not carry this accompanying documentation. The firmware candidate
bundler copies the repository license, this notice and the `licenses/` texts
into its bundle. Keep the Opus royalty-free patent-license references and do
not imply upstream endorsement. These materials cover the Opus dependency;
they do not replace other firmware dependency licenses or source requirements.

## Documentation assets

Images and videos under `docs/images/` are project documentation assets unless
a file-specific notice says otherwise.

## Community assistant assets

The Starfleet-inspired artwork under `assets/images/assistant/starfleet/` and
optional ringtone under `assets/sounds/starfleet/` were contributed by GitHub
user [rvdv01](https://github.com/rvdv01) for inclusion in this project through
[discussion #110](https://github.com/n-IA-hane/esphome-intercom/discussions/110).
The original asset files are retained unchanged; provenance and usage are
recorded in the theme's README. This attribution concerns the submitted
artwork and audio, not ownership of the depicted Star Trek identifiers.
