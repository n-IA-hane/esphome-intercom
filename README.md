# VoIP Stack for Home Assistant and ESPHome

*Developed and maintained by n-IA-hane, with community contributions and support. [❤️ Sponsor the project](https://github.com/sponsors/n-IA-hane)*

**The doorbell rings. You see the visitor on the kitchen tablet. They're here for someone upstairs, so you transfer the call.** A decent improvement over shouting "IT'S FOR YOU!" through three walls.

VoIP Stack is an independent, open-source SIP phone system (PBX) that runs inside Home Assistant. Give a room or a person an extension. Answer on a dashboard, a desk phone, a SIP app or an ESPHome device you built yourself. Calls between your own phones need no provider.

**[Install](#install) · [First call](#make-your-first-call) · [ESP mirror](#use-an-esp-touchscreen-from-home-assistant) · [Cards](#cards-dashboard-and-call-popups) · [Contacts](#one-phonebook-different-favorites) · [Office calls](#run-it-like-an-office-pbx) · [ESP phones](#build-a-phone-with-esphome) · [Hardware](#supported-hardware) · [Guides](#find-the-task-you-need)**

<a id="what-you-can-do"></a>
<a id="answer-the-door"></a>

## Answer your door and call another room

![A courier rings at the gate. The kitchen answers the video call, then calls the office upstairs.](docs/images/voip-doorbell-room-to-room.png)

**At the door.** Give your [SIP door station](docs/USER_GUIDE.md#connect-a-door-station) a destination. Call Kitchen directly or ring a group so the first person who answers gets the visitor. On a compatible video call the picture appears as soon as the door station sends it. Leave **Send Camera** off to keep your side private. If your door station supports keypad release, open **Keypad** during the call and enter its configured code.

**Between rooms.** Dial **102** on the kitchen tablet and answer hands-free on the ESP upstairs. Give the office desk phone the same account as that ESP and both can ring. Pick up on one and the other stops ringing. Want to call the two devices separately? Give each its own extension.

[See which routes carry video](docs/SIP_VIDEO.md#capability-matrix) · [Share one number across devices](docs/USER_GUIDE.md#share-one-account-across-your-phones)

<a id="control-an-esp-phone"></a>

## Use an ESP touchscreen from Home Assistant

The phone is upstairs. You're on the sofa. Open its **ESP mirror** card on your tablet, swipe to Contacts, tap **Phonebook** and hold a name to choose between an extension and a mobile number. Each gesture goes to the physical ESP. Its screen comes back to the card.

<p align="center">
  <img src="docs/images/phone-cards/esp-mirror-remote.gif" width="430" alt="ESP mirror demonstration. A swipe opens Contacts, a tap opens Phonebook and a long press reveals Alex's extension and mobile number.">
</p>

*Demo recorded with the actual card, WS3 screen captures and a simulated ESPHome display. The contacts are fictional. No call is placed.*

**The microphone and speaker stay on the ESP.** If you want to talk through the tablet, use the same line in **SIP account** mode instead.

1. Build the ESP with [screenshot and LVGL touch support](docs/USER_GUIDE.md#control-the-esp-from-a-dashboard). Attach its **Template Image** helper to the same ESPHome device.
2. Add a **VoIP Stack Card**, choose **ESP mirror**, select the phone and enable **Open in remote control mode**.
3. Press **Refresh now** to see the current screen. Tap **Live off** to start automatic updates. The button changes to **Live on**. Use **Enlarge** on a small screen.

The card uses snapshots, so refresh an old view before dialing. With the matching firmware, the ESP sends a new image only when the screen changes. Live updates stop when the card is hidden or after a minute without interaction. Leave remote control off for the regular ESP call controls.

Have an LVGL screen without a phone? [ESP Remote Desktop](https://github.com/n-IA-hane/esphome-lvgl-touch) uses the same touch controls with [ESPHome Screenshot](https://github.com/n-IA-hane/esphome-screenshot).

<a id="installation"></a>
<a id="home-assistant-through-hacs"></a>

## Install

You need **Home Assistant 2026.11.1** or newer. To build an ESP phone, you also need **ESPHome 2026.12.0** or newer.

1. Open **Settings > Marketplace** (formerly HACS), find **VoIP Stack** and choose **Install**. Restart Home Assistant.
2. Open **Settings > Devices & services > Add integration**, select **VoIP Stack** and finish setup. The dashboard cards register automatically.

<a id="install-a-prerelease"></a>

This page follows the **dev** branch. For the newest features, [install the matching preview](docs/INSTALL_PRERELEASE.md). Updating the integration leaves your ESP firmware unchanged. [Deployment guide](docs/DEPLOYMENT_GUIDE.md) · [Release notes](https://github.com/n-IA-hane/esphome-intercom/releases)

> [!IMPORTANT]
> **Browser calls need HTTPS.** Use an address with a certificate your devices trust. A dashboard can open over plain HTTP on your LAN while the browser blocks its microphone.

<a id="fastest-start"></a>

## Make your first call

You can try this with just a computer and a phone, or two different browsers on one computer.

1. Open **VoIP Stack** in **Devices & services**. The first SIP account has your Home Assistant location's name. Open its gear, rename it **Kitchen**, set **Extension** to **101** and save.
2. Choose **+ SIP account** and create **Office (102)**. Use two free numbers if those are taken.
3. Add a **VoIP Stack Card** to a dashboard. Under **Card Mode**, choose **SIP account**, select **Kitchen (101)** and save. Put an **Office (102)** card on a second view.
4. Open Office on the computer and Kitchen in the Companion app or another browser. Keep both views open and allow microphone access.
5. On Office, choose Kitchen or enter **101** on the keypad. Press **Call**. On Kitchen, press **Answer**.

<table>
  <tr>
    <td width="50%" align="center"><img src="docs/images/phone-cards/card-mode.png" width="360" alt="Card editor with SIP account mode and Office (102) selected"><br><b>Which phone am I using?</b></td>
    <td width="50%" align="center"><img src="docs/images/phone-cards/softphone-ready.png" width="360" alt="The Office phone is ready to call Kitchen"><br><b>Who am I calling?</b></td>
  </tr>
</table>

Cards use your Home Assistant login. Keep the generated SIP password for registering a desk phone or a softphone. [Illustrated first call](docs/USER_GUIDE.md#your-first-call) · [Troubleshoot audio](docs/troubleshooting.md)

<a id="call-from-any-dashboard"></a>
<a id="a-home-assistant-softphone"></a>

## Cards, dashboard and call popups

Home Assistant offers two cards. The compact **VoIP Stack Card** has three modes. **VoIP Dashboard** gives you a wider view of the phone system. A popup can follow you across Home Assistant views.

| I want to… | Choose | Where the sound comes from |
| --- | --- | --- |
| Use a wall tablet as a phone | **VoIP Stack Card** in **SIP account** mode | The tablet |
| Control a phone in another room | **VoIP Stack Card** in [**ESP mirror** mode](#use-an-esp-touchscreen-from-home-assistant) | The physical ESP |
| Keep the directory open beside other cards | **VoIP Stack Card** in **VoIP phonebook** mode | Directory only |
| Watch several extensions and take calls | **VoIP Dashboard** | The selected **Calling phone** |

### Use a SIP account from Home Assistant

Open **Favorites** for a shortcut, **Phonebook…** for another contact or **Keypad** to dial by number. Before a call the keypad dials an extension. During a call it sends tones (DTMF) to the other end, for example to choose a menu item or open the gate.

The gear opens **Options**. Choose the microphone, speaker and camera for this browser. Under **Media devices > Audio codec**, keep **PCM 48 kHz** for uncompressed voice or try **Opus 48 kHz** to use less mobile data. The browser remembers those choices. Changing **Do Not Disturb** on the account affects all phones sharing that line.

<details>
<summary>How do the cards and SIP phones exchange audio?</summary>

VoIP Stack starts a separate audio process with Home Assistant. During a call, the card can send voice directly to that process over WebRTC. If the direct connection fails, the card can still use Home Assistant's WebSocket.

Each phone negotiates its own format. For example, an ESP can play 48 kHz audio and send microphone audio at 16 kHz. The engine can forward compatible packets unchanged, split or combine them, or convert the audio when needed. [Audio paths and codec settings](docs/ACCOUNTS_AND_CLIENTS.md#call-audio)

</details>

### Use the VoIP dashboard

Choose **Calling phone** first. The tiles tell you who is available, who is ringing and who is already talking. See Kitchen ringing with the front door while you're at your desk? Use **Pick up** on its tile when available. Put the caller on hold, find a colleague and transfer the call from the same view.

![VoIP Dashboard with a ringing kitchen phone, an active call, a caller on hold and contacts](docs/images/voip-dashboard-desktop.png)

*Dashboard demonstration with illustrative calls. For a full-width switchboard, create a Home Assistant view of type **Panel (single card)** and add VoIP Dashboard as its only card.*

<details>
<summary>See the dashboard in the Companion app</summary>

<img src="docs/images/voip-dashboard-companion-portrait.png" width="360" alt="VoIP Dashboard in portrait with a ringing kitchen phone, an active extension, a call on hold and an offline phone">

*Demo accounts in the Companion app with the Frosted Glass Dark theme.*

</details>

### Receive calls over another HA view

You have the Map open when the doorbell rings. The popup lets you answer there, watch the camera and use the keypad. Press **X**, **Esc** or **Back** to minimize the call. Tap the small bar to return. The red handset hangs up.

<table>
  <tr>
    <td width="50%" align="center"><img src="docs/images/voip-popup-ringing.png" width="430" alt="Reception receives an incoming call from the front door"><br><b>Answer from the current view</b></td>
    <td width="50%" align="center"><img src="docs/images/voip-popup-video-demo.png" width="430" alt="Reception sees an illustrative gate camera feed in the popup"><br><b>See who's at the gate</b></td>
  </tr>
</table>

Open **Options > Call popups** on the receiving device. Select the account, enable **Receive call popups on this device**, choose **Popup size** and save. For a wall tablet, try **Full screen**.

<details>
<summary>What happens if I'm already talking or the dashboard is closed?</summary>

A call that reaches your busy account can leave a **Missed while busy** notice. You can still route busy calls to another phone or to voicemail.

<table>
  <tr>
    <td width="50%" align="center"><img src="docs/images/voip-popup-keypad.png" width="290" alt="Keypad open during a call from the front door"><br><b>Send a keypad code</b></td>
    <td width="50%" align="center"><img src="docs/images/softphone-missed-call.png" width="330" alt="The front door rang while Kitchen was talking to Tablet"><br><b>See who tried to reach you</b></td>
  </tr>
</table>

When Home Assistant is closed, use an [actionable notification](docs/USER_GUIDE.md#notify-a-phone-when-the-dashboard-is-closed) to open the call. The optional [Companion Phone build for Android](docs/USER_GUIDE.md#android-incoming-calls) also supports native incoming audio calls.

</details>

[Card setup](docs/USER_GUIDE.md#choose-a-card-view) · [Call popups](docs/USER_GUIDE.md#receive-calls-over-other-home-assistant-views) · [Camera controls](docs/USER_GUIDE.md#audio-and-video-calls)

<a id="share-one-phonebook"></a>
<a id="contacts-in-the-home-assistant-sidebar"></a>
<a id="shared-contacts-and-live-phone-status-ldap-and-blf"></a>

## One phonebook, different favorites

Your customer list has thousands of numbers. The kitchen still only needs a handful of buttons.

Open **Contacts** in the Home Assistant sidebar as an administrator. Add a person, import a file or sync a CardDAV address book. Give a colleague an extension or keep a customer in the address book only. Choose who can see each contact.

![Contacts and extensions in the Home Assistant sidebar, with visibility and favorite counts](docs/images/contacts-sidebar.png)

### Keep the shared phonebook in view

Search for the library and expand Paige Turner. She has a work number and a mobile. Tap the star beside the one you call most. Made a mistake? Tap **Undo** within 20 seconds.

<table>
  <tr>
    <td width="50%" align="center"><img src="docs/images/quick-contacts-phonebook.png" width="350" alt="The SIP account card lets you select one of Paige Turner's two numbers and star the other"><br><b>Phone card</b><br>Choose a number, then press <b>Call</b>.</td>
    <td width="50%" align="center"><img src="docs/images/phonebook-numbers.png" width="330" alt="Dashboard search for Harbour Library with a phone icon beside each number"><br><b>Dashboard</b><br>The handset icon calls that number immediately.</td>
  </tr>
</table>

Want a directory beside your lights and cameras? Choose **VoIP phonebook** on a separate card. You can look up a number there without adding another phone or opening a microphone.

In the phone card's **Options > Favorites**, drag the numbers into order and save. The list belongs to that SIP account. The Dashboard, updated ESP phones and [compatible desk phone keys](docs/PHONE_PROVISIONING.md#follow-an-accounts-favorites) can follow it. Change lines on a shared ESP and you get the other account's list.

[Manage contacts and visibility](docs/CONTACT_SOURCES.md) · [Choose numbers and shortcuts](docs/DIALING_CONTACTS.md) · [Put the directory on an LDAP phone](docs/LDAP_PHONES.md)

### See who's calling

<img src="docs/images/phone-cards/raven-incoming-call.png" width="100%" alt="Raven calling a desk phone. Mina is available, Igor is on a call and Victor's phone is ringing.">

*Illustration of a SIP desk phone generated with AI. Photos, key labels and indicator colors depend on the handset and its configuration.*

Raven's calling. Mina can take it, Igor is busy, and the gate can wait. Link a Home Assistant person or upload a picture in **Contacts**. A compatible handset can show the [caller's photo](docs/LDAP_PHONES.md#contact-photos) while ringing. Busy Lamp Field (BLF) keys show the status of colleagues you monitor.

<a id="your-local-phone-system"></a>
<a id="one-home-every-phone"></a>

## Run it like an office PBX

![The doorbell, a SIP phone, an ESPHome device and a dashboard share one Home Assistant phone system](docs/images/home-assistant-local-sip-pbx.png)

### Transfer, park and pick up

| What just happened? | What to do |
| --- | --- |
| You need a moment to find an order | Press **Hold**. The caller waits while you check. Press **Resume** on the same account. |
| The caller needs a colleague | Press **Transfer call**, choose the destination and press **Transfer**. To introduce the caller first, use attended transfer on a compatible handset. |
| You need to continue in another room | Press **P** to park an audio call. Read the slot the PBX gives you, for example **701**, then dial **701** on the other phone. |
| Kitchen is ringing and you're in Office | Use **Pick up** on the Dashboard or dial `pickup+101` from Office while Kitchen is still ringing. |

[Transfer a call](docs/USER_GUIDE.md#forward-or-transfer-a-call) · [Parking and pickup](docs/CALL_PARKING.md) · [Record a two-party audio call](docs/CALL_RECORDING.md)

### Ring groups and audio conferences

![The first answer takes a ring group call. In a conference, participants talk together.](docs/images/ring-group-conference-group.png)

**One person should answer.** Add Kitchen and Office to a ring group called **Downstairs (110)**. Choose **Ring all** and call **110** from a third phone. When Kitchen answers, Office stops ringing. Set the group's own fallback for unanswered calls, even if the two accounts have voicemail.

**Everyone should hear each other.** Call a conference group instead. Members can join by dialing the group number. Conferences are audio only.

**Dinner's ready.** Use a paging group for a one-way announcement. You can also give a [compatible Home Assistant speaker](docs/USER_GUIDE.md#make-a-live-announcement-on-a-speaker) an extension. Dial it and speak. The speaker plays your voice in the room. You can't listen back through its microphone.

[Ring groups, queues and conferences](docs/GROUPS_AND_QUEUES.md) · [Paging](docs/PAGING.md)

### Put customers and the doorbell in the same queue

At our office, Accounting answers both. When the last operator signs out, a customer can leave a message. The courier at the door needs someone in Administration.

Use a **Call queue** to choose how operators ring, how long callers wait and what they hear. In the queue's fallback automation, **Call origin** tells you who originally called. The same queue can send those two callers to different destinations.

At home, the same visual editor can give the doorbell a Saturday schedule.

<img src="docs/images/doorbell-schedule.png" width="100%" alt="Home Assistant automation with a Saturday time condition and a selected phone for the doorbell">

Choose **Use the original destination if offline** if the regular phone should ring when the Saturday tablet is off. For several schedules, give the doorbell one **Automation** contact with a fallback phone, then use **Choose** in one automation. Equally specific rules with the same priority can conflict.

[Doorbell recipes](docs/AUTOMATION_DIALPLAN.md#doorbell-recipes) · [Queue settings](docs/USER_GUIDE.md#call-queues)

### Voicemail and conversation recordings

Set Kitchen to ring for 20 seconds and choose voicemail under **If unanswered**. Also set **If unavailable** if callers should leave a message when the tablet is off. **When busy or Do not disturb** can send a caller to a colleague instead.

<table>
  <tr>
    <td width="50%" align="center"><img src="docs/images/voicemail-greeting.png" width="390" alt="Kitchen's voicemail greeting set to Read my text"><br><b>Type a greeting or use a recording</b></td>
    <td width="50%" align="center"><img src="docs/images/mail-inbox.png" width="360" alt="Phone card inbox with unread messages, previews and play buttons"><br><b>Listen or open a transcript</b></td>
  </tr>
</table>

With a voice configured, choose **Read my text** for the greeting. Turn on transcription to read messages on the card. A department can have a mailbox with no handset and [send recordings to a team inbox](docs/VOICEMAIL.md). Email delivery also works without transcription.

Save any messages you need before disabling a mailbox. Switching it off deletes its messages. To record a supported conversation, get everyone's consent and use the separate [call recording controls](docs/USER_GUIDE.md#record-a-phone-call).

<a id="standard-sip-phones-accounts-and-outside-lines"></a>

### Connect desk phones and outside lines

Register a SIP app, desk phone or analog telephone adapter with an account. For supported models, Home Assistant can discover the phone and VoIP Stack can provision its line and keys. [Check your model](docs/PHONE_DISCOVERY_MATRIX.md) · [Set up a handset](docs/PHONE_PROVISIONING.md)

Add a SIP provider when you want outside calls. Route the main number to Reception, a block of direct numbers to individual extensions and a second line to Support. Decide which accounts may call out. You can [keep an existing PBX](docs/CLASSIC_PBX.md) while you test.

[Connect a provider](docs/SIP_TRUNK.md) · [Route incoming numbers](docs/INBOUND_NUMBERS.md)

### Take your extension with you

A SIP app on mobile data and a desk phone at home can ring for the same office extension. Answer either one. Your video intercom and the ESP displays can stay on the local network.

<img src="docs/images/lan-wan-pbx.svg" width="100%" alt="Remote SIP phones connect to Home Assistant alongside a local video intercom, dashboard, ESP32-P4 and ESP32-S3 screens">

Use a VPN for private connections across networks. Direct internet registration is optional and carries unencrypted SIP and RTP. [Connect remote phones](docs/ACCOUNTS_AND_CLIENTS.md#sip-phones-over-the-internet) · [Video formats and conversion](docs/SIP_VIDEO.md#direct-media-and-conversion)

<details>
<summary>What happens when a phone keeps trying the wrong password?</summary>

Home Assistant alerts you when repeated authentication failures block an IP address. Fix the saved password first. An administrator can check the expiry time and lift the block under **VoIP Stack > Banned IPs**. Phones behind the same public address share the block.

<img src="docs/images/sip-authentication-source-blocked.png" width="420" alt="Home Assistant notification for a temporary SIP authentication block on the example address 203.0.113.42">

</details>

<a id="let-home-assistant-answer"></a>

## Let Home Assistant handle reception

![A courier rings, nobody answers and the Assist receptionist offers to take a message](docs/images/assist-unanswered-doorbell.png)

Give the household assistant and the receptionist different numbers. Dial **403** from the kitchen and ask Assist to turn off the lights. A customer calling **Reception (404)** can ask for Sales or leave a message. Reception can transfer to the destinations you approve and has no access to the lights.

Prefer a keypad menu? Use **Call received** in the automation editor, play a greeting and ask the caller to press **1** for Sales or **2** for Support. Pick one destination if they stay silent.

[Set up the two assistants](docs/ASSIST_INTENTS.md) · [Build a keypad menu](docs/AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu) · [Automation cookbook](docs/AUTOMATION_DIALPLAN.md)

<a id="esp-phones-and-full-voice-devices"></a>

## Build a phone with ESPHome

Music is playing in the kitchen. The doorbell rings. You see the visitor on a round ESP32-S3 display and talk hands-free. Hang up and go back to the music.

<table>
  <tr>
    <td width="33%" align="center"><img src="docs/images/esp32-s3-video-call-cropped.jpg" width="245" alt="A real ESP32-S3 display receiving SIP video"><br><b>Video at the door</b></td>
    <td width="33%" align="center"><img src="docs/images/ws3-contacts-synchronized.jpg" width="215" alt="Contacts on a physical ESP32-S3 phone"><br><b>Shared contacts</b></td>
    <td width="33%" align="center"><img src="docs/images/assistant-animated.gif" width="215" alt="An animated assistant talking on an ESP display"><br><b>Assist with a face</b></td>
  </tr>
</table>

| Choose | What you get |
| --- | --- |
| **VoIP-only** | A dedicated SIP phone. Choose a compatible display for video or a headless board for hands-free calls. |
| **FULL** | Calls, Assist, wake word, music, announcements and timers share the same microphone and speaker. Available features depend on the board. |

### Give the phone a line

Add the device through ESPHome with a standard VoIP profile. VoIP Stack creates a SIP account, links the hardware and sends it the login. You can call it by name straight away.

Already have Kitchen (101)? [Move the ESP to that account](docs/USER_GUIDE.md#move-an-esphome-phone-to-another-sip-account) or [keep two lines on one ESP](docs/USER_GUIDE.md#keep-two-sip-accounts-on-the-same-esp). To operate the display from another room, add the [ESP mirror card](#use-an-esp-touchscreen-from-home-assistant).

### An assistant with a face, and sometimes an attitude

![A single ESP shares its audio hardware across calls, wake word, Assist and music](docs/images/shared-audio-aec-pipeline.png)

Choose an avatar for a supported display. [LVGL Media](https://github.com/n-IA-hane/esphome-lvgl-media) plays the animations locally as the assistant listens, thinks and replies. The FULL profiles coordinate what happens when a call, a timer and a spoken reply all need the speaker.

<details>
<summary>See the P4 screen and what happens when you interrupt a reply</summary>

![Illustrative P4 FULL display with contacts, presence, pickup controls and an animated assistant](docs/images/p4-contacts-blf-demo.png)

[Watch an ESP lower the music for a spoken reply and handle an interruption](docs/images/ducking-barge-in.gif). Wake word detection can pause during video and resume when media resources are free.

</details>

<a id="audio-best-practices-for-calls-and-assist"></a>

A compatible ESP32-S3 screen can receive JPEG. A supported ESP32-P4 profile can receive H.264 or JPEG. If the camera and display need different formats, check [video transcoding](docs/SIP_VIDEO.md#direct-media-and-conversion). Sending video requires a supported camera.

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
