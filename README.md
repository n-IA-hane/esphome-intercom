# VoIP Stack for Home Assistant and ESPHome

*Developed and maintained by n-IA-hane, with community contributions and support. [❤️ Sponsor the project](https://github.com/sponsors/n-IA-hane)*

**Your own phone system, running inside Home Assistant.** Someone presses the button at the gate, the kitchen tablet rings, you tap **Answer** and see who is there.

![VoIP Dashboard with incoming, active and held calls](docs/images/voip-dashboard-desktop.png)

_Dashboard demo with illustrative calls._

VoIP Stack is an independent, open-source SIP PBX. Give each room or person an extension and use it from dashboard cards, desk phones, SIP apps, video doorbells and [ESPHome phones you build yourself](#build-a-phone-with-esphome). Calls between your own phones need no provider.

**[Install](#install) · [First call](#make-your-first-call) · [What it does](#what-you-can-do) · [ESP phones](#build-a-phone-with-esphome) · [Hardware](#supported-hardware) · [Guides](#find-the-task-you-need) · [What's new](https://github.com/n-IA-hane/esphome-intercom/releases)**

<a id="installation"></a>
<a id="home-assistant-through-hacs"></a>

## Install

You need **Home Assistant 2026.11.1** or newer. ESP phones also need **ESPHome 2026.12.0** or newer.

1. Open **Settings > Marketplace** (formerly HACS), search for **VoIP Stack** and choose **Install**. Restart Home Assistant if prompted.
2. Go to **Settings > Devices & services > Add integration** and add **VoIP Stack**.

<a id="install-a-prerelease"></a>

The cards register automatically. For containers and manual installation, see the [deployment guide](docs/DEPLOYMENT_GUIDE.md). To test upcoming changes, [install a prerelease](docs/INSTALL_PRERELEASE.md).

> [!IMPORTANT]
> **Browser calls need HTTPS.** On a plain `http://` address the dashboard opens, but the browser blocks the microphone. Use an HTTPS address with a certificate your devices trust. ESP phones and desk phones do not need it.

<a id="fastest-start"></a>

## Make your first call

1. In VoIP Stack choose **+ SIP account**. Create **Kitchen**, extension **101**, and **Office**, extension **102**.
2. Add a **VoIP Stack Card** to a dashboard for each one. Set **Card Mode** to **SIP account** and select the account.
3. Open Office on your computer and Kitchen in the Companion app on your phone. Allow the microphone on both.
4. Dial **101** from Office and press **Answer** on the phone.

Only one computer? Use two different browsers, for example Chrome and Firefox. [Illustrated walkthrough](docs/USER_GUIDE.md#your-first-call)

<a id="your-local-phone-system"></a>
<a id="one-home-every-phone"></a>

## What you can do

![A doorbell call reaches a dashboard, ESPHome phone, SIP handset and Android phone through Home Assistant](docs/images/home-assistant-local-sip-pbx.png)

<a id="answer-your-door-and-call-another-room"></a>

### Answer the door

Connect a SIP door station and have it call an extension or a group. See the visitor, talk, and open the gate with a keypad code if your door station supports it.

- Ring Office during working hours and Kitchen in the evening, with a Home Assistant automation.
- Nobody home? Forward to a mobile, a voicemail or Assist.
- Get a notification on your phone and answer from there.

<img src="docs/images/doorbell-schedule.png" width="100%" alt="Automation that sends the doorbell to another phone on Saturday between 9 AM and 11 PM">

_Doorbell on Saturday? Pick the trigger, the time and the phone. No YAML._

[Connect a door station](docs/USER_GUIDE.md#connect-a-door-station) · [Doorbell recipes](docs/AUTOMATION_DIALPLAN.md#doorbell-recipes) · [Video compatibility](docs/SIP_VIDEO.md)

<a id="cards-dashboard-and-call-popups"></a>
<a id="a-home-assistant-softphone"></a>

<a id="use-the-voip-dashboard"></a>
<a id="use-an-esp-touchscreen-from-home-assistant"></a>
<a id="use-a-sip-account-from-home-assistant"></a>
<a id="control-an-esp-phone"></a>
<a id="receive-calls-over-another-ha-view"></a>

### Call from any dashboard

<table>
  <tr>
    <td width="50%"><img src="docs/images/phone-cards/softphone-idle.png" alt="Phone card ready to call"/><br/><b>Phone card</b></td>
    <td width="50%"><img src="docs/images/voip-popup-ringing.png" alt="Incoming call popup"/><br/><b>Popup over any view</b></td>
  </tr>
</table>

<table>
  <tr>
    <td width="50%" align="center"><img src="docs/images/voip-popup-keypad.png" width="300" alt="Call popup with the keypad open during a doorbell call"/><br/><b>Open the gate from the popup</b></td>
    <td width="50%" align="center"><img src="docs/images/softphone-missed-call.png" width="300" alt="Phone card showing that the front door called while busy"/><br/><b>See who rang while you were busy</b></td>
  </tr>
</table>

| View | Use it to |
| --- | --- |
| **Phone card** | Call from a browser, tablet or Companion app. |
| **VoIP Dashboard** | See every extension, who is ringing or busy, and control your calls. |
| **ESP mirror** | Control a physical ESP phone, or [operate its touchscreen](docs/USER_GUIDE.md#control-the-esp-from-a-dashboard) from the sofa. |
| **Phonebook** | Browse shared contacts. |
| **Call popup** | Receive calls while you use another Home Assistant page. |

Hold, transfer, park, mute, keypad and recording are on the phone card. [Choose a view](docs/USER_GUIDE.md#choose-a-card-view)

<a id="contacts-in-the-home-assistant-sidebar"></a>
<a id="shared-contacts-and-live-phone-status-ldap-and-blf"></a>

### Share one phonebook

Administrators manage people and numbers in **Contacts**, in the Home Assistant sidebar. Import a file, sync CardDAV, choose who can see each contact and give every extension its own Favorites. Desk phones read the same directory over LDAP and show who is busy with BLF lamps.

[Contacts](docs/CONTACT_SOURCES.md) · [Favorites](docs/DIALING_CONTACTS.md) · [LDAP phones](docs/LDAP_PHONES.md)

<a id="voicemail-and-conversation-recordings"></a>
<a id="ring-groups-and-audio-conferences"></a>
<a id="transfer-park-and-pick-up"></a>

### Run it like an office PBX

- **Groups and queues.** Ring several phones, or keep callers waiting for the next operator.
- **Voicemail.** Your own greeting, messages on the card, optional transcripts and email delivery.
- **Transfer, park and pick up.** Start in one room, continue in another.
- **Paging and conferences.** Announce to every room, or talk together (audio only).
- **Recording** of supported two-party audio calls.

[Groups and queues](docs/GROUPS_AND_QUEUES.md) · [Voicemail](docs/VOICEMAIL.md) · [Parking](docs/CALL_PARKING.md) · [Paging](docs/PAGING.md) · [Recording](docs/CALL_RECORDING.md)

### Take your extension with you

A SIP app on mobile data and a desk phone at home can ring for the same extension. Answer on either one and the other stops ringing. At the office, a video intercom can call a dashboard or a compatible ESPHome display.

<img src="docs/images/lan-wan-pbx.svg" width="100%" alt="VoIP Stack in Home Assistant connects a remote SIP app and desk phone to a LAN with a video intercom, dashboard, ESP32-P4 and ESP32-S3 screens and a local phone">

For private calls across networks, use a VPN. Direct SIP access is optional and carries unencrypted media. [Connect remote phones](docs/ACCOUNTS_AND_CLIENTS.md#sip-phones-over-the-internet) · [Video formats and conversion](docs/SIP_VIDEO.md#direct-media-and-conversion)

Home Assistant alerts you when repeated authentication failures block an IP address. An administrator can see the expiry time and lift the block under **VoIP Stack > Banned IPs**.

<img src="docs/images/sip-authentication-source-blocked.png" width="420" alt="Home Assistant notification showing a temporary SIP authentication block for the example address 203.0.113.42">

<a id="standard-sip-phones-accounts-and-outside-lines"></a>

### Connect desk phones and outside lines

Register a desk phone, a SIP app or an ATA with its own account. VoIP Stack discovers and configures supported models. Add one or more SIP providers for outside calls, and choose which phones may use them.

[Desk phones](docs/PHONE_PROVISIONING.md) · [Outside lines](docs/SIP_TRUNK.md) · [Phones over the Internet](docs/ACCOUNTS_AND_CLIENTS.md#sip-phones-over-the-internet) · [Existing PBX](docs/CLASSIC_PBX.md)

<a id="let-home-assistant-handle-reception"></a>

### Let Home Assistant answer

![Comic showing an unanswered doorbell, the Assist receptionist and a queued notification](docs/images/assist-unanswered-doorbell.png)

Calls are native triggers, conditions and actions, so you can build all of this in the visual automation editor:

- Route by time, presence, caller or incoming line.
- Play a greeting and ask the caller to press a key.
- Dial **403** and ask your home assistant to turn off the lights.
- Give customers a **receptionist** on **404** who can transfer calls and take messages, without access to your home.

[Automation cookbook](docs/AUTOMATION_DIALPLAN.md) · [Keypad menu](docs/AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu) · [Assist and receptionist](docs/ASSIST_INTENTS.md)

<a id="esp-phones-and-full-voice-devices"></a>

<a id="audio-best-practices-for-calls-and-assist"></a>

## Build a phone with ESPHome

Turn an ESP32 into a hands-free kitchen phone or a wall-mounted videophone.

<table>
  <tr>
    <td align="center"><img src="docs/images/esp32-s3-video-call-cropped.jpg" width="260" alt="SIP video on a real ESP32-S3 display"/><br/><b>Video calls</b></td>
    <td align="center"><img src="docs/images/ws3-contacts-synchronized.jpg" width="200" alt="Shared contacts on a real ESP32-S3 phone"/><br/><b>Shared phonebook</b></td>
    <td align="center"><img src="docs/images/assistant-animated.gif" width="200" alt="Animated assistant on an ESP display"/><br/><b>Assist with a face</b></td>
  </tr>
</table>

| Choose | For |
| --- | --- |
| **VoIP-only** | A dedicated phone. |
| **FULL** | Calls plus Assist, wake word, music, announcements and timers on the same speaker and microphone. |

Add it through ESPHome and VoIP Stack creates its SIP account automatically. Camera, display and echo cancellation depend on the board. [LVGL Media](https://github.com/n-IA-hane/esphome-lvgl-media) plays the animated avatars offline.

**[Choose your board and firmware](yamls/README.md#how-to-use)** · [Pick features](packages/README.md) · [Tune microphone and echo](docs/AUDIO_TUNING.md)

## Supported hardware

Choose the exact profile, rather than a board with a similar chip name.
Statuses below retain the existing profile evidence; they do not certify every
silicon revision or workload. The [catalog](packages/DEVICE_CATALOG.md) also
lists VoIP-only and experimental choices. The [component compatibility
reference](docs/STABILIZATION.md) describes the selected builder and sources.
Retained screenshots and older field tests do not qualify each new firmware build.

| Device/profile | Support |
| --- | --- |
| [Spotpear Ball v2](yamls/full-experience/single-bus/spotpear-ball-v2-full-afe.yaml) | Field tested |
| [Waveshare ESP32-S3 Audio Board](yamls/full-experience/single-bus/waveshare-s3-full-afe.yaml) | Field tested |
| [Waveshare ESP32-S3 Touch LCD 1.85C-BOX V2](yamls/full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full.yaml) | Supported FULL AEC or averaged AFE |
| [Waveshare ESP32-P4 Touch LCD, full JPEG videophone](yamls/full-experience/single-bus/waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml) | Field tested |
| [Waveshare ESP32-P4 Touch LCD, portrait](yamls/full-experience/single-bus/waveshare-p4-touch-full-afe-portrait.yaml) | Experimental layout |
| [Generic ESP32-S3, single bus](yamls/full-experience/single-bus/generic-s3-full-aec.yaml) | Reference profile |
| [Generic ESP32-S3 with DVP JPEG camera](yamls/full-experience/single-bus/generic-s3-full-aec-camera.yaml) | Reference wiring for Freenove FNK0085 N8R8; camera transmission |
| [Generic ESP32-S3, single bus, 4 MB flash](yamls/full-experience/single-bus/generic-s3-full-lite-aec.yaml) | Experimental; limited OTA headroom |
| [Generic ESP32-S3, dual bus](yamls/full-experience/dual-bus/generic-s3-full-aec.yaml) | Reference profile |
| [Native ESPHome mic/speaker](yamls/full-experience/esphome-native/generic-s3-full-esphome-native.yaml) | Reference profile |

For firmware compatibility with an existing PBX, ESP phones can use static
peers or manually configured registered accounts while keeping their other
ESPHome features. See [classic PBX setup](docs/CLASSIC_PBX.md) and
[registered ESP lines](docs/ESP_REGISTRATION.md).

## Find the task you need

| Task | Guide |
| --- | --- |
| Add phones, choose a card, answer or transfer | [User guide](docs/USER_GUIDE.md) |
| Configure voicemail, parking, pickup and recording | [PBX walkthrough](docs/PBX_WORKFLOWS.md) |
| Connect a door station or check video formats | [SIP video](docs/SIP_VIDEO.md) · [Dahua](docs/DAHUA.md) |
| Build greetings, routing or notifications | [Automation cookbook](docs/AUTOMATION_DIALPLAN.md) |
| Choose firmware features or customize hardware | [Device guide](yamls/README.md) · [Packages](packages/README.md) |
| Update from an older version | [Breaking changes](docs/BREAKING_CHANGES.md) |
| Diagnose a failed call | [Troubleshooting](docs/troubleshooting.md) |
| Everything else | [Documentation index](docs/README.md) |

## Before opening an issue

Include the installed versions, the hardware, the exact call route, the steps to reproduce it and the relevant diagnostics with secrets removed. The [testing guide](docs/TESTING_AND_DEBUG.md) explains what helps most.

Project code is [MIT licensed](LICENSE). External components retain their own licenses.
