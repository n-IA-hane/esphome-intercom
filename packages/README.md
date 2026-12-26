# Composing device features

Start from the YAML for your board. It now selects one complete device package;
change its `firmware_features` list to choose what is compiled. You do not need to
find and remove a microphone callback, mixer input, button and timer in separate
files to remove a feature.

These recipes require ESPHome 2026.12.0 or newer and select ESP-IDF 6.1.1. Their
shared packages select the required external components. The earlier Intercom
2026.11.0 recipes use ESPHome 2026.10. See the
[builder instructions](../docs/STABILIZATION.md#build-the-maintained-recipes).

The package layout also exists in the earlier 2026.11.0 release; this guide also describes current
services, including optional directory, BLF, MWI and S3 JPEG reception.
Use the [matching source channel](../docs/DEPLOYMENT_GUIDE.md#esphome-external-components),
then start with the [device setup guide](../yamls/README.md#how-to-use) and use a coordinated source
revision containing this layout. Updating an older YAML is covered in the
[migration checklist](../docs/BREAKING_CHANGES.md#development-firmware-new-device-packages).

## Select features in the device YAML

For example, the headless Waveshare S3 Audio FULL AFE profile
contains:

```yaml
substitutions:
  firmware_features: [voice, wake_word, voip, directory, mwi, music, sendspin, timers, status_led, diagnostics]
  # Keep the board's other substitutions, pins and component sources.

packages:
  device: github://n-IA-hane/esphome-intercom/packages/devices/waveshare-s3-full-afe.yaml@v2026.12.2
```

Use that package together with all applicable
[coordinated component overrides](../docs/DEPLOYMENT_GUIDE.md#esphome-external-components);
changing only the package ref is insufficient. Stable installations retain
their release's sources and supported feature list.

Edit the existing list. These are examples of replacement values:

| Intended firmware | `firmware_features` |
| --- | --- |
| Voice Assistant and wake word | `[voice, wake_word]` |
| Voice Assistant and managed telephone | `[voice, wake_word, voip, directory, mwi]` |
| Display telephone with shared contacts and indicators | `[voip, directory, blf, mwi, display]` |
| Minimal telephone without those optional services | `[voip]` |
| HTTP music | `[music]` |
| HTTP music and Sendspin | `[music, sendspin]` |
| Full device without Sendspin | Keep the supplied list and remove `sendspin` |
| Full device without a screen or status LED | Remove `display`, `blf` and `status_led` |

Keep the features offered by the chosen board/profile. The microphone-only and
speaker-only telephone profiles retain their intentional audio direction; adding
`voice` to one does not turn it into a FULL profile. Voice PE's list selects our
VoIP overlay only: its official firmware continues to own Voice Assistant and
its hardware audio.

A single feature list belongs in the user-facing device YAML. ESPHome merges
lists contributed by different packages by appending them. Do not declare a
second list in another package and expect it to subtract from the first one.
These are compile-time choices, so changing them requires a firmware rebuild.
The profile's chosen AFE, AEC or native audio backend remains selected;
`firmware_features` chooses its application consumers. Choose a different
maintained backend profile when changing the audio-processing architecture,
or use the processor selector where the board provides one, as below.
They do not disable Home Assistant's PBX services or change its feature policy.

## Select a generic I2S microphone channel

Generic single-bus, dual-bus and native-I2S microphone profiles expose
`audio_mic_channel: left` or `right`. Match the microphone's L/R wiring:
INMP441 tied to GND selects left; tied to 3V3 selects right. Defaults preserve
the original wiring of each profile. Native profiles keep stereo capture and
select the requested channel consistently for Voice Assistant, wake word and
VoIP; the setting does not change speaker channels or codec/AFE slot mappings.

## Choose processing and SIP on Waveshare Box V2

The [unified V2 YAML](../yamls/full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full.yaml)
keeps the choices at the top. The package supplies the board's GPIOs, calibrated
codec/reference, 360x360 interface and application bindings:

```yaml
substitutions:
  audio_processor: aec
  mic_mix: average
  voip_transport: udp
```

Edit these existing values and rebuild. Only the chosen processor is compiled;
there is no runtime switch between AEC and AFE. SIP can use UDP or TCP while
RTP audio remains UDP. Direct ESP calls require matching SIP transports;
Home Assistant can bridge separately negotiated UDP and TCP legs.

| Processing choice | Microphone delivery | Result |
| --- | --- | --- |
| `aec` + `average` | Both physical microphones averaged | One input to standalone AEC, the unified YAML's default |
| `aec` + `passthrough` | First microphone | Existing single-microphone standalone AEC |
| `afe` + `average` | Both microphones averaged | Mono AFE, with `mic_num: 1` and SE/BSS disabled |

The maintained two-microphone AFE packages average both physical inputs
before AFE and keep the playback reference separate. WebRTC noise
suppression is enabled by default. In the V2 package, older AFE YAMLs with
`mic_mix: passthrough` also use the average. Standalone AEC still supports
both choices. See [the channel selection tests](../docs/WAVESHARE_V2_PROCESSING.md#why-the-afe-profiles-average-both-microphones).

The older V2 `full-aec.yaml` and `full-afe.yaml` filenames remain compatibility
entrypoints for standalone AEC and averaged AFE.
Both delegate to the same device implementation. Custom microphone IDs, GPIOs,
source refs and buffer settings can still be overridden in root substitutions.
These selectors currently belong to the V2 device package, not every board.
See the [V2 processing and hardware-check notes](../docs/WAVESHARE_V2_PROCESSING.md) for calibration, build optimization and measured limits.

To inspect all merged packages and substitutions without changing the source:

```sh
esphome config --no-defaults waveshare-s3-touch-lcd-1.85c-box-v2-full.yaml > device-expanded.yaml
```

This is ESPHome's native configuration view. External components and assets
remain referenced; it is not a self-contained firmware distribution. Keep
editing the original YAML, and do not add `--show-secrets` to share a config.
For codec-free stereo microphones and the available acquisition layouts, see
[Audio Stack microphone delivery](https://github.com/n-IA-hane/esphome-audio-stack/blob/main/docs/AUDIO_TUNING.md#1-choose-how-microphones-reach-the-processor).

The maintained Waveshare S3 and P4 two-microphone AFE profiles start with
echo cancellation, WebRTC noise suppression and voice activity detection
enabled. Their switches are **Echo Cancellation**, **Noise Suppression**
and **Voice Activity Detector**. **Voice Detected** reports speech.
The standalone P4 phone monitors voice only while capture is running.
The VAD switch starts on at boot. The P4 echo switch also starts on.
Noise suppression restores the saved selection and defaults to on.
Standalone AEC profiles do not load AFE controls. The optional telephone
NSNet stage is absent from the maintained YAMLs.

### Barge-in at high volume

If the wake word works in a quiet room but gets lost over a podcast, music
or an Assist reply, check **Master Volume** and the **media player volume**.
On some devices, setting both to 100% makes barge-in much less reliable,
even with echo cancellation and a calibrated wake filter.

Leave the player at your usual level and lower **Master Volume** one step,
for example from 100% to 95%. Replay the same passage and say the wake word
several times from your usual spot. Try a second passage with overlapping
voices. The best setting depends on the speaker, microphones and enclosure.

### Optional wake filter on Box V2 FULL

Add `wake_filter` to the existing `firmware_features` list alongside `voice`
and `wake_word`, then rebuild. Keep your other selected features. The filter
uses both physical microphones and the speaker reference for Micro Wake Word.
The P4 FULL portrait and landscape packages accept the same optional
feature experimentally. Use the existing P4 feature list and add only
`wake_filter`. Calibrate on that device. Never copy a Box V2 calibration
to a P4.
Choose the input for Assist and calls separately.

| `audio_processor` | `mic_mix` | Assist and SIP calls |
| --- | --- | --- |
| `afe` | `average` | Mono AFE on the average of both microphones |
| `aec` | `average` | Standalone AEC on the average of both microphones |
| `aec` | `passthrough` | Standalone AEC on the first microphone |

The wake filter receives both microphone signals before averaging.
Without `wake_filter`, the extra wake listener,
calibration speaker input and controls are omitted. On AEC passthrough
the second microphone is then no longer needed.

**Calibration plays a test sound.** Place the device in its usual position
in a quiet room. Enable Wake Word, unmute the microphone and speaker, then
wait for calls, Assist, timers and playback to finish. On the panel, open
**Options > Voice Assistant > Wake filter calibration**, tap **Start** and keep quiet
until the status changes. The panel shows progress and offers **Cancel**.
In Home Assistant the same controls are **Calibrate wake filter (plays sound)**
and **Cancel wake filter calibration**. The **Wake filter calibration** sensor
shows progress and the final result. Playback requires an explicit start.

If you hear only the first test sound and see **Clipping**, an input reached
its limit. Lower **Master Volume** and press **Start** again. The test sounds
use a separate mixer input, so turning down the media player alone may leave
them just as loud. Wait for both sounds and **Calibrated**.

## Screen dimming and timeout

Open **Options > Power** on a display with the full Options page, or use
the device's configuration controls in Home Assistant. The panel and HA
share the same settings. The device remembers them after a restart.

| Action | Home Assistant settings | Example |
| --- | --- | --- |
| Dim the screen | **Screen brightness reduction** and **Screen dim delay** | Reduce by 30% after 30 seconds. A brightness of 80% becomes 56%. |
| Turn off the screen | **Screen timeout** | Turn off after 120 seconds of inactivity. |

On the display, drag either delay slider in 10-second steps. The first
five minutes use nearly half of the bar for easier selection. The label
previews the time while dragging. Release to save. **Never** disables the
timer. Existing exact values remain unchanged until edited.

Both timers count from the last interaction. Set either delay to **0** to
disable that action. Both start at zero. If the timeout comes first, the
screen goes straight to black. The reduction applies once to your chosen
brightness. For exact times, enter seconds in Home Assistant.

Automatic standby clears the whole screen to black, including the clock
and network indicators, pauses LVGL and turns off the backlight. The first
wake touch does not activate the control beneath it. Calls and Assist wake
an automatically blanked screen and keep it awake while active. Manually
turning off the backlight keeps it off until you wake it yourself.

The former **Battery saver** switch has been retired. On boards with an ADC,
the `battery_saver` build flag still includes the existing battery telemetry.
The screen timers work independently of the flag and of battery voltage.

## On-device Options

Tap a section to open it. Tap it again to close it, or tap a different
section to switch. Only the controls included in your build appear.

| Section | What you can do |
| --- | --- |
| **Audio** | Set the overall volume, adjust playback and microphone levels, mute the speaker or microphone and change audio processing. |
| **Voice Assistant** | Turn wake word detection and its sound on or off, or calibrate the wake filter. |
| **VoIP** | Set auto answer, the auto-answer sound, Do not disturb, caller images, outgoing video, camera quality and microphone gain for calls. |
| **SIP accounts** | [Check registrations and choose the outgoing line](../docs/ESP_REGISTRATION.md#check-each-line-on-the-screen). The phone can receive calls on one line while another is offline. |
| **Sendspin** | Read the pairing code and confirm or cancel pairing. |
| **Power** | Set the dimming percentage and the two independent idle times. |

On Spotpear Ball V2 and Waveshare Box V2 **FULL**, swipe up through **Assist**,
**Contacts** and **Dialer** to reach **Options**. Swipe down to go back.
The phone skips any views missing from your build. A display-only build
opens directly in **Options**.

On these boards with the **VoIP-only** firmware, swipe down from **Contacts**
or up from **Dialer** to reach **Options**. On a P4 FULL display, swipe up
from the main screen. Scroll to the top of **Options** and swipe down on
the title to return. The standalone P4 phone also has a **Back** button.

The Waveshare S3 and Spotpear Ball V2 packages use a 100 kHz I2C bus for codec controls.
The WS3 Box V2 shares this bus with its touch controller and GPIO expander.
Spotpear has a separate touchscreen bus. P4 keeps its 400 kHz bus. These settings
leave the I2S sample rate and microphone processing unchanged.

**Master volume** affects the whole speaker, including calls.
**Playback volume** affects music and announcements. Under **Audio**, the
**Processing** controls depend on your firmware. You can switch **AEC Mode** during a VoIP call. The microphone may go
briefly quiet while processing restarts. Wait for the selector to show the
applied mode before changing it again. Finish any active Assist request first.

Maintained FULL AEC/AFE profiles start in **SR HIGH** (`sr_high_perf`) and offer
**SR LOW** (`sr_low_cost`). FD modes remain available in the separate VoIP-only
profiles. These processing choices do not replace board-specific microphone
and reference calibration; keep saved gains unless a level measurement calls
for a change. See the [Box V2 controls](../docs/WAVESHARE_V2_PROCESSING.md#physical-buttons)
for the distinction between its programmable button and hardware RESET.

### Audible feedback

On a device with a mixer, open the device's **Configuration** in Home Assistant
or **Options** on a FULL display. Both switches start off and remember your choice.

* **Voice Assistant > Wake word sound** plays a soft 60 ms tone when a wake word starts
  Assist. Keep speaking naturally. You do not need to wait for the sound.
  AEC is recommended so the microphone picks up less of the tone. Starting
  Assist with a button or silencing a timer with Stop stays quiet.
* **VoIP > Auto-answer sound** adds a second note when the phone automatically
  answers a call with an outgoing microphone path. The call connects immediately.
  Manual answers, outgoing calls and listen-only pages stay quiet. Muting the
  speaker silences both cues. If you need to approve every call before anyone
  can hear the room, leave auto answer off.

The tones play locally through the mixer. A device with the wake filter shares
its calibration input. Cues are suppressed during calibration. Direct output
profiles without a mixer omit these controls.

Configure extensions and groups in Home Assistant. The panel follows the
same switches and levels. Opening a section keeps your saved preferences.
Removing `voip` from the firmware also removes **VoIP** and **SIP accounts**.

## Work through a FULL profile

The examples below use the headless
[Waveshare S3 FULL AFE YAML](../yamls/full-experience/single-bus/waveshare-s3-full-afe.yaml).
Keep its board package and other substitutions. Each snippet is a **replacement
for the existing `firmware_features` value**, not another file to include or a
second `substitutions:` block to append. Rebuild and upload after making a choice.

### 1. Remove one optional feature

You use ordinary HTTP music and Assist, but do not use a Sendspin server:

```yaml
firmware_features: [voice, wake_word, voip, directory, mwi, music, timers, status_led, diagnostics]
```

Only `sendspin` was removed. HTTP music, announcements, calls and the status ring
remain. Check that ordinary playback and a voice reply still work; Sendspin is
no longer instantiated. There is no separate player or callback to delete.

### 2. Build a voice satellite

For a device dedicated to Assist, start with:

```yaml
firmware_features: [voice, wake_word, status_led, diagnostics]
```

The device keeps microphone processing, wake word and spoken replies. It has no
SIP phone or ordinary music input. Configure its Assist pipeline in Home
Assistant, invoke the assistant and let its reply finish. The status indication
should return to idle and wake-word detection should be ready again.

Add `timers` if you also want the shared voice-timer alarm handling. If you want
a telephone instead, `[voip, status_led, diagnostics]` selects that application;
the separate VoIP-only board profile is the dedicated starting point when you
do not need the FULL runtime. Neither selection changes AFE into lightweight AEC.

### 3. Add telephone calls to the satellite

```yaml
firmware_features: [voice, wake_word, voip, directory, mwi, status_led, diagnostics]
```

The package now includes the SIP endpoint, call controls, ringtone handling
and the selected directory and voicemail notification services.
With the device connected to HA, call it from another phone, answer, hang up and
try Assist again. Then originate a call from the ESP. A normal shared phonebook
comes from VoIP Stack; [a conventional PBX](../docs/CLASSIC_PBX.md) needs its own
addressing configuration.

### 4. Add music, timers and supported presentation

```yaml
firmware_features: [voice, wake_word, voip, directory, mwi, music, sendspin, timers, status_led, diagnostics]
```

This restores the headless profile's full selection. Music and announcements use
one player with separate pipelines; call audio has its own input to the shared
speaker mixer. Start music quietly, make and end a call, then try a voice reply.
Check the return to the remaining activity, not just the first successful start.
Sendspin also needs a compatible server; including the feature does not create one.

On a display board, begin with **that board's** YAML and keep its `display` entry.
Adding `display` to this headless Waveshare example does not add screen hardware.
Video also needs a configured camera source or receive display. P4 videophones
select JPEG or H.264. Supported S3 FULL displays can receive JPEG through their
board package when `display` and `voip` are selected; camera transmission is a
separate path. A feature name alone does not add missing hardware. Keep the selected board's flash and OTA limits in mind.

### 5. Customize one setting

First use the board's public substitutions. For example, with `status_led`
selected on the Waveshare profile, add this to the existing substitutions:

```yaml
status_led_name: Desk status light
```

The device still uses the same light and runtime renderer; only its displayed
name changes. The shared LED package supplies the default when you omit this
override. For settings without a public substitution, use normal ESPHome merging
or `!extend` with the existing component ID. Do not copy the whole light, player
or call controller just to change one field.

### 6. Follow a feature to its implementation

When changing behavior or adding hardware, follow the actual includes. For this
example:

1. [The board YAML](../yamls/full-experience/single-bus/waveshare-s3-full-afe.yaml)
   holds your feature list, identity, GPIO substitutions and source references.
2. [The device composition](devices/waveshare-s3-full-afe.yaml) selects the
   [physical board](board/waveshare_s3_audio.yaml) and
   [AFE audio backend](audio/profiles/waveshare_s3_afe.yaml). It binds consumers to
   the board's microphone and speaker inputs.
3. [The application composition](profiles/application.yaml) includes the selected
   features and their shared player/mixer dependencies.
4. [The voice feature](features/voice/main.yaml), for example, includes its
   operation-specific callbacks and controls. The
   [shared runtime](features/shared/runtime.yaml) coordinates overlapping
   activities; the audio and SIP components continue to own their streams/calls.

Use the same path for another board through the [catalog](DEVICE_CATALOG.md).
Only custom hardware needs a new board/audio binding. Custom priorities belong
in the [Runtime Controller guide](https://github.com/n-IA-hane/esphome-runtime-controller#four-terms-used-in-the-yaml);
changing a feature list does not require writing reducer rules.

### How the list becomes a configuration

This uses native ESPHome substitutions, conditional expressions and package
merging. There is no runtime feature dispatcher. For example, the application
composition contains these declarations:

```yaml
substitutions:
  _fw_music: ${ 'music' in firmware_features }
  _fw_sendspin: ${ _fw_music and 'sendspin' in firmware_features }
  _fw_music_package: !include ../features/music/main.yaml
  _fw_sendspin_package: !include ../features/sendspin/main.yaml

packages:
  music: ${ _fw_music_package if _fw_music else {} }
  sendspin: ${ _fw_sendspin_package if _fw_sendspin else {} }
```

These are excerpts from `profiles/application.yaml`; their include paths are
relative to that file. They explain the implementation, not an extra block to
paste into a board YAML. A selected package contributes its configuration;
an unselected one contributes the empty mapping `{}`. ESPHome then validates
the composed configuration and generates the C++ for it.

The music module creates its HTTP source and uses `!extend speaker_media_player`
to add a music pipeline to the shared player. The player may remain after music
is removed because Assist replies still use its announcement pipeline. Similarly,
two or more playback consumers select a mixer, while a single consumer uses the
direct resampler. Shared hardware and the chosen processor remain where needed;
removing one feature does not promise that every related library disappears.

## What each selection includes

| Feature | Included together | Dependency or boundary |
| --- | --- | --- |
| `voice` | Voice Assistant binding, response playback, stop/start coordination and voice controls | The board supplies its microphone and speaker |
| `wake_word` | MWW models, startup/mute handling and detector controls | Requires `voice` |
| `wake_filter` | Dedicated wake-word microphone and audible calibration | Box V2 FULL dual AFE or standalone AEC with `voice` and `wake_word` |
| `voip` | SIP binding, call controls, phone settings, media input, call callbacks and phone UI attachments | Preserves the selected audio directions and codec |
| `music` | HTTP music source, player input and playback coordination | Shares the physical speaker |
| `sendspin` | Sendspin source and its player binding, plus artwork where the display supports it | Requires `music`; the native ESPHome client owns its protocol |
| `timers` | Voice timer callbacks, alarm source, stop handling and timer UI | Requires `voice` |
| `display` | The board's display/touch/backlight and presentation | Only on profiles with a screen; common idle artwork may also serve music/clock views |
| `status_led` | The actual status light and projection | Only on boards with that hardware; BOX-3's legacy indication uses its display backlight |
| `diagnostics` | Native ESPHome diagnostic entities | Optional, independent of detailed debug logging |
| `sensor_dock` | BOX-3 dock bus and sensors | BOX-3 profiles only, independent of its screen |
| `directory` | Standard LDAP contacts using the managed HA account | Requires `voip`; independent of live SIP state |
| `caller_images` | [Show the caller's linked person picture](../docs/ESP_REGISTRATION.md#show-a-caller-photo-on-an-esp-screen) from the incoming SIP call | Requires `voip` and `display` on an LVGL phone screen. Works without a directory. |
| `contact_photos` | Add [LDAP contact photos](../docs/ESP_REGISTRATION.md#show-a-caller-photo-on-an-esp-screen) to the call background | Optional with `voip`, `directory` and `display` on an LVGL phone screen. |
| `blf` | Busy lamps/presence and eligible-contact pickup | Requires `voip`; uses the configured SIP account |
| `mwi` | Per-account voicemail message counts and mailbox-call metadata | Requires `voip`; not a message catalog or recording transport |
| `video` | Configured camera and selected video codec | Requires `voip`; P4 receive profiles also require `display`. Supported S3 FULL receive display follows `display` + `voip` independently of a camera. |

Choose either image source or both. With both, the incoming SIP picture
takes priority. **Receive caller images** in **Options > VoIP** and on the
ESPHome device in Home Assistant controls the selected sources. It starts
on and remembers your choice. Without a selected source or an LVGL call
screen the firmware omits the image downloader and its switch.

Maintained profiles without a screen leave `blf` out of their default feature
list: they do not subscribe to other contacts' busy-lamp states. The PBX still
publishes each phone's own call state to other phones. Directory lookup and
voicemail notifications remain independent features. Custom hardware can opt
into `blf` when it has a use for those notifications.

If a dependency is absent, its dependent feature is not instantiated. For example,
`sendspin` without `music`, or `wake_word` without `voice`, contributes no consumer.
Validation prints the requested features and an explicit warning for each such
selection, for example `Firmware feature 'sendspin' is disabled: requires music`.
Add the dependency or remove the unused entry. Unknown names such as `voiip` are
configuration errors, with the supported choices shown by ESPHome.

This check is a Python schema used while ESPHome validates the YAML. It creates no
firmware component, task, entity or runtime state and never enables missing
dependencies. The native package expressions remain responsible for composition.
Use the documented names; the list is not a mechanism for loading arbitrary
component names. Hardware capabilities still come from the chosen board profile.

Announcement playback is a shared dependency of voice, timers and configured
ringtones. Removing music does not remove voice replies. One physical speaker
and one player are created when needed. Two or more playback consumers share the
mixer; a single consumer uses a direct resampler instead of a dummy mixer input.
The original mixer input order, formats, buffers and device IDs are preserved.

FULL profiles use Runtime Controller for competing voice, music, call and timer
activity. Standalone telephone profiles keep their existing direct call callbacks
and do not add a controller merely to operate one phone. Both use the same SIP
component, audio backends and appropriate shared lifecycle helpers.

Maintained FULL video policies pause the recognizer during negotiated video
without changing the saved Wake Word preference. Normal ready conditions decide
whether it resumes afterward. See the [video roles and limits](../docs/SIP_VIDEO.md).

## Find the implementation

The [device catalog](DEVICE_CATALOG.md) maps every supplied YAML to its entrypoint.
The public entrypoint is `devices/<profile>.yaml`. Its includes show the complete
composition, with these boundaries:

| Directory | Responsibility |
| --- | --- |
| `devices/` | Select a board, an audio backend, consumer parameters and application features |
| `board/` | Pins, buses, codec wiring, networking and optional physical display/dock |
| `audio/profiles/` | Physical capture/output and the AEC, AFE or native audio configuration |
| `profiles/application.yaml` | Resolve the FULL feature selection and shared dependencies |
| `features/voice/`, `wake_word/`, `voip/`, `music/`, `sendspin/`, `timers/` | Complete feature wiring, consumer policies and operation-specific adapters |
| `features/presentation/` | Display/LED projection, shared round content and geometry-specific layouts |
| `features/shared/` | Shared playback, mute, startup and one ordered OTA lifecycle |
| Existing `audio/`, `runtime/`, `lvgl/`, `voip/` and similar directories | Internal primitives and compatibility entrypoints |
| `debug/` | Opt-in development diagnostics, not production prerequisites |

For a new board, copy the closest **device composition**, then adapt its board and
audio binding. Do not copy the reducer, SIP state machine or all feature bodies.
Screen geometry remains with its layout; common round text/animation behavior is
shared. JPEG and H.264 remain separate P4 selections.

The first-generation experimental Waveshare 1.85C FULL file keeps its historical
`full-afe` filename, but its original implementation uses standalone `esp_aec`.
The package is named `waveshare-s3-box-v1-aec.yaml` to make that fact explicit.
Its custom factory-only partition CSV is still required beside the device YAML;
this migration does not silently change its flash layout or add dual-slot OTA.

## Extend and override

Use ordinary ESPHome package merging, `!extend` and `!remove`. Consumer bindings are kept with the device rather than spread across tiny files.
Keep public scalar
substitutions in the device YAML, for example `voip_transport`, the SIP/RTP ports,
processor mode choices and existing buffer settings. Supplied defaults inherit
those overrides; they do not shadow them or append duplicate mode choices.

Hardware IDs such as the board microphone and `hw_speaker` are defined once.
Features extend their selected inputs and controls. Omitting a root component
block is not removal: included packages can still contribute that block. Use the
feature list to remove a complete feature.

One restartable script owns OTA entry and recovery. It stops selected sources in
order, stops the speaker adapter before suspending its Audio Stack hardware,
and shows update progress on LVGL displays before the asynchronous audio-idle
wait. The screen reports the received percentage and reaches 100% after
verification. An interrupted update restores the previous screen and backlight.
The firmware already running on the panel draws this screen, so it first
appears on the next network update after installation. Recovery cancels
pending actions from an earlier phase, including after an interrupted update.
Audio Stack owns deferred hardware teardown and its restart barrier; a YAML wait
is not presented as a barrier inside ESPHome's blocking OTA network transfer. Music and announcements
are separate player pipelines and are stopped separately. Abort/error restores
available infrastructure and wake-word readiness; it does not originate a call
or restart an old music URL.

## Existing include paths

Existing leaf includes remain available for custom configurations. They are
internal building blocks with prerequisites, not another recommended menu of
public features. Do not combine a new device package with an old FULL preset.

| Existing path | Current role |
| --- | --- |
| `presets/full_voice_voip_runtime.yaml` | Legacy full callback bundle; keep its documented prerequisites |
| `presets/voice_runtime.yaml` | Portable legacy voice binding; no sibling checkout is required |
| `runtime/lvgl_ui_projection.yaml` | Compatibility facade for shared phase and call lifecycle projection |
| `lvgl/lvgl_settings_p4_unified_boot.yaml` | Facade for the canonical P4 settings projection |
| `voip/waveshare_p4_touch_videophone_base.yaml` | Legacy P4 telephone base; its caller still selects the video codec |
| Runtime Controller's `packages/runtime_controller/*.yaml` | Compatibility adapters to the canonical application bindings here |
| Retired `voip/ha_phone.yaml`, `ha_integration.yaml`, `ha_actions.yaml` and related paths | Continue to reject obsolete duplicate HA surfaces |

Runtime Controller's `features` setting selects **rules inside the coordinator**.
It is different from `firmware_features`, which composes the firmware's actual
components, controls and presentation. Ordinary device users only need the latter.

## Source identity and validation

Keep package, component and asset references on the intended coordinated revision.
A local development checkout can use `scripts/yaml_paths.sh`; inspect its help and
review the diff before publication. Do not publish machine-local paths. The CI
records component SHAs with `scripts/coordinated_sources.py`, and can replay a
previous manifest through the workflow's `component_manifest` input.

The native matrix in `tests/test_package_composition.py` loads and validates the
real packages, removes features and generates C++ for representative combinations.
It also resolves compatibility entrypoints in an isolated cache layout. The media
contract tests inspect the composed result, not just the shortened device file.
Builds and physical audio tests remain separate requirements.

The helper does not rewrite every renderer, screenshot or IDF source override.
Use the complete
[source selection](../docs/DEPLOYMENT_GUIDE.md#esphome-external-components)
and review all applicable substitutions after switching sources.

## Pair Sendspin with Music Assistant

Use the ESPHome builder for your recipe channel and Music Assistant **2.10.7 or newer**. Select
both `music` and `sendspin` in `firmware_features`, compile, and upload. The native
ESPHome client handles discovery, encryption and pairing; no separate custom
player or Sendspin clock is installed.

1. Open Music Assistant's player settings and select **Setup** for the speaker.
2. Choose dynamic PIN pairing. If the flow requests confirmation, use the
   Sendspin pairing section in the device's **Options**, or press **Sendspin
   Confirm Pairing** on the ESP device in Home Assistant.
3. Read the temporary code in Options or **Sendspin Pairing Code** in Home
   Assistant and enter it in Music Assistant. It clears after the attempt.
   The cancel button in Options or **Sendspin Cancel Pairing** in Home
   Assistant cancels the pending request.
4. Play a track, stop it, then try a second track. A normal restart preserves
   pairing; it is not repeated for every playback.

The firmware preserves ESPHome's default unpaired-access policy. Music
Assistant also offers an explicit unpaired setup option; use PIN pairing when
associating your own server. To permit only paired servers, add this override:

```yaml
sendspin:
  unpaired_access: false
```

Keep TCP port 8928 and mDNS discovery reachable between the server and speaker.
If the speaker is absent, check network reachability before changing audio
settings. If Setup is missing after an upgrade, refresh Music Assistant and
check its server version. These controls are included only when Sendspin is
selected, including on boards without a display. Keep pairing codes and
credentials out of screenshots and issue logs.
