# Documentation

Start with the [user guide](USER_GUIDE.md) or go straight to a task.

| I want to | Start here |
| --- | --- |
| Make my first call | [Two browser phones](USER_GUIDE.md#your-first-call) |
| Connect a tablet, Android phone, ESP or desk phone | [Choose your phones](USER_GUIDE.md#choose-your-phones) |
| Share contacts or ring several rooms | [Directories](USER_GUIDE.md#contacts-and-directories) and [groups](USER_GUIDE.md#groups-and-queues) |
| Connect an outside line | [Trunks and calling permissions](USER_GUIDE.md#outside-lines) |
| Move a call or take a message | [During a call](USER_GUIDE.md#during-a-call) and [voicemail](USER_GUIDE.md#voicemail) |
| Build a menu or automate a phone | [Automation recipes](AUTOMATION_DIALPLAN.md) and [action index](USER_GUIDE.md#action-index) |
| Trace a problem | [Troubleshooting](troubleshooting.md) |

## Learn in stages

Follow the [first call](USER_GUIDE.md#your-first-call) before adding outside
lines. Use the detailed references below when you need more control.

## Release channels

Use the documentation for the version you installed. The development branch
may describe features that have yet to reach the stable release.

Choose the [release and installation path](../README.md#install) first.
Keep the ESP firmware's package and component sources coordinated with the
selected channel; updating HACS does not flash a device.

Historical release notes and migration entries describe their named versions.
Do not use an old release example as the current installation procedure.

For ESP firmware, use a separate progression: [choose and build your board](../yamls/README.md#how-to-use),
then [edit its feature selection](../packages/README.md#work-through-a-full-profile),
and only then explore the [board/audio/module map](../packages/README.md#find-the-implementation).
The [migration checklist](BREAKING_CHANGES.md#development-firmware-new-device-packages)
explains how to carry settings from an older YAML into the new device packages.

## Pick your path

| Need | Document |
|---|---|
| Set up call handling with practical examples | [Illustrated PBX walkthrough](PBX_WORKFLOWS.md) |
| Learn the complete everyday workflow | [User guide](USER_GUIDE.md) |
| Share contacts and see ringing, busy and available phones | [LDAP directory](PHONEBOOK_PROTOCOL.md) and [SIP busy lamps](USER_GUIDE.md#busy-lamps-on-sip-phones) |
| Sync an address book, import contacts and choose what phones show | [Contact sources](CONTACT_SOURCES.md) |
| Choose a compact card, operator Dashboard or call popup | [Card views](USER_GUIDE.md#choose-a-card-view) and [global popups](USER_GUIDE.md#receive-calls-over-other-home-assistant-views) |
| View interface illustrations and the Android screen recording | [Media examples](MEDIA_EXAMPLES.md) |
| Build greetings, keypad menus and call routing in the HA editor | [Automation as dialplan cookbook](AUTOMATION_DIALPLAN.md) |
| Find what each call trigger tells your automation | [Trigger data](AUTOMATION_DIALPLAN.md#use-the-data-a-trigger-passes-to-your-automation) and [trigger options](AUTOMATION_DIALPLAN.md#narrow-a-trigger-with-its-options) |
| Review the current release changes | [2027.1 changes](WHATS_NEW_2027_1_0_DEV.md) and [release history](../CHANGELOG.md) |
| Choose a board and maintained YAML | [Deployment guide](DEPLOYMENT_GUIDE.md) |
| Start simple and add ESP voice, calls, music or presentation | [Package walkthrough](../packages/README.md#work-through-a-full-profile) |
| Complete the shortest supported setup | [Quick start](../README.md#make-your-first-call) |
| Try a development build | [Install a prerelease](INSTALL_PRERELEASE.md) |
| Look up the name or keypad code of a function | [Function addresses](FEATURE_ADDRESSES.md) |
| Tune microphones, speaker and echo cancellation | [Audio tuning](AUDIO_TUNING.md) |
| Update an existing installation | [Breaking changes](BREAKING_CHANGES.md) |
| Connect ESP firmware to a classic PBX | [Registered accounts](ESP_REGISTRATION.md) or [static SIP peers](CLASSIC_PBX.md) |
| Configure ESP and HA options | [Configuration reference](reference.md) |
| Diagnose calls and media | [Testing and debug](TESTING_AND_DEBUG.md) |
| Resolve a specific failure | [Troubleshooting](troubleshooting.md) |

Published release notes and their artifacts are available in the
[GitHub releases](https://github.com/n-IA-hane/esphome-intercom/releases).
Use the changelog for version differences; the task guides describe how to use
the supported functions.

## Architecture and protocols

| Topic | Document |
|---|---|
| Component and lifecycle ownership | [Architecture](ARCHITECTURE.md) |
| Shared account identity, clients and document presence | [Accounts and clients](ACCOUNTS_AND_CLIENTS.md) |
| Canonical end-to-end paths | [Call flows](CALL_FLOWS.md) |
| SIP, SDP and RTP endpoint contract | [ESP VoIP profile](voip_profile.md) |
| Retired proprietary protocol boundary | [Intercom protocol](INTERCOM_PROTOCOL.md) |
| Standard LDAP directory, roster rows and contact types | [Phonebook protocol](PHONEBOOK_PROTOCOL.md) |
| Name, extension, group and trunk resolution | [Dial-plan resolver](DIALPLAN_RESOLVER.md) |
| ESP entities published to HA | [ESP entity surface](ESP_ENTITY_SURFACE.md) |

## Features

| Topic | Document |
|---|---|
| Home Assistant actions and side effects | [Services](SERVICES.md) |
| Persistent phone defaults and automation precedence | [Phone routing](PHONE_ROUTING.md) |
| Contextual routing recipes | [Automation cookbook](AUTOMATION_DIALPLAN.md) |
| Ring and conference groups | [Groups](GROUPS.md) |
| Native group devices, queues, operator state and metrics | [Groups and queues](GROUPS_AND_QUEUES.md) |
| Announcements and live one-way or two-way paging | [Paging](PAGING.md) |
| Called-number extraction and routing | [Incoming numbers](INBOUND_NUMBERS.md) |
| Desk-phone directory setup and TLS | [LDAP phones](LDAP_PHONES.md) |
| Managed handsets, lines, keys and delivery | [Phone provisioning](PHONE_PROVISIONING.md) |
| Discovery and application evidence by model | [Phone discovery matrix](PHONE_DISCOVERY_MATRIX.md) |
| Telephone Assist and scoped call tools | [Assist intents](ASSIST_INTENTS.md) |
| Schedules, on-call policy and door controls | [Office automations](OFFICE_AUTOMATIONS.md) |
| Dahua compatibility settings and limits | [Dahua phones](DAHUA.md) |
| Phone mailboxes, SIP message indicators and optional transcription | [Voicemail](VOICEMAIL.md) |
| Parking, retrieval and directed pickup | [Call parking](CALL_PARKING.md) |
| Blind transfer from the card and consultation transfer from a SIP handset | [Transfer a call](USER_GUIDE.md#forward-or-transfer-a-call) |
| Play an ordinary ESPHome announcement or PCM sound | [ESPHome sound actions](ESPHOME_SOUND_ACTIONS.md) |
| Record an established conversation | [Conversation recording](CALL_RECORDING.md) |
| Provider registration and external routing | [SIP trunk](SIP_TRUNK.md) |
| Browser, SIP, P4 and supported S3 JPEG video paths | [SIP video](SIP_VIDEO.md) |
| Register an ESP to HA or another PBX and select a line | [ESP accounts](ESP_REGISTRATION.md) |
| Capture an ESP display through the existing native action | [Screenshot setup](ESP_SCREENSHOT.md) |

## Media and implementation references

These contributor references describe the implemented contracts. Their software,
protocol and hardware evidence has the scope stated in each document.

| Topic | Document |
| --- | --- |
| Codec selection, capabilities and per-leg packet times | [Audio negotiation](AUDIO_NEGOTIATION.md) |
| Shared media offer/answer and update rules | [Media negotiation contract](MEDIA_NEGOTIATION_CONTRACT.md) |
| ESP per-codec audio configuration | [ESP audio codecs](ESP_AUDIO_CODECS.md) |
| Audio/video processing and conversion | [Media processing](MEDIA_PROCESSING.md) |
| Committed bridge payload ownership | [Bridge payload lifetime](BRIDGE_PAYLOAD_LIFETIME.md) |
| Call authority, preparation, parking and pickup | [Call control boundaries](CALL_CONTROL_CONSOLIDATION.md) |
| Conversations, permanent participants and consultation identity | [Call identity and ownership](CALL_IDENTITY_AND_OWNERSHIP.md) |
| Conference frame ports and mixer lifetime | [Conference PCM transport](CONFERENCE_PCM_CONSOLIDATION.md) |
| One outgoing operation and its accepted result | [Outgoing attempt completion](OUTBOUND_ATTEMPT_CONSOLIDATION.md) |
| Routing context and outcome ownership | [Routing and cause contracts](ROUTING_CONTEXT_AND_CAUSE_OWNERSHIP.md) |
| Terminal reasons, diagnostics and SIP status | [Terminal causes](TERMINAL_CAUSES.md) |
| Inherited ringing budgets and unlimited durations | [Ringing policy](RINGING_POLICY.md) |
| SIP subscription transport and lease recovery | [Notification recovery](NOTIFY_TRANSPORT_RECOVERY.md) |
| ESP incoming, outgoing and REFER deadlines | [Firmware call timeouts](FIRMWARE_CALL_TIMEOUTS.md) |
| Caller identity through a provider line | [Trunk caller identity](TRUNK_CALLER_IDENTITY.md) |
| P4 display, camera and media boundaries | [P4 hardware and media](P4_HARDWARE_AND_MEDIA.md) |
| BOX V2 microphone delivery and processors | [Waveshare V2 processing](WAVESHARE_V2_PROCESSING.md) |
| Independent PBX interoperability evidence | [Peer PBX qualification](PEER_PBX_QUALIFICATION.md) |
| FreeSWITCH registration and media recipes | [FreeSWITCH](FREESWITCH.md) |

## Release notes

See [what is new in 2027.1](WHATS_NEW_2027_1_0_DEV.md): linked contacts, mobile forwarding, direct dial blocks, team mailboxes and telephone assistants.

Read the [2027.1.0 release notes](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2027.1.0) for the latest changes. The table below keeps the earlier versions and their test results.

| Release | Notes |
| --- | --- |
| 2026.12.2 | [The Contacts panel, live speaker announcements and ESP caller photos](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.12.2) |
| 2026.12.1 | [Voicemail transcription, two-way paging and CardDAV](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.12.1) |
| 2026.12.0 | [December release](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.12.0) and [development history](WHATS_NEW_2026_12_0_DEV.md) |
| 2026.11 development | [November preview](WHATS_NEW_2026_11_0_DEV.md) |
| 2026.10 development | [October preview](WHATS_NEW_2026_10_0_DEV.md) |
| 2026.9.3 development | [September 9.3 preview](WHATS_NEW_2026_9_3_DEV.md) |
| 2026.9.2 | [9.2 release](WHATS_NEW_2026_9_2.md) and [development notes](WHATS_NEW_2026_9_2_DEV.md) |
| 2026.9.1 | [9.1 release](WHATS_NEW_2026_9_1.md) |
| 2026.9.0 | [9.0 release](WHATS_NEW_2026_9_0.md) |
| 2026.8.2 | [8.2 release](WHATS_NEW_2026_8_2.md) |
| 2026.8.1 | [8.1 release](WHATS_NEW_2026_8_1.md) |

## Qualification

[The test matrix](voip_test_matrix.md) separates deterministic protocol checks
from real ESP timing, browser media and hardware-in-the-loop evidence.
[Espressif components](ESPRESSIF_COMPONENTS.md) records component versions,
local modifications and licensing boundaries.

## Per-component docs

Each ESPHome component ships its own README with the full option list, YAML snippets and component-specific notes:

- [`voip_stack`](https://github.com/n-IA-hane/esphome-voip-stack), the ESP SIP
  phone component.
- [`esp_video_camera`](https://github.com/n-IA-hane/esphome-esp-video-camera),
  the maintained ESP32-P4 Espressif V4L2 camera surface used by the native camera
  entity and SIP video sources. Both release channels use this fork: stable
  profiles select `main`, and development profiles select `dev`.
- [`esp_jpeg_video_source`](https://github.com/n-IA-hane/esphome-voip-stack/tree/main/esphome/components/esp_jpeg_video_source),
  [`esp_h264_video_source`](https://github.com/n-IA-hane/esphome-voip-stack/tree/main/esphome/components/esp_h264_video_source)
  and [`p4_video_renderer`](https://github.com/n-IA-hane/esphome-video-renderer/tree/main/esphome/components/p4_video_renderer),
  the compile-gated P4 video sources and independent renderer. VoIP owns the
  transport adapter; rendering is reusable by other frame producers.
- [`esp_video_renderer`](https://github.com/n-IA-hane/esphome-video-renderer/tree/main),
  the standalone JPEG receive/display component used by supported S3
  profiles. A camera source and a receive display are separate capabilities.
- [`esp_screenshot`](https://github.com/n-IA-hane/esphome-screenshot/tree/main),
  native display snapshots for supported LVGL and P4 MIPI display backends.
- [`esp_audio_stack`](https://github.com/n-IA-hane/esphome-audio-stack/tree/main/esphome/components/esp_audio_stack), the
  coordinated full-duplex audio backend for shared codec buses, dual I2S
  MEMS/amp boards that need software reference handling, Espressif
  rate/layout conversion, AEC reference capture, PSRAM placement and
  post-processor mic output. On AEC/AFE profiles, its standard ESPHome
  microphone facade is the cleaned stream consumed by MWW, Voice Assistant and
  VoIP while media/TTS keeps playing through the speaker.
- Full-experience media now uses ESPHome's source-based `speaker_source` path:
  HA media, announcements, local files and optional Sendspin streams feed one
  media player before the mixer arbitrates with VoIP and Voice Assistant.
  The native ESPHome `speaker` base remains in use; the local legacy player
  fork has been removed. See the [migration instructions](BREAKING_CHANGES.md#development-firmware-retired-speaker-fork)
  for custom YAMLs that selected it explicitly.
- [`runtime_controller`](https://github.com/n-IA-hane/esphome-runtime-controller), a generic
  YAML-programmed reducer used by maintained full-experience profiles to derive
  LED, LVGL/display, audio ducking, ringtone and timer policies from one state
  snapshot. It is control-plane only and does not process audio samples.
- [`esp_aec`](https://github.com/n-IA-hane/esphome-audio-stack/tree/main/esphome/components/esp_aec), standalone ESP-SR echo cancellation.
- [`esp_afe`](https://github.com/n-IA-hane/esphome-audio-stack/tree/main/esphome/components/esp_afe), the full Espressif AFE pipeline (AEC + NS + VAD + AGC, optional dual-mic Speech Enhancement).
- [Playback diagnostics](playback_diagnostics.md), optional observation of the
  native announcement pipeline and hardware completion. Maintained firmware
  uses official ESPHome media and voice providers.
- `voip_simulator`, an internal test/simulation component used by the virtual
  device harness. It is not a production YAML component.

For an offline or browsable copy, [build the documentation site](DOCUMENTATION_SITE.md).


The [component compatibility reference](STABILIZATION.md) describes the recommended
builder, source selections and supported API behavior. Contributors can use the
[session collector APIs](FINAL_SESSION_HARNESS.md) to integrate device, media and
Dashboard observations into an existing test driver.

- [Account media processing](MEDIA_PROCESSING.md), native per-account TX/RX diagnostics and optional ESP presentation.
