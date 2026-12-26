# Device configurations

Start here to choose and build an ESPHome device. Use the profile for your exact
board before changing features or studying its internal packages. Maintained,
experimental and untested profiles are listed separately; appearing in this
directory does not by itself mean that a board has passed hardware testing.

The one-device-package layout and `firmware_features` examples describe the
selected source tree. Capabilities differ between releases; keep the YAML,
packages and components from one matching
coordinated revision. Updating documentation does not add optional registration,
LDAP or receive video to an older binary.

## Choose a starting point

| Your first goal | Start with | Next step |
| --- | --- | --- |
| An ESP telephone | Your board under [`voip-only/`](voip-only/) | Make and receive one call before changing SIP or audio settings |
| Assist, wake word, calls and music on one ESP | Your board under [`full-experience/`](full-experience/) | Keep its defaults for the first build, then edit its feature list |
| A display, camera or unusual board | The exact model in the [device catalog](../packages/DEVICE_CATALOG.md) | Read that profile's hardware and qualification notes |
| A board you wired yourself | A generic profile with the matching audio topology | Check GPIOs, flash, PSRAM and microphone/reference wiring first |

For example, the headless Waveshare S3 Audio uses
[`waveshare-s3-full-afe.yaml`](full-experience/single-bus/waveshare-s3-full-afe.yaml);
the round Spotpear Ball v2 uses
[`spotpear-ball-v2-full-afe.yaml`](full-experience/single-bus/spotpear-ball-v2-full-afe.yaml).
The Waveshare touch-screen models have separate profiles. A similar board name
is not enough to select the correct wiring.

For the **Waveshare 1.85C BOX V2**, the
[unified FULL YAML](full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full.yaml)
provides `audio_processor`, `mic_mix` and `voip_transport` substitutions. Start
there to choose AEC/AFE, separate/averaged microphones and SIP UDP/TCP without
copying hardware or application wiring. Read the [choice table](../packages/README.md#choose-processing-and-sip-on-waveshare-box-v2)
before changing processing; V1 is a different board.

For a dedicated telephone on the same BOX V2 hardware, use the
[VoIP-only YAML](voip-only/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-voip.yaml).
It includes the touch phone interface, shared directory, BLF and voicemail
indicators, with Opus enabled. Its mono AEC receives the averaged microphones.
The FULL profile keeps PCM and optional G.722 for calls alongside Assist, wake
words and media playback. Choose the profile for the job you need.

## How to use

These profiles require ESPHome 2026.12.0 or newer and select ESP-IDF 6.1.1. Select
the YAML for your board as usual. The earlier Intercom 2026.11.0 profiles use
ESPHome 2026.10. See the [builder instructions](../docs/STABILIZATION.md#build-the-maintained-recipes).

1. Before importing a device in ESPHome Device Builder, open **Secrets**.
   Add any missing Wi-Fi entries to `secrets.yaml`. For the CLI, put this
   file next to the device YAML.

   ```yaml
   wifi_ssid: "your_network"
   wifi_password: "your_password"
   ```

2. Download the YAML for your device and any companion files explicitly required
   by it, such as a custom partition CSV. Keep companion files beside the YAML.
3. Set `name` and `friendly_name` in its existing substitutions. Keep `name` when
   updating the same device. On generic boards, adapt the pin and memory settings
   to your hardware; board-specific GPIOs normally stay as supplied.

4. Keep any existing API encryption, OTA authentication and network settings
   when migrating a device. Read all `!secret` references in the chosen profile
   and its configuration errors; some overlays have additional prerequisites.
5. Validate, compile and install using ESPHome Device Builder, or use the CLI
   below from the folder containing the YAML. The first installation normally
   uses USB; later updates can use OTA after the device joins your network.
6. Add the device through Home Assistant's ESPHome integration. With VoIP Stack
   installed and `voip` selected, check its phonebook entry and make a call. For
   FULL voice features, select the device's Assist pipeline as well. An existing
   PBX instead uses the [classic-PBX setup](../docs/CLASSIC_PBX.md).

If Device Builder reports an import error, refresh the device list before
importing again. If the device is present, run **Validate**. For a missing
`wifi_ssid` or `wifi_password`, update the shared secrets and validate again.
You can keep the imported file even if the error points into a board package.

### Add a second SIP account

To keep your Home Assistant line and register the same phone with another PBX,
find **Optional SIP account on another PBX** at the end of the device YAML.
Add `pbx_sip_password` to `secrets.yaml` beside it. Uncomment the example from
`voip_stack:` through `transport:` and enter the SIP server and username.
Leave `domain` and `auth_username` commented unless your PBX supplies different
values for them.

Keep `default_line: ha` for outgoing calls through Home Assistant or change it
to `pbx` to use the other server. Both lines can receive calls. The optional
registration log and any extra codecs belong under the same `voip_stack:` key.
See [registered ESP lines](../docs/ESP_REGISTRATION.md#configuring-a-manual-account)
for per-call line selection.

### Validate and install

For the headless Waveshare example, the CLI commands are:

```bash
esphome config waveshare-s3-full-afe.yaml
esphome run waveshare-s3-full-afe.yaml
```

Use your actual filename for another board. `config` validates the composed
configuration; `run` builds and offers an upload. A valid configuration does not
prove physical audio quality. Start with low volume and check capture, playback,
hangup and a second call before adding custom behavior.

Public YAMLs fetch packages, components and assets automatically. Keep their
references coordinated as described in [source selection](#local-development-vs-release-mode).
When updating an old copy, start from the current board YAML and transfer your
settings using the [migration checklist](../docs/BREAKING_CHANGES.md#development-firmware-new-device-packages).

## Continue from simple to advanced

1. **One small change:** remove `sendspin` from the existing feature list, keeping
   ordinary music playback. [Example](../packages/README.md#1-remove-one-optional-feature).
2. **Choose the device's job:** keep just voice and wake word, then optionally add
   telephone and music. [Examples](../packages/README.md#2-build-a-voice-satellite).
3. **Customize a supported board:** adjust a substitution or extend an existing
   component by ID. [Example](../packages/README.md#5-customize-one-setting).
4. **Build for different hardware:** follow the device composition to the board
   and audio backend, then validate each layer. [Walkthrough](../packages/README.md#6-follow-a-feature-to-its-implementation).

The bus and processor sections below explain hardware choices. They are not
additional steps that every owner of a supported board must perform.

## Structure

```text
yamls/
  voip-only/         VoIP without Voice Assistant or Wake Word
    single-bus/          Devices using esp_audio_stack (mic+speaker on same I2S bus)
    dual-bus/            Devices using esp_audio_stack rx_bus + tx_bus
    esphome-native/      Native ESPHome mic/speaker examples

  full-experience/       VA + MWW + VoIP (complete voice assistant hub)
    single-bus/          esp_audio_stack full profiles
    dual-bus/            esp_audio_stack full profiles with separate RX/TX buses
    esphome-native/      Native ESPHome audio profiles for processed/separate paths

  experimental/          Untested topologies (compile-only, contributions welcome)
  untested/              Reference configurations awaiting hardware qualification
```

Debug should be enabled through component options such as `debug: true`,
`audio_debug: true`, or component-specific telemetry flags, then disabled again
for release builds. The repository does not publish separate debug device YAMLs;
reusable opt-in debug packages can live under `packages/debug/`.

## Single-bus vs dual-bus

- **Single-bus**: mic and speaker share one I2S peripheral via `esp_audio_stack`. Used by devices with audio codecs (ES8311, ES7210+ES8311). Enables stereo AEC reference, TDM multi-mic, and 48kHz bus rate with Espressif `esp_ae_rate_cvt` conversion to 16kHz.

- **Dual-bus**: mic and speaker on separate I2S peripherals using `esp_audio_stack`
  `rx_bus` and `tx_bus` with official ESP-IDF I2S simplex channels. Simpler setup
  for MEMS mic + class-D amp boards (SPH0645 + MAX98357A).

- **Native ESPHome**: `voip_stack` binds directly to ESPHome `microphone`
  and/or `speaker` components. Use it for mic-only/speaker-only endpoints,
  hardware/DSP-processed audio, or independent mic/speaker paths that do not
  need software AEC. Use `esp_audio_stack` instead for shared-bus or
  software-reference builds.

## Audio processor: esp_aec vs esp_afe

- **esp_aec**: Lightweight echo cancellation only. Recommended for voip-only
  and constrained custom voice targets. The maintained Generic FULL reference
  uses 8 MB flash; choose the profile's actual OTA layout when budgeting size.
- **esp_afe**: Full Espressif AFE pipeline (AEC + NS + VAD + AGC + optional
  dual-mic Speech Enhancement). Higher flash/RAM cost, but adds the full
  frontend and runtime diagnostics. Generic full AFE is intended for app slots
  larger than the default 4 MB OTA layout, so 8 MB or 16 MB flash is the
  practical target. See the [esp_afe component README](https://github.com/n-IA-hane/esphome-audio-stack/tree/main/esphome/components/esp_afe) for details.

## Product mode

Each ESP flashed with these YAMLs is an independent SIP phone. Its selected
account/line and resolved directory record determine whether a destination is
called through HA or directly. A direct peer route needs a compatible SIP
transport and usable destination; HA can bridge separately negotiated UDP and
TCP legs. A friendly name alone does not decide which path is used.

VoIP uses standard SIP rather than the retired proprietary intercom protocol.
Its native HA interface exposes phonebook, destination and caller entities when
that interface is enabled; standalone firmware can omit it. `transport: udp` selects
SIP/UDP signaling and `transport: tcp` selects SIP/TCP signaling; audio remains
RTP/UDP in the current profile. Static contacts are optional local entries for
offline/custom installs. Current managed profiles enroll their HA account
privately through ESPHome and obtain shared contacts through LDAP. BLF/presence
and MWI use separate SIP subscriptions; the public phonebook sensor and JSON
action remain compatibility projections. See [ESP/HA integration](../docs/ESP_ENTITY_SURFACE.md).

## Select firmware features

Each supplied profile includes one complete device package. Edit its existing
`firmware_features` substitution to select voice, wake word, telephone, music,
Sendspin, timers and the hardware options offered by that profile. The matching
callbacks, controls and presentation follow that selection.

The Waveshare 1.85-inch, P4 and Spotpear Ball V2 display recipes have
[independent dimming and screen-off timers](../packages/README.md#screen-dimming-and-timeout).
Set the times in Home Assistant or under **Options > Power** on supported
displays. A delay of zero disables that action.

See the [package guide](../packages/README.md) for the feature table, dependencies,
examples and migration of older includes. These firmware choices do not gate
Home Assistant's PBX services. Standalone phones keep their lightweight callback
path; FULL devices use the shared runtime coordinator.

## Choose an Assist avatar

FULL Waveshare S3 Touch LCD, Spotpear Ball V2 and Waveshare P4 profiles use
Raven by default. To switch to n-IA-hane, change the existing line under
`substitutions:` and rebuild.

```yaml
  ai_avatar: n-IA-hane
```

Both avatars have animations for idle, listening, thinking and three reply
moods. Start a reply with `:-)`, `:-|` or `:-(` to choose happy, neutral or
angry. Without a prefix, replies use neutral. Startup, connection problems,
errors and a ringing timer use still pictures. Sendspin cover art takes over
during music playback when available.

<details>
<summary>Preview Raven and n-IA-hane</summary>

**Raven at rest** Raven lifts a black rose in her steel hand and blows it into dust.
The animation lasts seven seconds.

![Raven holding a black rose on the round Spotpear Ball V2 display](../docs/images/spotpear-raven-rose.jpg)

[Watch the MP4](../docs/images/raven-idle.mp4)

![Raven lifting the black rose with her mechanical hand](../docs/images/raven-idle.gif)

**Spotpear Ball V2 between animations**

![Raven at rest on a round display with the time and status icons](../docs/images/spotpear-raven-idle.jpg)

**Raven when the reply starts with `:-)`**

![Raven's happy reply](../docs/images/raven-happy.gif)

**n-IA-hane at rest** [Watch the MP4](../docs/images/n-IA-hane-idle.mp4)

![n-IA-hane's idle animation](../docs/images/n-IA-hane-idle.gif)

</details>

The firmware includes only the selected size and avatar. The round displays
use circular MJPEG clips at 8 fps on Spotpear (240 px) and Waveshare S3
(360 px). The P4 uses square 400 px clips at 10 fps. No video conversion
tools are needed. The idle animation runs once every 25 seconds.
Hidden pages release their animation buffers.

The existing `default`, `f_off` and `starfleet` folders still work.
They use their animated idle WebP and separate PNG state pictures. To replace
only the idle animation, put an animated GIF beside the device YAML and add
this line under `substitutions:`.

```yaml
  idle_animation_file: idle.gif
```

ESPHome reads the frame timing and resizes the file for the display. The player
runs this custom animation forward and backward, so supply the forward sequence.

## Package map

Follow `packages/devices/<profile>.yaml` from the chosen YAML. It links the board,
audio backend and complete feature modules. Screen geometry is in presentation
layouts; runtime priorities and call/audio ownership stay in their shared owners.
The [directory map](../packages/README.md#find-the-implementation) explains where
to find each part. A package file is not a second audio or SIP engine.

## Production logging

Public YAMLs ship with `logger.level: INFO`. INFO covers all user-visible call-lifecycle, mic-consumer attach/detach and AFE/AEC mode-switch milestones. Flip to `DEBUG` only while developing; deep audio paths stay behind component options such as `audio_debug: true` or `esp_audio_stack.telemetry: true`. Local debug packages and generated host YAMLs are intentionally ignored by git.

## P4 status

Waveshare P4 Touch YAMLs build and boot with the maintained audio/LVGL state
model, SR high-performance FULL AFE defaults and their selected ESPHome/ESP-Hosted
baseline. The following profiles configure distinct media roles; historical
qualification applies only to the identified firmware, hardware and workload:

- [`waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml`](full-experience/single-bus/waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml)
  combines bidirectional RTP/JPEG, the native Home Assistant camera,
  dual-microphone AFE and the full Voice Assistant runtime;
- [`waveshare-p4-touch-videophone-jpeg.yaml`](voip-only/single-bus/waveshare-p4-touch-videophone-jpeg.yaml)
  is the lightweight bidirectional RTP/JPEG videophone;
- [`waveshare-p4-touch-videophone-h264.yaml`](voip-only/single-bus/waveshare-p4-touch-videophone-h264.yaml)
  is the lightweight bidirectional H.264 videophone.

The full SIP/JPEG profile pauses the wake-word recognizer only while
negotiated video media is active. It never changes the stored Wake Word choice;
normal readiness conditions decide whether recognition resumes afterward.
Audio-only calls leave Wake Word unchanged. Treat P4 as a hardware-specific
target: hosted Wi-Fi/SDIO firmware, LVGL/PPA, media transport and task
scheduling matter more on P4 than on compact S3 boards.

For a reset, hang or Wi-Fi failure, preserve the exact firmware identity,
boot/reset log and hosted-MCU version before changing the device. Check the
[P4 hardware guide](../docs/P4_HARDWARE_AND_MEDIA.md) and the selected SDK's
ESP-Hosted compatibility requirement. A C6 update or ROM recovery is a response
to an identified need, not the first generic fix for an audio failure.

Supported S3 FULL displays also have a JPEG receive path, separately from S3
camera transmission. See the [media roles](../docs/SIP_VIDEO.md#esp32-s3-receive-display);
a camera profile alone does not supply a receive display or H.264 decoder.

## Local development vs release mode

Public YAMLs use **remote mode** to fetch their dependencies from GitHub.
Follow the release's source references: changing only the device-package URL
can combine new YAML with old component APIs. An unpublished development package
is not made available by leaving its URL on `main`.

If you are working inside a local clone and want them to point back at your
checkout, run:

```bash
./scripts/yaml_paths.sh local
```

When you are ready to switch them back to the published form:

```bash
./scripts/yaml_paths.sh main
./scripts/yaml_paths.sh check --expect remote --ref main
```

The `main` command reads each repository's `release_tag` from
[the source catalog](../qualification/sources.json). This also covers
component defaults in included packages, image URLs and the P4 IDF source.
When preparing a release, update the package tag and only the component
tags that changed. The script never creates tags. Use `dev` for rolling
development sources and `local` for sibling checkouts. An explicit
`--manifest` replays the exact commits in a release's `coordinated-sources.json`.
The Voice PE base keeps its upstream revision. Review the
[component selection](../docs/DEPLOYMENT_GUIDE.md#esphome-external-components)
and the diff before publishing.

## Not sure which one to pick?

See [../docs/DEPLOYMENT_GUIDE.md](../docs/DEPLOYMENT_GUIDE.md) for a decision tree that maps hardware and requirements to the right preset.
