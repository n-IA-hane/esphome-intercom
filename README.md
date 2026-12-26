# VoIP Stack for Home Assistant and ESPHome

*Developed and maintained by n-IA-hane, with community contributions and support. [❤️ Sponsor the project](https://github.com/sponsors/n-IA-hane)*

**An independent, open-source SIP PBX running inside Home Assistant, installable through the Home Assistant Marketplace (formerly HACS).**

![VoIP Dashboard with incoming, active and held calls](docs/images/voip-dashboard-desktop.png)

_Dashboard demo showing incoming, active and held calls, presence, voicemail and Do Not Disturb._

**Create SIP accounts in Home Assistant and give each one an extension.**
Use them with dashboard cards, desk phones, apps like Zoiper or a compatible
SIP video doorbell.

**[Build your own phone with ESPHome](#esp-phones-and-full-voice-devices).**
Turn an ESP32 into a hands-free kitchen phone or a wall-mounted videophone.
With a FULL profile, the same device can play music, run timers and answer
your voice commands through Assist.

**[The PBX](#your-local-phone-system) · [ESP remote control](#use-an-esp-touchscreen-from-home-assistant) · [Doorbells and video](#answer-your-door-and-call-another-room) · [ESP phones and FULL experience](#esp-phones-and-full-voice-devices) · [Cards and popups](#cards-dashboard-and-call-popups) · [LDAP and BLF](#shared-contacts-and-live-phone-status-ldap-and-blf) · [Install](#installation)**

<a id="one-home-every-phone"></a>

## Your local phone system

![A doorbell call reaches a dashboard, ESPHome phone, SIP handset and Android phone through Home Assistant](docs/images/home-assistant-local-sip-pbx.png)

Someone presses the button at your gate. Your kitchen tablet rings.
Tap **Answer** in Home Assistant to talk to the visitor. If your door
station sends video, you see who's there as soon as you answer.

To set this up, create a **Kitchen** account with extension **101** and
select it on the tablet's phone card. [Connect your SIP door station](docs/USER_GUIDE.md#connect-a-door-station)
and set its button to call **101**.

You can [share Kitchen with a desk phone](docs/ACCOUNTS_AND_CLIENTS.md).
Both devices ring when a visitor calls. Pick up on one and the other falls silent.

## Answer your door and call another room

![Doorbell and room-to-room calling, illustrated with the project's original characters](docs/images/voip-doorbell-room-to-room.png)

Open **Office (102)** on your computer and **Kitchen (101)** on the tablet.
Dial **101** from Office and answer on the tablet. Away from home? You can
answer on your phone over mobile data using the dashboard in the Home Assistant
Companion app. Both devices need access to the same Home Assistant server.

[Set up your first call](docs/USER_GUIDE.md#your-first-call)

If the visitor is here for someone upstairs, transfer the call.
**A decent improvement over shouting "IT'S FOR YOU" through three walls.**

![Doorbell video-call demonstration in the VoIP Dashboard](docs/images/voip-dashboard-gate-demo.png)

_Dashboard doorbell-call demonstration using an illustrative gate-camera feed._

If your door station supports door release by keypad, enter the configured
code during the call to open the gate.

To change who answers during the day, use a [Home Assistant automation](docs/AUTOMATION_DIALPLAN.md#start-in-the-home-assistant-editor).
Have the doorbell ring Office during working hours and Kitchen in the evening.
You can also ring a [group](docs/USER_GUIDE.md#ring-groups) or send unanswered
calls to [voicemail](docs/USER_GUIDE.md#voicemail). For video, check that
the phones and the selected call route support it. Some groups that mix
SIP phones and browser cards carry audio only.

See the [recorded MOBOTIX door-station call](https://github.com/n-IA-hane/esphome-intercom/blob/ded4014ab83e1c73333b377e867490450afaa24b/docs/images/pbx-mobotix-video-green.png)
for a real door-station example. Its capture uses the earlier card theme.

Start with the [SIP video guide](docs/SIP_VIDEO.md) for compatible cameras,
codecs and receive/transmit directions. The [doorbell automation recipes](docs/AUTOMATION_DIALPLAN.md)
cover ringing, notifications, forwarding and what to do when nobody answers.

## ESP phones and full voice devices

You're listening to music in the kitchen when the doorbell rings.
Answer on the ESP32 beside you, see the visitor on its display and talk
hands-free. Hang up and the music resumes.

**[Choose your board and firmware](yamls/README.md#how-to-use)**

- **Room phone.** A supported ESP32 with a microphone and speaker lets you
  call another room or receive a paging announcement hands-free.
- **Videophone.** A supported display shows the visitor. Add a compatible
  camera for two-way video.
- **Phone and voice assistant.** Choose a **FULL** profile for calls, Assist,
  Micro Wake Word, music, spoken announcements, timers and optional Sendspin.
  Choose **VoIP-only** for a dedicated phone.

When you [add the phone through ESPHome](docs/USER_GUIDE.md#add-an-esphome-phone)
with a standard VoIP profile, VoIP Stack automatically creates a SIP account
and links the ESP under **Physical phones**. You can call it by name right away.

Want the ESP to answer another number? In **Settings > Devices & services >
VoIP Stack**, open an existing SIP account or choose **+ SIP account** to
create one with a different name. Under **Physical phones > Add**, select
your ESP and save. You can [move the phone](docs/USER_GUIDE.md#move-an-esphome-phone-to-another-sip-account)
or [keep both lines](docs/USER_GUIDE.md#keep-two-sip-accounts-on-the-same-esp).

<img src="docs/images/esp-phone-picker.png" width="420" alt="Selecting Kitchen ESP in the SIP account editor">

[See which phones can share an extension](docs/ACCOUNTS_AND_CLIENTS.md) or
[assign a person](docs/USER_GUIDE.md#assign-a-person-to-a-sip-account).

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

**Raven** is the default on FULL assistant displays. She moves while idle,
listening, thinking and replying. Select `ai_avatar: n-IA-hane` in your device
substitutions to switch characters. Only the chosen character and display
size are built into the firmware.

[LVGL Media](https://github.com/n-IA-hane/esphome-lvgl-media) plays the
prepared MJPEG clips offline. Round displays use a circular crop. Both P4
orientations use square clips. See [avatar settings](yamls/README.md#choose-an-assist-avatar)
for previous themes and custom GIFs.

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

**Barge-in** lets you interrupt a spoken reply by saying the wake word.
On some devices this becomes much less reliable with both volume controls
at 100%. If you have to repeat yourself, [try lowering Master Volume one step](packages/README.md#barge-in-at-high-volume).

P4 videophone profiles provide camera and receive-display paths. S3 camera
transmission and JPEG receive display are separate capabilities: reception
requires the matching display/renderer package, and S3 does not decode H.264.
HA can convert a supported upstream video format when the selected route needs it.

Use the [device guide](yamls/README.md), [feature selection](packages/README.md)
and [supported hardware](#supported-hardware) to choose the exact board and
applications. The [FULL display guide](docs/DEPLOYMENT_GUIDE.md#full-display-examples)
and [audio guide](docs/ESPRESSIF_COMPONENTS.md) cover presentation and audio choices.

### Audio best practices for calls and Assist

The YAML gains are starting points. Two units with the same board can need
different settings because the enclosure, speaker, mounting and distance to
your mouth change what reaches the microphone. Keep a separate profile for
each device and check the values it actually restores after a restart.

If Assist understands you but callers say you sound distant, try **VoIP TX Gain**
first. If you have to shout over music, turn **Master Volume** down one step
and try again. Both changes leave the microphone calibration intact.

On the Waveshare S3 Box V2, open the ESP device in Home Assistant or
**Options** on the FULL display. The table uses the Home Assistant names.
On the display, look under **Audio** for the shared controls and **VoIP**
for the call microphone.

| Control | What changes |
| --- | --- |
| **Microphone Gain (pre-processing)** | **Microphone input gain** on the display. The ES7210 preamplifier changes the level of the physical microphones before digitization and echo cancellation. Raising it also amplifies room noise and sound from the nearby speaker. Clipping here affects wake words, Assist and calls. |
| **AEC Reference Gain** | Sets the input level of a separate electrical copy of speaker playback. The echo canceller uses it to distinguish playback from your voice. A weak or distorted reference can leave audible echo. This slider leaves speaker loudness unchanged. |
| **Auto Gain Control** | **Automatic gain** on the display. The audio front end (AFE) adjusts speech level as you move closer or farther away. Compare it on and off if background noise rises between words or your voice changes volume abruptly. Box V2 AFE defaults to off. Standalone echo cancellation (AEC) omits this switch. |
| **Mic Gain** | **Software microphone gain** on supported phone profiles without Assist. It scales the processed microphone signal before distribution. FULL with voice keeps this stage at unity. Digital gain also raises residual noise and cannot recover clipped speech. |
| **VoIP TX Gain** | Enabled by default on FULL with voice and VoIP, optional on other profiles. Changes only the audio you send to the other party, whether you placed or answered the call. The range is -20 to +20 dB in 1 dB steps. A +6 dB change roughly doubles signal amplitude. At +20 dB it is ten times as high, including residual echo and noise. At 0 dB the signal passes unchanged. Wake word detection, Assist, echo cancellation and incoming audio keep their levels. |
| **Master Volume** and media player volume | Master controls the whole speaker, including incoming calls and calibration sounds. **Playback volume** on the display controls the media player, including music and spoken Assist replies. Lower playback volume if the caller sounds right but the music is too loud. |

**Check the saved values first.** The [Box V2 board profile](packages/audio/profiles/waveshare-s3-box-v2-common.yaml)
starts the microphones at 0 dB and the reference at 24 dB. The device restores
saved gains and Master Volume after a restart. Changing a YAML default and
reflashing can leave an earlier adjustment in effect. Check the value the
device reports after moving a slider. The codec accepts discrete gain settings.

If your firmware includes the [level sensors](packages/diagnostics/tdm_levels.yaml),
compare **Primary microphone input level** and **Secondary microphone input level**
with **AFE output level** while speaking. The meters show signal level in dBFS.
A reading of -20 dBFS is louder than -40 dBFS. The gain sliders show how much
you amplify or attenuate the signal in dB. A 0 dB gain setting leaves it unchanged.
These meters average samples, so a brief overload can escape the display.

#### Tune one control at a time

1. Write down both volumes, the gains and the processing switches. From your
   usual spot, say the wake word five times in a quiet room. Ask the same short
   question each time and count successful wakes and correct answers separately.
   Make an audio call and ask the other person to listen to a fixed sentence.
2. If speech is weak across all three tests, try raising microphone input gain
   by 3 dB, for example from 0 to 3 dB. Repeat with a louder voice. Back off
   if consonants sound harsh or break up. If only the caller hears a quiet
   voice, try +2 dB of VoIP TX gain from 0 dB instead. These are comparison
   steps. Keep the lowest gain that gives clear speech at your usual distance.
3. Replay the same few seconds of music, then a passage with overlapping voices.
   Leave the player fixed. Try lowering Master Volume by five percentage points
   if wake words get lost. If callers hear themselves, check **Echo Cancellation**
   and, where available, **Playback reference level**. It should rise with
   playback. Compare a 3 dB reference change only if the signal is weak or
   overloading. Raise it for a weak signal and lower it for overload.
4. If you enabled the optional [wake filter](packages/README.md#optional-wake-filter-on-box-v2-full),
   it uses both microphones and the reference specifically for Micro Wake Word.
   Changing either hardware gain makes detection fall back to the regular
   processed microphone. Restore the calibrated pair or recalibrate once the
   gains are settled. End calls, Assist and playback first. Calibration plays
   two test sounds. Wait for **Calibrated**. If you see **Clipping**, lower
   Master Volume and repeat.
5. Test the combination you actually use. Start the same music, ask Assist a
   question over it and have someone call while the spoken reply is playing.
   Answer and talk over the other person's speech. Check that both of you
   remain intelligible, note which streams get quieter or pause, then hang up
   and check playback and wake word detection again. Repeat from the same
   position after each change. Keep the previous setting if the result gets worse.

## Use an ESP touchscreen from Home Assistant

The phone is upstairs. You are on the sofa. Open **ESP mirror**, swipe up
to reach Contacts, tap **Phonebook** and hold a name to choose an extension
or a mobile number. The phone gets the gesture and sends back its screen.

<p align="center">
  <img src="docs/images/phone-cards/esp-mirror-remote.gif" width="430" alt="ESP mirror demo. A swipe opens Contacts, a tap opens Phonebook and a long press reveals Alex's extension and mobile number.">
</p>

*Demo with the real card, WS3 captures and an ESPHome display simulation
using fictional contacts. No call is placed.*

[Set up remote control](docs/USER_GUIDE.md#control-the-esp-from-a-dashboard)
with the screenshot and touch components. Use **Refresh now** for a single
frame, or turn on **Live** to follow changes. In live mode the ESP sends a
new image only when the picture changes. The classic call controls remain
available with remote control turned off.

**Have an LVGL display without a phone?** [ESP Remote Desktop](https://github.com/n-IA-hane/esphome-lvgl-touch)
is a standalone Home Assistant card. It combines the same LVGL pointer input
with [ESPHome Screenshot](https://github.com/n-IA-hane/esphome-screenshot/tree/dev).
Existing ESP mirror users can keep their card and the optional
[touch package](packages/diagnostics/touch.yaml).

## Contacts in the Home Assistant sidebar

VoIP Stack adds **Contacts** to the left sidebar for Home Assistant administrators.
On a phone, open the menu at the top left. The page is called **Contacts and extensions**.

Use **Add contact** for a person or business you call. Use **Import** for
an existing address book or **Sources** to keep a connected one in sync.
To give someone an extension, link their contact to a SIP account.
Choose **Set up a phone or service** to register a handset or configure a queue
in the VoIP Stack integration.

<img src="docs/images/contacts-sidebar.png" width="100%" alt="Contacts selected in the Home Assistant sidebar, with people and numbers above extensions and services">

Look at **Courier**. The eye says **Everyone**, so anyone can find the
number in **Phonebook**. The star says **1 of 2** because only one of the
two accounts has it in **Favorites**. Select the star to see which one.

[Manage contacts and visibility](docs/CONTACT_SOURCES.md) · [Organize Favorites](docs/DIALING_CONTACTS.md#choose-which-contacts-get-shortcuts)

## Cards, dashboard and call popups

Select the SIP account you want to call from in the card editor. A browser
uses its own microphone, speaker and camera. An ESP mirror controls the
physical phone, which keeps using its own audio hardware.

There are **two Lovelace card types**. The compact card has three modes, while
the Dashboard combines the selected phone with the shared extension overview.
The optional popup presents an existing SIP account over other HA views.

| View | What it is for |
| --- | --- |
| Compact card, `sip_account` | Talk from a browser, tablet or Companion app using an existing SIP account. |
| Compact card, `esp_mirror` | Use the call controls or [operate the ESP touchscreen](#use-an-esp-touchscreen-from-home-assistant). |
| Compact card, `phonebook` | Browse shared contacts without adding another phone. |
| VoIP Dashboard | See extension activity, contacts and call controls for the selected SIP account or ESP phone. |
| Global call popup | Receive and control calls on an existing SIP account while using another HA view. |

Open **Phonebook** on a card and select the star beside a number to add it
to **Favorites**. The star changes just that number for the current SIP
account. New shared favorites still appear.

The Dashboard, SIP account card and updated ESP display use the same order.
[Compatible desk phones](docs/PHONE_PROVISIONING.md#follow-an-accounts-favorites)
can use it for their programmable keys too.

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

### Give your home assistant and your receptionist different numbers

Dial **403** to tell your home assistant to turn off the kitchen lights.
At the same time, a customer can ask **Reception** on **404** for Sales.
Reception can put them through to **205**. The kitchen lights are safe.

**Only want a receptionist? One voice assistant is enough.** If you already
use Assist at home, keep it and add a second voice assistant for Reception.
Both can use the same AI model and voice. Give Reception its own conversation
agent so you can limit it to phone calls and approved transfers.

In **VoIP Stack > Add telephone assistant**, choose the voice assistant and
give it an unused extension. Try the number internally before routing outside
calls to it. Your ESP wake word keeps working as usual.

If Alex does not answer, Reception can offer to [take a message for
Alex](docs/ASSIST_INTENTS.md#check-availability-and-take-a-message).
Choose which accounts the receptionist can check or send callers to.
Phone availability, presence and voicemail are independent options.

[Set up both roles and test a transfer](docs/ASSIST_INTENTS.md#do-i-need-two-voice-assistants)

<img src="docs/images/telephone-assistant.png" width="390" alt="Reception on 404 with Sales desk and SalesMail as approved destinations">

### Route calls with a keypad menu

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

### Play a greeting or place an announcement call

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

### Provision a desk phone at the office or at home

Select **Open provisioning** after saving a [desk phone](docs/PHONE_PROVISIONING.md#dhcp-and-manual-provisioning) or **Visit** on its
device page. When both links are available, you can copy either one without
editing the phone in Home Assistant. Set an HTTPS Internet URL in
**Settings > System > Network** for the private link. PnP and DHCP use the
shared phone address or Home Assistant's local address.

| Phone location | Select | Example for a MAC-based profile |
| --- | --- | --- |
| Same LAN as Home Assistant | **Copy local URL** | `https://ha.lan/api/voip/001122334455.cfg` |
| Remote or moving between networks | **Copy Internet URL** | `https://pbx.example.org/api/voip/<token>/001122334455.cfg` |

The short local link needs a direct connection and an IP verified against
the configured host or a unique DHCP lease. Copy the full private HTTPS URL with its token once and keep it when
you bring the phone back. Both networks must resolve the domain, accept the
certificate and reach the complete path. With a reverse proxy, preserve
the path and original HTTPS scheme. Configure trusted proxies in Home
Assistant and keep tokens out of logs and caches. SIP registration and
media connectivity are separate from downloading the configuration.

ESP phones can use multiple named SIP accounts and select the line for a call.
Home Assistant manages its lines over the existing ESPHome connection.
You can also configure a line on another PBX directly on the phone. See [ESP accounts and lines](docs/ESP_REGISTRATION.md)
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
Building the ESP firmware requires **ESPHome Device Builder 2026.12.0** or newer.
Use the [migration guide](docs/BREAKING_CHANGES.md) for existing device
profiles. Each profile loads its required components, including the selected
ESP-IDF compatibility fixes. The [component compatibility reference](docs/STABILIZATION.md) lists
their sources. The earlier **VoIP Stack 2026.11.0** release retains its
Home Assistant 2026.7 and ESPHome 2026.10 requirements.

| Channel | Version | Starting point |
| --- | --- | --- |
| [Stable](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.12.2) | **2026.12.2** | The complete Contacts panel, live speaker announcements, ESP caller photos and multiple SIP accounts per handset. |
| [Previous release](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.12.1) | **2026.12.1** | Voicemail transcription, two-way paging, CardDAV and coordinated firmware from `main`. |
| [Development channel](https://github.com/n-IA-hane/esphome-intercom/releases) | When available | See the prerelease guide below for testing upcoming changes. |

To test a fix on the development channel, follow the [illustrated prerelease guide](#install-a-prerelease).

### Fastest start

For browser calls, open Home Assistant over HTTPS with a certificate your
device trusts. Allow microphone access on each browser. A phone using
[remote SIP registration](docs/ACCOUNTS_AND_CLIENTS.md#sip-phones-over-the-internet)
uses a separate network connection.

1. Open **Settings > Marketplace**, search for **VoIP Stack** and select
   **Install** on its repository page. Restart Home Assistant if prompted.
2. Add **VoIP Stack** under **Settings > Devices & services > Add integration**.

Keep the phone or account created during setup, then use your release's controls
to create a second calling identity and add its card:

| Release | Create the second phone or account | Configure each **VoIP Stack** card |
| --- | --- | --- |
| Previous **2026.11.0** | **Add phone**, keep **Phone type** at `browser`, then complete **Home Assistant softphone**. | Choose **Home Assistant softphone** mode, then select the phone by name in **Home Assistant phone**. |
| **2026.12** | **+ SIP account** | Choose **SIP account** mode, then select the account's Device in **SIP account**. **VoIP Dashboard** uses **Calling phone** instead. |

For your first call, open **Office (102)** on your computer and **Kitchen (101)**
in the Companion app on your phone. Allow microphone access on both. Call
**101** from the computer and press **Answer** on the phone.

**Using one computer?** Open Office in Chrome and Kitchen in Firefox.
A browser tab handles one call at a time. Switching dashboard views in the
calling tab keeps the call active, so you cannot answer it there.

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
development branch, enable prereleases for **VoIP Stack**. The screenshots
show a previous update. Check the version and requirements on the release you choose.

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
version can stay the same after a fix is published. On the
**VoIP Stack** page, open the three-dot menu, select **Reinstall** and confirm
with **Reinstall**. Restart Home Assistant as in step 6.

![Installed VoIP Stack repository menu with Reinstall](docs/images/marketplace/reinstall-menu.png)

![Reinstall confirmation for the currently installed development version](docs/images/marketplace/reinstall.png)

</details>
