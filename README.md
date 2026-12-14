# VoIP Stack for Home Assistant and ESPHome

*Developed and maintained by n-IA-hane, with community contributions and support. [❤️ Sponsor the project](https://github.com/sponsors/n-IA-hane)*

**An independent, open-source SIP PBX running inside Home Assistant, installable through the Home Assistant Marketplace (formerly HACS).**

![VoIP Dashboard with incoming, active and held calls](docs/images/voip-dashboard-desktop.png)

_Dashboard demo showing incoming, active and held calls, presence, voicemail and Do Not Disturb._

Receive audio and video calls from your SIP doorbell and answer from Home
Assistant cards, the Companion app or supported ESP32 videophones. Make and
receive calls between rooms, SIP phones and softphones through your own Home
Assistant PBX.

Give the kitchen tablet, office browser and wall phone their own names and
extensions. Bring existing SIP equipment into the same phone system, turn an
ESP32 into a real phone, and decide what happens when somebody calls. Answer,
transfer, ring several rooms, take a message or let Assist deal with the visitor.

**[The PBX](#your-local-phone-system) · [Doorbells and video](#answer-your-door-and-call-another-room) · [ESP phones and FULL experience](#esp-phones-and-full-voice-devices) · [Cards and popups](#cards-dashboard-and-call-popups) · [LDAP and BLF](#shared-contacts-and-live-phone-status-ldap-and-blf) · [Install](#installation)**

<a id="one-home-every-phone"></a>

## Your local phone system

![A doorbell call reaches a dashboard, ESPHome phone, SIP handset and Android phone through Home Assistant](docs/images/home-assistant-local-sip-pbx.png)

Home Assistant runs the telephone system. You can use browser phones in rooms,
SIP desk phones, desktop softphones, ATAs and compatible door stations together.
**One SIP account can be shared by an HA card, an ESP, a softphone such as
Zoiper and a desk phone.** They use the same extension. Incoming calls ring all
available clients; the first to answer takes the call and the others stop ringing.

For example, if you already use an ESP phone, open **Settings > Devices & services > VoIP Stack** and the configuration gear for its **SIP account**. Use that
account's **SIP username** and **SIP password**, with your HA server's SIP address,
to register Zoiper or a desk phone. On a **VoIP Stack card**, choose **SIP account**
mode and select the same account. You can share any account this way, including
one created without an ESP. ESP hardware and an external PBX are optional.

Managed ESPHome phones receive their credentials automatically and use ordinary
SIP REGISTER. An ESP can also register with another compatible PBX. See
[accounts and clients](docs/ACCOUNTS_AND_CLIENTS.md) and
[ESP registration](docs/ESP_REGISTRATION.md).

This is also where the ordinary PBX jobs live: forwarding, unanswered-call
rules, voicemail, transfers, parking, pickup, ring groups and audio conferences.
Connect a provider trunk when you want an outside line. Add native HA automations
when calls should follow presence, office hours, doorbell events or keypad input.

**Home Assistant automations are the dialplan.** Ordinary incoming calls already
work through the destination configured at setup. Add rules when you want time
conditions, a Schedule helper, Calendar events, presence or a called number/DID
to override that routing. Use the normal
[automation editor](docs/AUTOMATION_DIALPLAN.md#start-in-the-home-assistant-editor)
and [native conditions](docs/AUTOMATION_DIALPLAN.md#choose-conditions-without-writing-templates)
to choose when and how the call proceeds.

Set a shared ringing duration in Reconfigure, then let accounts and groups
inherit it or choose explicit overrides. The [ringing policy guide](docs/RINGING_POLICY.md)
explains the initial 120-second setting, unlimited ringing and no-answer routes.

The house can transfer callers, take messages and keep someone waiting while
you move to another room. **A decent improvement over shouting "IT'S FOR YOU"
through three walls.**

The sections below show the system in use. The [user guide](docs/USER_GUIDE.md)
provides the complete controls and setup steps; the [release choices](#installation)
describe the available release channels.

## Answer your door and call another room

![Doorbell and room-to-room calling, illustrated with the project's original characters](docs/images/voip-doorbell-room-to-room.png)

See the visitor and speak through the door station from a tablet, the Companion
app, a compatible SIP handset or a supported ESP videophone. Use the in-call
keypad for a configured door release. You can also make ordinary private audio
or video calls between rooms, instead of broadcasting every conversation through
the entire house.

A doorbell can ring one phone or a group. Answer in the kitchen, at a desk or
on a wall panel; no-answer rules decide where the call goes next. Video follows
the capabilities of the devices and route you choose. Audio conferences are
audio-only, and not every mixed SIP ring-group route preserves video.

![Doorbell video-call demonstration in the VoIP Dashboard](docs/images/voip-dashboard-gate-demo.png)

_Dashboard doorbell-call demonstration using an illustrative gate-camera feed._

See the [recorded MOBOTIX door-station call](https://github.com/n-IA-hane/esphome-intercom/blob/ded4014ab83e1c73333b377e867490450afaa24b/docs/images/pbx-mobotix-video-green.png)
for a real door-station example. Its capture uses the earlier card theme.

Start with the [SIP video guide](docs/SIP_VIDEO.md) for compatible cameras,
codecs and receive/transmit directions. The [doorbell automation recipes](docs/AUTOMATION_DIALPLAN.md)
cover ringing, notifications, forwarding and what to do when nobody answers.

## ESP phones and full voice devices

Supported ESP32 boards become real SIP phones. Add the appropriate camera and
display paths and you have a videophone: send the local camera, see the remote
party and talk in both directions. Call Home Assistant, another ESP or standard
SIP equipment. A headless microphone/speaker board can instead be a room phone,
paging speaker or audio endpoint.

VoIP-only profiles provide the telephone. **FULL profiles are complete ESPHome
voice devices**, combining calls with local Assist, Micro Wake Word, music,
TTS, announcements, timers and optional Sendspin. On supported display boards,
contacts, dialing, settings, call feedback and an animated assistant share the
same device.

<table>
  <tr>
    <td align="center"><img src="docs/images/esp32-s3-video-call-cropped.jpg" width="300" alt="Remote SIP video shown on a real ESP32-S3 display"/><br/><b>SIP video on S3 and P4 displays</b></td>
    <td align="center"><img src="docs/images/lvgl-audio-volume.jpg" width="200" alt="Audio controls on an ESP screen"/><br/><b>On-device controls</b></td>
    <td align="center"><img src="docs/images/lvgl-hangup-reason.jpg" width="200" alt="Call result shown on the ESP display"/><br/><b>Call feedback</b></td>
  </tr>
</table>

![Calls, Assist, music, wake word and TTS on one ESP, with the original metal artwork](docs/images/shared-audio-aec-pipeline.png)

That means practical combinations: play music, lower it for a spoken reply,
interrupt the reply, take a call and return to the previous activity. AEC/AFE
and the selected audio profile support the shared microphone and speaker;
the available combination depends on the board, firmware and resources.
During negotiated video, maintained FULL profiles pause Micro Wake Word and
resume it afterward when enabled and ready.

![P4 FULL interface with a shared contact list and BLF call states](docs/images/p4-contacts-blf-demo.png)

_P4 FULL interface demo: shared contacts, available, ringing, in call and on hold._

![Real ESP32-S3 phone showing its shared contact directory](docs/images/ws3-contacts-synchronized.jpg)

_The shared contact directory on a real ESP32-S3 phone._

### An assistant with a face, and sometimes an attitude

Display profiles can use animated avatars and separate listening, thinking,
speaking, error, timer and mood artwork. Select an avatar for your device and
configure its conversation agent's personality. The interface can have character
without making every phone in the house look like an office desk terminal.

On round Spotpear and Waveshare S3 assistant displays,
[lvgl_gif](https://github.com/n-IA-hane/esphome-lvgl-gif) encodes all 20 idle
frames at build time. For a custom theme, keep `idle_00.png` through
`idle_19.png` under `assets/images/assistant/<ai_avatar>/` at your
`assets_base`. The player pauses for two seconds at the last frame and
plays backwards. It stops when the idle screen is hidden.

<table>
  <tr>
    <td align="center"><img src="docs/images/assistant-animated.gif" width="200" alt="Animated assistant on an ESP display"/><br/><b>Animated assistant</b></td>
    <td align="center"><img src="docs/images/assistant-speaking.jpg" width="200" alt="Assistant reply on a round ESP display"/><br/><b>Spoken replies</b></td>
    <td align="center"><img src="docs/images/ducking-barge-in.gif" width="240" alt="Music ducking and interruption of an assistant reply"/><br/><b>Ducking and barge-in</b></td>
  </tr>
  <tr>
    <td align="center"><img src="docs/images/assistant-happy.jpg" width="200" alt="Positive assistant mood"/><br/><b>Happy</b></td>
    <td align="center"><img src="docs/images/assistant-neutral.jpg" width="200" alt="Neutral assistant mood"/><br/><b>Neutral</b></td>
    <td align="center"><img src="docs/images/assistant-angry.jpg" width="200" alt="Impatient assistant mood"/><br/><b>Apparently, not today.</b></td>
  </tr>
</table>

P4 videophone profiles provide camera and receive-display paths. S3 camera
transmission and JPEG receive display are separate capabilities: reception
requires the matching display/renderer package, and S3 does not decode H.264.
HA can convert a supported upstream video format when the selected route needs it.

Use the [device guide](yamls/README.md), [feature selection](packages/README.md)
and [supported hardware](#supported-hardware) to choose the exact board and
applications. The [FULL display guide](docs/DEPLOYMENT_GUIDE.md#full-display-examples)
and [audio guide](docs/ESPRESSIF_COMPONENTS.md) cover presentation and audio choices.

## Cards, dashboard and call popups

The phone is the identity you call; the card is how you control it. Choose the
phone by name in the visual editor. A browser phone uses that browser's
microphone, speaker and camera. An ESP mirror controls the physical phone,
which keeps using its own audio hardware.

There are **two Lovelace card types**. The compact card has three modes, while
the Dashboard combines the selected phone with the shared extension overview.
The optional popup presents an existing SIP account over other HA views.

| View | What it is for |
| --- | --- |
| Compact card, `sip_account` | Talk from a browser, tablet or Companion app using an existing SIP account. |
| Compact card, `esp_mirror` | Call, answer, hang up and select contacts on a physical ESP phone. |
| Compact card, `phonebook` | Browse shared contacts without adding another phone. |
| VoIP Dashboard | See extension activity, contacts and call controls for the selected SIP account or ESP phone. |
| Global call popup | Receive and control calls on an existing SIP account while using another HA view. |

The compact-card screenshots use the Frosted Glass Dark theme with demo
contacts and illustrative call states. The [card guide](docs/USER_GUIDE.md#choose-a-card-view)
covers configuration and controls.

<!-- Legacy bookmark for earlier documentation URLs. -->
<a id="a-home-assistant-softphone"></a>

### Use a SIP account from Home Assistant

A compact card connects to an existing SIP account and gives a room or app
session a dialer, contacts, answer/decline, DTMF and call settings. The same
account can also ring a registered SIP phone. Select microphone, speaker and
camera from the card's options; compatible browsers can change devices during
a call. Create separate accounts when rooms need independent extensions.

<table>
  <tr>
    <td width="50%"><img src="docs/images/phone-cards/softphone-idle.png" alt="Compact Home Assistant phone ready to call, with the transparent theme"/><br/><b>Ready to call</b></td>
    <td width="50%"><img src="docs/images/phone-cards/softphone-call.png" alt="Compact Home Assistant phone during an audio call"/><br/><b>In a call</b></td>
  </tr>
</table>

### Control an ESP phone

Put an ESP mirror on a dashboard to select that device's destination, place or
answer a call and hang up. The mirror is useful when you want the physical room
station to handle the conversation while HA provides its controls.

<img src="docs/images/phone-cards/esp-mirror.png" width="500" alt="ESP mirror card with contact navigation and call control"/>

### Keep the shared phonebook in view

A phonebook card lists destinations from the shared directory. Use it beside
phone controls when you want a dedicated contact browser. It does not provision
another phone or require another microphone.

<img src="docs/images/phone-cards/phonebook.png" width="500" alt="Shared phonebook with demo room phones, a door station and an outside contact"/>

### Use the VoIP dashboard

<img src="docs/images/voip-dashboard-companion-portrait.png" width="360" alt="VoIP Dashboard in the Companion app in portrait, with illustrative incoming, active, held and offline states"/>

_Companion app in portrait with the Frosted Glass Dark theme. The extensions, call states and contact are illustrative._

The Dashboard brings the calling phone, extension activity and shared contacts
into one view. See who is ringing, busy, available or offline; inspect calls
and use the eligible pickup and call controls. Its visual editor asks for the
**Calling phone**, so the same view can serve a browser phone or an ESP.

For a dedicated full-width dashboard, set the Home Assistant view type to
**Panel (single card)** and add the VoIP Dashboard as its only card.

See the [Dashboard demo at the top of this page](#voip-stack-for-home-assistant-and-esphome)
for incoming, active and held calls, presence, voicemail and Do Not Disturb.
The [card guide](docs/USER_GUIDE.md#choose-a-card-view) includes configuration
examples for both card types.

The screenshots show their stated demonstrations and recorded devices. They
illustrate the interface; they do not establish qualification of every
firmware, call route or handset.

### Receive calls over another HA view

Enable call popups for an existing SIP account in the receiving browser or Companion
session. An incoming call can appear while you are looking at another HA view,
without a phone card on that view. The same phone can also have compact cards
or a Dashboard.

<table>
  <tr>
    <td width="50%"><img src="docs/images/voip-popup-settings.png" alt="Select an existing phone for this browser's call popups"/><br/><b>Choose the receiving phone</b></td>
    <td width="50%"><img src="docs/images/voip-popup-ringing.png" alt="Incoming call popup over another Home Assistant view"/><br/><b>Answer or decline</b></td>
  </tr>
</table>

Minimize a connected call to keep a small caller/timer bar, then reopen it when
needed. **Minimize keeps the call active; Hang up ends it.** You can receive
video in the popup too.

<table>
  <tr>
    <td width="65%"><img src="docs/images/voip-popup-video-demo.png" alt="Video-call popup using an illustrative gate-camera feed"/><br/><em>Video popup demonstration with an illustrative camera feed.</em></td>
    <td align="center"><img src="docs/images/voip-popup-minimized.png" width="113" alt="Minimized call with timer and hangup control"/><br/><b>Minimized call</b></td>
  </tr>
</table>

Browser and Companion media require a running HA frontend, a secure context and
media permissions. Mobile systems can suspend background clients. An enabled
SIP account remains callable with a valid SIP registration, a live associated
HA page, or an enabled popup receiving association saved in HA. The popup
association keeps incoming calls available while the app or dashboard is closed;
a native HA notification automation can then open the exact call. A saved card
alone does not provide that closed-app receiver. With none of these receivers,
the account follows its unavailable rule; an unanswered offer follows its
no-answer deadline. Audio still waits for the answering frontend to be ready.
Companion uses its WebView, not a native operating-system telephone channel.
See [popup setup](docs/USER_GUIDE.md#receive-calls-over-other-home-assistant-views)
and [actionable notifications](docs/AUTOMATION_DIALPLAN.md#actionable-doorbell-notification).

## Shared contacts and live phone status (LDAP and BLF)

Ring groups, queues, conferences and paging groups have their own VoIP Stack
service devices. Create them with **Add group** in the integration, then choose
existing groups from the phone or group settings. Memberships belong to the
HA account, including ESP phones, and need no firmware declarations or upload.
Queues add persistent operator login,
logout and pause. See [groups and queues](docs/GROUPS_AND_QUEUES.md).

Use [paging](docs/PAGING.md) to deliver TTS announcements to your phones in
speakerphone mode. [Incoming number rules](docs/INBOUND_NUMBERS.md) connect
provider DID ranges to your HA dialplan; the [LDAP phone guide](docs/LDAP_PHONES.md)
explains how to put the shared directory on a compatible desk phone.

![Shared contacts, phone identities and call routing](docs/images/phonebook-endpoint.png)

Maintain one directory for SIP accounts, managed ESP endpoints, registered SIP
clients, contacts and callable services. Use recognizable names and extensions
on every phone. Managed ESP profiles receive their shared contacts through
LDAP; compatible SIP handsets can use the same directory.

**LDAP provides the contacts. BLF and SIP presence provide live status.** See
which extensions are ringing or busy before calling, and distinguish a phone
that is unavailable from a contact that still belongs in your directory.
The Dashboard and supported ESP contact lists show these states beside names.

**MWI provides per-account voicemail indicators**, including waiting-message
counts on compatible phones. It is separate from the address book and from
listening to the messages themselves.

Directory identities persist when a managed phone goes offline, so temporary
disconnection does not erase its name and extension. The [directory guide](docs/PHONEBOOK_PROTOCOL.md)
and [SIP busy-lamp setup](docs/USER_GUIDE.md#busy-lamps-on-sip-phones) explain
configuration, client compatibility and the three services.

## Transfer, park and pick up

### Put the caller through

Send an answered call to another contact from the card. The card's Transfer
control performs a blind transfer; a compatible SIP handset or softphone can
consult the other person first and complete an attended transfer.

"I'll put you through" is finally a feature, not just a threat.

<img src="docs/images/phone-cards/softphone-transfer.png" width="500" alt="Choosing a transfer destination from the phone card"/>

### Park here, continue over there

Park an established audio call, note the assigned slot and dial that slot from
another phone. The caller waits while you change rooms. Optional hold audio
comes from HA Media, and a parking timeout can return the call to a configured
phone.

The caller waits. You move. Nobody has to carry the wall-mounted kitchen tablet
upstairs.

<table>
  <tr>
    <td width="50%"><img src="docs/images/phone-cards/softphone-parked.png" alt="Call parked with its assigned retrieval slot"/><br/><b>Leave the caller on a slot</b></td>
    <td width="50%"><img src="docs/images/phone-cards/softphone-retrieved.png" alt="Conversation resumed after retrieving a parked call"/><br/><b>Resume on another phone</b></td>
  </tr>
</table>

### Answer another ringing phone

Directed pickup lets your phone answer a call still ringing on another eligible
extension, including an audio ring-group member. Use the available Dashboard
control, native HA action or documented SIP feature code. A parking slot resumes
a parked conversation; pickup answers a phone that is still ringing.

See [transfer controls](docs/USER_GUIDE.md#forward-or-transfer-a-call) and
[parking and pickup](docs/CALL_PARKING.md) for the supported endpoint/media paths.

## Ring groups and audio conferences

![Ring several phones or join an audio conference, with the original project characters](docs/images/ring-group-conference-group.png)

_Ring several phones, or bring participants together in an audio conference._

A **ring group** calls several eligible phones. The first answer wins and the
other phones stop ringing. Use it for the doorbell, a shared office extension
or several rooms. Busy, disabled and DND phones follow the group's eligibility
rules rather than competing indefinitely.

An **audio conference** joins participants in a room hosted by HA. Phones can
call the group, and optional conference ringing invites configured members.
Conferences are audio-only. Configure per-phone auto-answer deliberately when several
members should join without a manual answer.

[Group setup and membership](docs/GROUPS.md) covers ring groups, conferences
and who is invited. The [video guide](docs/SIP_VIDEO.md) identifies the routes
where video can be retained.

## Voicemail and conversation recordings

Give a phone its own mailbox, greeting and no-answer rule. A caller can leave
a message; you can listen, repeat or delete it from the phone card or the SIP
voicemail menu. Use DTMF from a compatible handset or ESP to navigate the menu,
and MWI to see whether that account has waiting messages.

<table>
  <tr>
    <td width="50%"><img src="docs/images/phone-cards/softphone-voicemail.png" alt="Listen to and manage messages from the phone card"/><br/><b>Your phone's messages</b></td>
    <td width="50%"><img src="docs/images/mailbox-action-dark.png" alt="Home Assistant action for phone mailbox settings"/><br/><b>Mailbox controls in HA</b></td>
  </tr>
</table>

Recordings appear in HA Media. Mailbox events and native actions let installed
HA services transcribe or deliver messages through your own automation. Enable
mailboxes only where needed; deposit, spoken navigation and forwarding are
separate choices, explained in the [voicemail guide](docs/VOICEMAIL.md).

**Conversation recording** captures a supported two-party audio call whose
media passes through HA. Start it explicitly from HA or the enabled card control;
hangup finishes the recording. Direct calls bypassing HA and conferences are
outside that recording scope. See [recording controls](docs/CALL_RECORDING.md).

### Read a voicemail as text

Use **Voicemail received** to start a native HA automation after a recording is
saved, then choose **Transcribe voicemail** and an installed speech-to-text
entity, such as Wyoming Whisper. The completed action returns the text for a
notification or another HA action. Select a language supported by that provider;
no STT service is installed or enabled automatically. The recording stays in HA
Media and keeps its unread status. Provider availability and recognition quality
remain separate from the phone call.

Follow the [native transcription recipe](docs/AUTOMATION_DIALPLAN.md#turn-a-saved-voicemail-into-a-notification)
and [provider requirements and YAML example](docs/VOICEMAIL.md#optional-transcription).

## Let Home Assistant handle reception

![Four-panel comic showing an unanswered doorbell, the Assist receptionist and a queued notification](docs/images/assist-unanswered-doorbell.png)

Route a call by presence, office hours or caller. Play a greeting, ask for a
keypad choice, ring a group, forward an unanswered call or send it to voicemail.
Build these steps with native HA triggers, conditions and actions in the normal
automation editor. Select phones and contacts by name.

For a small IVR, create an **Automation contact** named `Welcome`, then select it
as the incoming destination for the line or DID that should use the menu. Create
a callable destination named `Reception`, or replace that destination below.
Choose your own TTS entity and hallway light in the editor: `tts.piper` and
`light.hallway` are example entity IDs to replace before enabling the automation.

```yaml
alias: VoIP - Welcome menu
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Welcome
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      message: "Welcome. Enter one for Reception or one one one for the hallway light, then pause for three seconds."
  - action: voip_stack.wait_for_dtmf
    data:
      timeout: 30
      max_digits: 32
      inter_digit_timeout: 3
      terminator: ""
  - choose:
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: completed
              digits: "1"
        sequence:
          - action: voip_stack.forward
            data:
              destination: Reception
              on_failure: terminate
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: completed
              digits: "111"
          - condition: voip_stack.is_call_state
            options:
              state: in_call
        sequence:
          - action: light.turn_on
            target:
              entity_id: light.hallway
```

The greeting answers the Automation contact and finishes before collecting
digits. The native defaults allow up to 32 digits and complete a selection
after a three-second pause, with no end key required. `1` and `111` are compared
only after that completion. The light branch also checks that the call is still
active. Build the same steps visually with the
[Welcome menu walkthrough](docs/AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu).

Make an HA Assist pipeline callable as an extension. The caller can speak to
that pipeline, or an unanswered doorbell can be forwarded there. Its personality
comes from the conversation agent you configure. **Professional receptionist
and verbally abusive domestic secretary are both technically valid configurations.**

That callable HA pipeline is independent of the local wake-word Voice Assistant
on a FULL ESP. You can use both without making a phone call just to start the
satellite's normal assistant.

<img src="docs/images/automation-tts-action.png" width="640" alt="Configure a spoken greeting with a native Home Assistant action"/>

An **Automation contact** can also place a backend audio call to a reachable
ESP/SIP phone or external number through a selected trunk: wait for answer,
play TTS or HA Media, then hang up. Notifications can open the intended browser client
and answer the identified call, or decline it with an explicit action.

Start with the [automation cookbook](docs/AUTOMATION_DIALPLAN.md),
[Assist voice commands](docs/ASSIST_INTENTS.md) and
[actionable doorbell notifications](docs/AUTOMATION_DIALPLAN.md#actionable-doorbell-notification).

## Standard SIP phones, accounts and outside lines

Register a desk phone, softphone or ATA directly with HA using its own account,
or configure a static SIP destination where appropriate. Phone names and
extensions let these devices call the same rooms, services and contacts used by
HA and ESP phones. SIP signaling supports UDP and TCP.

ESP phones can use multiple named SIP accounts and select the line for a call.
The normal HA integration can manage its account through the existing ESPHome
connection; manual registered accounts also let an ESP behave as an independent
phone with a compatible PBX. See [ESP accounts and lines](docs/ESP_REGISTRATION.md)
and [classic PBX compatibility](docs/CLASSIC_PBX.md). For PCM, G.722 and Opus
configuration, see [ESP audio codecs](docs/ESP_AUDIO_CODECS.md).

The classic-PBX guide includes Asterisk and FreeSWITCH examples for ESP
firmware alongside the normal HA-managed setup.

**Named trunks** connect providers or other PBXs. Configure multiple lines,
choose a phone's preferred outgoing line, select one for an action, and control
which phones may make external calls. Registered and static authorized trunks
have separate setup choices. Internal calling does not require a provider.

Select a trunk's incoming destination from native VoIP Stack devices, their
entities or a manually entered route. A new trunk proposes the preferred HA
account. Keep it for ordinary incoming ringing, choose a different destination,
or route to an Automation contact named `Welcome` for a greeting and keypad
menu. The [Welcome recipe](docs/AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu)
collects `1`, `2` or a full extension, waits for a pause between digits and can
optionally accept `#`, all within the same call. Trunks have no automatic digit
collector. In call-handling actions, **Specific call** stays closed unless you
need manual testing or want to control a different call. Native VoIP triggers
already select their own call.

<img src="docs/images/pbx-add-trunk-menu-dark.png" width="640" alt="Add a named SIP trunk from the Home Assistant integration menu"/>

Media negotiation preserves compatible formats where possible. HA provides
supported conversion when peers need different formats, including optional
FFmpeg video conversion for otherwise incompatible routes. A JPEG ESP display
can therefore receive a supported H.264 upstream source through an appropriately
configured HA route; S3 does not need an H.264 decoder for that arrangement.

Use the [trunk guide](docs/SIP_TRUNK.md) for credentials, line selection and
external-call access, and the [video compatibility matrix](docs/SIP_VIDEO.md)
for codecs and endpoint limits.

[Caller identity and calls between PBXs](docs/TRUNK_CALLER_IDENTITY.md) covers
keeping an extension or public direct number, forcing a generic trunk caller,
and connecting two HA instances directly or through another SIP PBX. Existing
SIP accounts, named trunks and native HA range-routing automations own these
paths.

## Installation

<a id="home-assistant-through-hacs"></a>

VoIP Stack requires **Home Assistant 2026.11.1 or newer**.
The development firmware requires **ESPHome Device Builder 2026.12.0** or newer.
Use the [migration guide](docs/BREAKING_CHANGES.md) for existing device
profiles. Each profile loads its required components, including the selected
December backports. The [component compatibility reference](docs/STABILIZATION.md) lists
their sources. The earlier **VoIP Stack 2026.11.0** release retains its
Home Assistant 2026.7 and ESPHome 2026.10 requirements.

| Channel | Version | Starting point |
| --- | --- | --- |
| [Stable](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.12.0) | **2026.12.0** | Shared SIP accounts, Dashboard, popups, queues, paging, phone provisioning and coordinated firmware from `main`. |
| [Previous release](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.11.0) | **2026.11.0** | Earlier requirements and its original installation and migration guidance. |
| [Development channel](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.12.1-dev) | **2026.12.1-dev** | Optional rolling builds; use the prerelease installation guide below. |

To test a fix on the development channel, follow the [illustrated prerelease guide](#install-a-prerelease).

### Fastest start

1. Open **Settings > Marketplace**, search for **VoIP Stack** and select
   **Install** on its repository page. Restart Home Assistant if prompted.
2. Add **VoIP Stack** under **Settings > Devices & services > Add integration**.

Keep the phone or account created during setup, then use your release's controls
to create a second calling identity and add its card:

| Release | Create the second phone or account | Configure each **VoIP Stack** card |
| --- | --- | --- |
| Previous **2026.11.0** | **Add phone**, keep **Phone type** at `browser`, then complete **Home Assistant softphone**. | Choose **Home Assistant softphone** mode, then select the phone by name in **Home Assistant phone**. |
| **2026.12** | **Add SIP account** | Choose **SIP account** mode, then select the account's Device in **SIP account**. **VoIP Dashboard** uses **Calling phone** instead. |

Give each phone or account a recognizable name and optional extension. Open its
card on a separate device or browser session, allow microphone access and call
the other phone from the shared phonebook. Answer, speak in both directions,
hang up and call again.

The cards register automatically. Keep the default network settings unless
another service conflicts; see the [deployment guide](docs/DEPLOYMENT_GUIDE.md)
for containers, advertised addresses and manual installation. To receive calls
over other HA views, enable [call popups](docs/USER_GUIDE.md#receive-calls-over-other-home-assistant-views)
for an existing SIP account in each receiving browser or Companion app.

An ESP joins through the normal ESPHome integration with its matching firmware.
The Marketplace updates the integration and its bundled cards. ESP firmware
is updated separately. For the current LDAP-only directory and native call
commands, rebuild and upload matching ESP firmware and update maintained HA
packages together. Updating HA alone leaves the old native API on the device.
Follow the [ESP migration guide](docs/ESP_ENTITY_SURFACE.md) when updating a
copied configuration.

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
| Diagnose a failed call or report a problem | [Troubleshooting](docs/troubleshooting.md) · [Issue guidance](#before-opening-an-issue) |
| Explore the complete documentation | [Documentation index](docs/README.md) |

## Before opening an issue

For a report, include the installed versions, affected hardware, exact call
route, reproduction and relevant diagnostics with secrets removed. A passing
build is not proof of working audio or video; the
[testing guide](docs/TESTING_AND_DEBUG.md) explains useful evidence.

Developed and maintained by n-IA-hane, with community contributions.
[Development guidance](docs/TESTING_AND_DEBUG.md), [sponsorship](https://github.com/sponsors/n-IA-hane)
and useful bug reports help the project. Project code is [MIT licensed](LICENSE);
external components retain their own licenses.

## Install a prerelease

Home Assistant 2026.11 moved HACS into **Settings > Marketplace**. The
Marketplace offers stable releases by default. To try a fix from the
development branch, enable prereleases for **VoIP Stack**. The preview
shown here, **v2026.12.0-dev**, requires Home Assistant **2026.11.1 or newer**.

1. Sign in as an administrator and open **Settings > Marketplace**. On your
   first visit, read the notice, check **I understand the risks and agree** if
   you accept it and select **Continue**.

   ![Marketplace in Home Assistant Settings](docs/images/marketplace/settings.png)

   <details>
   <summary>First visit to the Marketplace</summary>

   ![First-visit community content notice with Continue](docs/images/marketplace/first-visit.png)

   </details>

2. Choose **Browse**, search for **VoIP Stack** and open the result by **n-IA-hane**.

   ![Marketplace search result for VoIP Stack by n-IA-hane](docs/images/marketplace/browse.png)

3. Open the three-dot menu in the upper-right corner of the **VoIP Stack**
   page and select **Include pre-releases**.

   ![VoIP Stack repository menu with Include pre-releases](docs/images/marketplace/include-menu.png)

4. Select **Include** to confirm. The repository page now shows
   **Pre-releases included**.

   ![Confirmation dialog with the Include button](docs/images/marketplace/include-confirm.png)

5. If you already have the stable release, select **Update**. Check that
   **Latest version** is the preview you want, then select **Update** in
   the dialog. For a first installation, choose **Install** instead.

   ![VoIP Stack with v2026.11.0 installed and v2026.12.0-dev available](docs/images/marketplace/update.png)

   ![Update dialog showing the installed stable version and the development version](docs/images/marketplace/update-confirm.png)

6. After an update, select **Restart Home Assistant** on the repository page.
   Choose **Restart Home Assistant** in the restart menu, then **Restart** to
   confirm. When HA is back, check the installed version on the VoIP Stack page
   and reload any open dashboard that uses its cards.

   ![VoIP Stack page asking for a Home Assistant restart](docs/images/marketplace/restart-required.png)

   ![Restart menu with Restart Home Assistant selected](docs/images/marketplace/restart-options.png)

   ![Final restart confirmation](docs/images/marketplace/restart-confirm.png)

   ![Marketplace showing the installed VoIP Stack prerelease](docs/images/marketplace/installed.png)

<details>
<summary>Choose a specific prerelease</summary>

On the **VoIP Stack** page, open the three-dot menu and select **Install
another version**. Open **Version**, choose the entry marked **Pre-release**,
then select **Install**. Restart Home Assistant if prompted.

![Repository menu with Install another version](docs/images/marketplace/version-menu.png)

![Version list showing the development release marked Pre-release](docs/images/marketplace/version-list.png)

![Install dialog with the chosen VoIP Stack prerelease](docs/images/marketplace/install.png)

</details>

<details>
<summary>Already on the dev version and testing a newer fix?</summary>

The project publishes new builds under the same dev tag, so the installed
version can still say **v2026.12.0-dev** after a fix is published. On the
**VoIP Stack** page, open the three-dot menu, select **Reinstall** and confirm
with **Reinstall**. Restart Home Assistant as in step 6.

![Installed VoIP Stack repository menu with Reinstall](docs/images/marketplace/reinstall-menu.png)

![Reinstall confirmation for the currently installed development version](docs/images/marketplace/reinstall.png)

</details>
