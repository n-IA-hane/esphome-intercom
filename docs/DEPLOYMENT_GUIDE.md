# Deployment guide

This guide covers installation, firmware selection and network settings.
`transport: udp` or `transport: tcp` selects SIP signaling transport; RTP audio
and video use UDP in both cases.

VoIP Stack requires Home Assistant 2026.11.1 or newer and
the firmware requires ESPHome 2026.12.0 or newer with ESP-IDF 6.1.1. See
[stabilization](STABILIZATION.md). The earlier 2026.11.0 release retains its Home Assistant
2026.7 and ESPHome 2026.10 requirements. HA and ESP firmware do not need matching version
numbers: a HACS update and a device firmware update are separate operations.
Rebuild an ESP when adopting firmware-side changes. Keep the selected release's
YAML, packages and component revisions coordinated; a documentation or HACS
update alone does not change the running firmware. Download the stable profile
for your board from `main`. Its package and component URLs already select
the tested releases. Each component keeps its own version until it changes.
The [development channel](#development-preview-firmware) follows ongoing work.

## Choose what to install

| What you want | What to install |
| --- | --- |
| Calls between dashboards or standard SIP phones | The VoIP Stack HA integration and a card for each browser phone. No ESP is needed. |
| A physical ESP phone connected to HA | The integration plus the maintained VoIP-only firmware for that board. |
| An ESP with calls, wake word, Assist and media | The integration plus that board's Full profile. Check flash and PSRAM requirements. |
| An ESP phone for an existing PBX | Its VoIP firmware and either a static peer or a manually configured registered account. See [classic PBX setup](CLASSIC_PBX.md) and [registered ESP lines](ESP_REGISTRATION.md). |

For the first HA call, follow the [visual user guide](USER_GUIDE.md). The YAML,
network and firmware details below are for the parts you actually install.

For firmware, follow [the board setup steps](../yamls/README.md#how-to-use), then
the [progressive package examples](../packages/README.md#work-through-a-full-profile):
remove one optional feature, choose voice/calls/music, then customize settings or
board wiring. Existing installations should read the
[new device-package migration](BREAKING_CHANGES.md#development-firmware-new-device-packages)
before reusing an old YAML.

## YAML tree

```text
yamls/
|-- voip-only/          SIP phone + audio stack, no wake word or VA
|-- full-experience/    SIP phone + audio stack + MWW/Voice Assistant/media
`-- experimental/       bring-up/reference profiles
```

Choose the maintained YAML closest to the hardware and edit identity, pins and
network settings. Do not start from historical `*-tcp`, `*-udp` or
`*-sip` filenames; transport is now inside the `voip_stack` declaration.

## Network

SIP signaling listens on `sip_port` and may use UDP or TCP. RTP media uses
the UDP ports negotiated for each call. On HA, `rtp_port` is the base of its
media-port allocation, not a promise that every call uses one fixed port.

![SIP TCP or UDP signaling with RTP media](images/tcp-udp-choice.png)

Use routable SIP destinations. Current managed ESP profiles receive their
account configuration through the existing private ESPHome API and shared
contacts through LDAP. `sensor.voip_phonebook` remains a public HA projection;
it is not a credential-delivery channel. For HA Container/Docker/LXC, host networking or an
explicit advertised host remains the simplest deployment because SIP/RTP use
inbound UDP/TCP sockets.

## ESP devices

Choose SIP signaling transport per device. SIP is implicit; `transport` selects
only whether signaling uses UDP or TCP:

```yaml
voip_stack:
  transport: udp
```

or:

```yaml
voip_stack:
  transport: tcp
```

Use `static_contacts` for a small fixed ESP-local dial plan. For HA-managed
phones, the current device packages select native enrollment and optional
`directory`, `blf` and `mwi` services. LDAP supplies contacts; SIP subscriptions
supply live status and message counts. Rebuild and upload matching ESP firmware
and update maintained HA packages together; the native JSON roster push and
its subscription package have been removed. Enable `custom_services: true` in the
existing `api:` block; do not add the retired phonebook subscription package. See the
[ESP phone migration](ESP_ENTITY_SURFACE.md#migrating-an-existing-phone).

When using Audio Stack, declare a single `esp_audio_stack` instance. Its
microphone, speaker and controls find it automatically, so the maintained YAMLs
omit `esp_audio_stack_id`. Shared-bus and split-bus modes are both managed by
that one instance. The stack declaration, actions and idle condition can omit
IDs too. Add a stack `id` only if your custom lambdas or named references need it.

Supported audio shapes:

- full duplex: microphone plus speaker;
- mic only: sends audio but ignores remote playback;
- speaker only: plays remote audio but sends no mic RTP;

These are first-class SIP endpoint shapes. They are not compatibility modes.
An endpoint must provide at least one real audio direction; a signaling-only
device is not a VoIP phone and is rejected.

### Stop a ringing timer by voice

On profiles with both `wake_word` and `timers`, set
`firmware_timer_stop_word: true` under `substitutions:` and rebuild to enable
this experimental control. Say **Stop** in English while the device's timer alarm
is ringing. Micro Wake Word must be enabled and the microphone unmuted. The
usual wake word still starts Assist, and stopping a timer preserves active calls.

All profiles leave this control off by default. On a held-out set of recordings
from 116 speakers in Speech Commands v0.02, the shipped Stop settings detected
44 of 50 Stop recordings and triggered on 1 of 225 other words. You may need
to repeat Stop or use the device's timer control.
Recognition while an actual alarm is playing still requires a device test.
[Speech Commands dataset](https://www.tensorflow.org/datasets/catalog/speech_commands)

Enabling Stop adds 45,744 bytes of model data to the firmware. Its manifest
requests a 21,000-byte inference buffer. ESPHome determines the actual allocation
when it loads the model. Check the image against your OTA slot, especially on
the 4 MB Generic S3 Full Lite. [Stop model and training details](https://github.com/OHF-Voice/micro-wake-word/releases/tag/stop)

### Generic S3 Full and Full Lite

Both single-bus profiles combine software AEC, Voice Assistant, wake word, VoIP,
HTTP playback, TTS and timers. Choose according to flash size and needed features:

| Profile | Flash configuration | Sendspin | Build optimization |
|---|---|---|---|
| [Full AEC](../yamls/full-experience/single-bus/generic-s3-full-aec.yaml) | 8 MB | Included | Performance |
| [Full Lite AEC](../yamls/full-experience/single-bus/generic-s3-full-lite-aec.yaml) | 4 MB | Omitted from `firmware_features` | Size |

**Full Lite is experimental and still requires PSRAM.** The current profile
uses the companion [dual-OTA partition CSV](../yamls/full-experience/single-bus/partitions_4mb_lite_dual_ota.csv):
two `0x1e0000`-byte application slots (1,966,080 bytes each) and 192 KiB NVS.
Keep that file beside the YAML. Check the actual compiled image against the
selected slot; adding Sendspin or other features may exceed it. Historical
image sizes do not establish current free space.

Adapt GPIOs, flash size and PSRAM settings to your actual board. If moving to a
different partition layout, use a complete serial flash for this migration;
an ordinary OTA application upload is not a partition-layout migration. The
stock-to-Lite migration resets stored preferences, so preserve your device
configuration and calibration values first.

Testing on the Generic reference board exposed CPU contention between AEC and
VoIP processing. The updated VoIP-only profiles and the single-bus Full/Full Lite
profiles place microphone capture and AEC on core 1, with VoIP tasks on core 0.
The VoIP-only profiles also use AEC `filter_length: 4` instead of `8`.
Rebuilding from a current example applies these changes to copied configurations.

#### Wi-Fi transmit power

The single-bus Full and Lite examples use:

```yaml
wifi:
  # Merge into your existing Wi-Fi block.
  output_power: 15dB
```

This limits the ESP's transmit power. It does not increase its receive
sensitivity. Treat 15 as a starting point for your installation.

- If the AP is distant or coverage is insufficient, comment out `output_power`,
  rebuild and upload. With the standard ESP-IDF settings this restores the
  default maximum of 20 dBm; actual transmit power also depends on data rate,
  radio and regulatory limits.
- If UDP `sendto` reports `ENOMEM`, especially near the AP, compare lower values
  such as `8.5dB` using real calls and media playback. Check both packet loss and
  usable range. Excessively low power can make coverage worse.
- `ENOMEM` can mean that network transmit buffers are exhausted. It does not
  by itself prove that the firmware has run out of all RAM, or that transmit
  power is the cause. If changing power does not help, collect the diagnostic
  output and investigate the connection and resource use.

### Selecting runtime features

For maintained devices, edit the existing `firmware_features` list in the board
YAML. Its device package supplies the matching consumers, controls, callbacks
and presentation. A screenless profile does not need LVGL. The
[package guide](../packages/README.md) explains dependencies and practical examples.

The controller's separate `features` setting selects internal coordination rules;
it does not create audio hardware or remove firmware applications on its own.
Only a custom controller or a legacy composition needs manual adapter selection.
See the [runtime package guide](https://github.com/n-IA-hane/esphome-runtime-controller/blob/main/MIGRATION.md#choose-packages)
for those adapters' required IDs and helpers. Do not add the old full preset to
a new device package that already owns the runtime bindings.

### FULL display examples

These images show existing assistant artwork, audio controls and call feedback.
The available pages follow the selected board and firmware features.

<table>
  <tr>
    <td align="center"><img src="images/assistant-speaking.jpg" width="220" alt="Assistant response on an ESP display"/><br/><b>Assistant response</b></td>
    <td align="center"><img src="images/lvgl-audio-volume.jpg" width="220" alt="On-device audio controls"/><br/><b>Audio controls</b></td>
    <td align="center"><img src="images/lvgl-hangup-reason.jpg" width="220" alt="Call result on an ESP display"/><br/><b>Call feedback</b></td>
  </tr>
  <tr>
    <td align="center"><img src="images/assistant-happy.jpg" width="220" alt="Positive assistant mood artwork"/><br/><b>Positive mood</b></td>
    <td align="center"><img src="images/assistant-neutral.jpg" width="220" alt="Neutral assistant mood artwork"/><br/><b>Neutral mood</b></td>
    <td align="center"><img src="images/assistant-angry.jpg" width="220" alt="Negative assistant mood artwork"/><br/><b>Negative mood</b></td>
  </tr>
</table>

## Home Assistant

### Install the integration

1. In **Settings > Marketplace**, search for **VoIP Stack** and select **Install**.
2. Restart Home Assistant.
3. Open **Settings → Devices & services → Add integration**.
4. Select **VoIP Stack** and complete the config flow.

To install or refresh a prerelease, follow the
[Marketplace prerelease walkthrough](INSTALL_PRERELEASE.md).
Restart HA after updating and reload the frontend. The stable release
includes shared SIP accounts, the Dashboard, optional call popups, queues,
paging, desk-phone provisioning and updated ESP services.
Use matching [firmware sources](#esphome-external-components) when rebuilding
an ESP. The integration and ESP firmware update separately.

<table>
  <tr>
    <td><img src="images/hacs-download-voip-stack.png" alt="Download VoIP Stack in HACS on Home Assistant versions before 2026.11"/></td>
    <td><img src="images/voip-stack-add-integration.png" alt="Add the VoIP Stack integration"/></td>
    <td><img src="images/voip-stack-config-flow.png" alt="Configure SIP and RTP"/></td>
  </tr>
</table>

_SIP/RTP settings are separate from the native account and physical-phone
editors described in [accounts and clients](ACCOUNTS_AND_CLIENTS.md) and
[managed phones](PHONE_PROVISIONING.md)._

HACS registers the bundled Lovelace card automatically. A normal LAN can keep
SIP `5060` and RTP base `40000`.

For a manual source checkout, copy the component directory:

```bash
cp -r custom_components/voip_stack /config/custom_components/
```

The release asset `voip_stack.zip` is a flat HACS integration archive. Extract
it into `/config/custom_components/voip_stack/` and verify that
`manifest.json` is directly inside that directory before restarting HA.

Configure `voip_stack` with reachable SIP/RTP ports. HA provides the local
SIP accounts, browser media adapters and router/B2BUA. There is no separate "HA PBX" mode.

If HA is behind NAT, VPN, LXC, Docker, or multiple subnets, set the integration
advertise host so ESPs and softphones see a reachable SIP Contact/SDP address.

Use `ha_bridge` for routed or logical calls that should pass through HA.

Enable the local registrar if standard SIP endpoints should register to HA. Create
an account in the native SIP account editor or with `voip_stack.create_account`.
Register the physical client with that account's credentials. The same account
can also be selected by an HA card; a separate account per client is optional.

Enable **Include voice assistant** only when a native HA Assist pipeline should
be callable. Choose HA's preferred pipeline or a specific one and assign an
explicit extension. The assistant becomes a normal phonebook destination and
uses that pipeline's existing STT, conversation agent and TTS configuration;
no second SIP listener or separate Assist satellite is deployed.

### Add and bind a browser phone

Create or select a SIP account, then choose its account Device in the card
editor. An HA card uses HA authentication and WebSocket media; it does not SIP
REGISTER. Its saved association selects the account when that HA page is open;
it does not keep a closed browser online. The account is online while a valid
SIP registration or live associated HA page exists. Otherwise its unavailable
rule applies. The account's native HA entities expose the same preferences and
policies.

<table>
  <tr>
    <td><img src="images/card-selection.png" alt="Select the VoIP Stack card"/></td>
    <td><img src="images/card-configuration.png" alt="Bind the card to a phone Device"/></td>
  </tr>
  <tr>
    <td><img src="images/phone-cards/softphone-idle.png" alt="SIP account card"/></td>
    <td><img src="images/phone-cards/softphone-options.png" alt="Browser client options"/></td>
  </tr>
</table>

### Add a managed desk phone

Enable the optional phone-provisioning feature only when needed. It downloads
the profile index and the selected model bundle separately from the integration.
With it off, ordinary SIP account edits perform no catalog download.

Adopt the phone through its discovery card or **Add physical phone**. Enter
its name, MAC address and model. You can assign the first SIP account now or
later. Open **Administration and preferences** for optional credentials and
language settings. The account editor's **Physical phones** list and the
phone's line editor show the same assignments.

In **Lines, favorites and keys**, drag existing programmable keys to reorder
their assignments across the managed positions. VoIP Stack assigns positions
to new keys automatically. Existing profiles stay pinned until explicitly
updated.
Automatic application additionally requires a qualified method, configured
private administrative credentials and idle guards. A prepared or downloaded
file does not prove device adoption. See [managed SIP phones](PHONE_PROVISIONING.md)
for current qualification, LDAP modes and delivery details.

### ESP mirror cards

An ESP mirror card binds to the existing physical ESPHome Device and controls
that endpoint's normal ESPHome entities.

![ESP mirror card](images/phone-cards/esp-mirror.png)

After updating the integration, restart HA. When the release includes card
changes, reload the dashboard. A page that still runs the previous card says
so in small red text at the bottom of the card while the phone is idle. If the
text stays after reloading, use
**Settings → Companion App → Troubleshooting → Reset frontend cache** in the
Android app or clear the browser frontend cache. Follow any version-specific
migration instructions linked from the release notes and
[`BREAKING_CHANGES.md`](BREAKING_CHANGES.md).

### ESPHome external components

The 2026.12.2 profiles use `v2026.12.2` for the device packages, VoIP Stack,
Audio Stack and Video Renderer. Runtime Controller, ESP Video Camera,
Screenshot and LVGL Media stay on `v2026.12.1`. Copy the complete YAML
for your board and keep your own device name, wiring and secrets. If you
already copied a profile with branch names, refresh the substitutions and
the `packages` block together. Do not assign one version to every repository.

For a custom lightweight AEC phone, use these released components.

```yaml
external_components:
  - source: github://n-IA-hane/esphome-voip-stack@v2026.12.2
    components: [voip_stack]
  - source: github://n-IA-hane/esphome-audio-stack@v2026.12.2
    components: [esp_audio_stack, esp_aec]
```

Use `esp_afe` instead of `esp_aec` only for a profile designed around the full
AFE pipeline. Reuse the device's normal persistent build output. Clean that
device's build only when migration instructions require it or an identified
stale generated state causes a failure; do not delete configuration, secrets
or preserved firmware evidence as routine cache maintenance.

Add the flashed node through the normal ESPHome integration:

![Add an ESPHome device](images/esphome-add-device.png)

For ESP32-P4 display targets, start from the maintained board profile and read
its C6 firmware/resource notes before changing LVGL or audio features.

![Native screen capture of the Waveshare P4 touch profile](images/p4-touch-overview.jpg)

### Development preview firmware

Download the maintained YAML for your exact board from the repository's `dev`
branch. These profiles select the matching `@dev` device package and preview
components, including Audio Stack and the optional renderer and screenshot
components. If you copied an earlier preview, check that
`audio_stack_components_source` selects
`github://n-IA-hane/esphome-audio-stack@dev`. Stable profiles use individual release tags.
Coordinated CI records each exact commit for reproducible builds. The Home
Assistant integration channel is independent.
Keep the selected board's wiring, secrets and feature list. Updating HACS does
not rebuild or upload ESP firmware.

For stable firmware, download the profile from `main` instead. Upstream
third-party dependencies keep their own supported refs.

For repository development, run `./scripts/yaml_paths.sh dev` before committing
and publishing to `dev`, or `./scripts/yaml_paths.sh main` before publishing to
`main`. Check the exact destination with
`./scripts/yaml_paths.sh check --expect remote --ref dev` (use `main` for a main
publication). Always run `./scripts/yaml_paths.sh local` after the push to
return the checkout to local development. Local paths stay uncommitted.

## Optional SIP trunks

Local-only installations need no trunk. Add a named line through **Add SIP
trunk** on the integration page when you want to connect a provider or another
PBX. Choose registration or static source-IP authorization as required by that
peer. Each line has independent credentials and incoming routing.

Choose a default outgoing line, then optionally override it in phone settings
or a call action. An unavailable selected line never silently switches to a
different provider. See [SIP trunks](SIP_TRUNK.md) for setup and examples.

Incoming calls follow DID rules and the named trunk's configured destination
without a universal digit-collection step. For a menu, create an Automation
contact such as `Welcome` and route the appropriate calls to it. Its ordinary
HA automation can speak a greeting, collect an extension with an optional
inter-digit timeout, then forward that same call. See the [complete menu recipe](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu)
and the [migration note for retired trunk menus](BREAKING_CHANGES.md#retired-trunk-extension-menu).

## Media

ESP firmware accepts the codecs compiled into the board profile. FULL/P4
profiles use PCM by default and can also include G.722. Maintained S3
VoIP-only profiles use Opus. See [ESP audio codecs](ESP_AUDIO_CODECS.md)
for supported combinations and a G.722 configuration example. Unsupported codecs or oversized formats
receive a SIP failure such as `488 Not Acceptable Here`.

HA can bridge and resample between supported formats. Trunk and browser client legs may
negotiate Opus, G.722, PCMA or PCMU when the HA runtime provides the required
codec in both directions; optional codecs are not advertised when unavailable.
HA negotiates G.722 with a compatible ESP or standard SIP phone when both
ends offer it. HA keeps the best negotiated quality per leg when
conversion is available. If a conversion cannot be built, HA terminates the
setup with `media_incompatible`.
