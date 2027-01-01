# VoIP Stack for Home Assistant and ESPHome

*Developed and maintained by n-IA-hane, with community contributions and support. [❤️ Sponsor the project](https://github.com/sponsors/n-IA-hane)*

**The doorbell rings. You see the visitor on the kitchen tablet. They're here for someone upstairs, so you transfer the call.** A decent improvement over shouting "IT'S FOR YOU!" through three walls.

VoIP Stack is an independent, open-source SIP phone system (PBX) that runs inside Home Assistant. Give a room or a person an extension. Answer on a dashboard, a desk phone, a SIP app or an ESPHome device you built yourself. Calls between your own phones need no provider.

**[Install](#install) · [First call](#make-your-first-call) · [Cards](#cards-dashboard-and-call-popups) · [Contacts](#one-phonebook-different-favorites) · [Office calls](#run-it-like-an-office-pbx) · [ESP phones](#build-a-phone-with-esphome) · [ESP mirror](#use-an-esp-touchscreen-from-home-assistant) · [Hardware](#supported-hardware) · [Guides](#find-the-task-you-need)**

<picture>
  <source media="(max-width: 700px)" srcset="docs/images/quick-contacts-dashboard-mobile.png">
  <img src="docs/images/quick-contacts-dashboard.png" width="100%" alt="Studio sees the front door ringing Raven, n-IA-hane talking to Support with a customer on hold, and Kitchen available. Raven's tile offers Pick up.">
</picture>

**Raven's phone is ringing upstairs.** Tap **Pick up** on the blue tile to answer the door from Studio.

On a smaller screen, the **SIP account** card keeps your favorites in the same order. Choose a name and press **Call**. When Raven calls back, you'll recognize that face.

<p align="center">
  <img src="docs/images/phone-cards/sip-favorites.png" width="350" alt="Studio's SIP card with Favorites open. Raven and n-IA-hane have portraits, followed by Kitchen, Open Gate and Announcements.">
  <img src="docs/images/phone-cards/raven-calling-studio.png" width="350" alt="Incoming call from Raven on extension 102 with the caller photo between Answer and Decline.">
</p>

*Home Assistant with Frosted Glass Dark and fictional calls. Browsers that support pictures in the Favorites menu show the contact photos there too.*

<a id="one-home-every-phone"></a>

## Your local phone system

Give **Kitchen** the number **101**. Open its phone card on a tablet and register a desk phone with the same account. Dial **101** and both ring. Answer on either one and the other falls silent.

![Human contact is overrated. Automate it. A courier rings the doorbell. Raven answers on the dashboard while n-IA-hane sips coffee. ESPHome, Android and SIP phones share the same PBX.](docs/images/home-assistant-local-sip-pbx.png)

An extension belongs to a SIP account. You choose which devices answer it. You can try the whole setup with two browsers. [Try it now](#make-your-first-call) or [connect a desk phone](#connect-desk-phones-and-outside-lines).

<a id="what-you-can-do"></a>
<a id="answer-the-door"></a>

## Answer your door and call another room

![A courier rings at the gate. The kitchen answers the video call, then calls the office upstairs.](docs/images/voip-doorbell-room-to-room.png)

**At the door.** Give your [SIP door station](docs/USER_GUIDE.md#connect-a-door-station) a destination. Call Kitchen directly or ring a group so the first person who answers gets the visitor. For video, first turn on **Enable SIP video for browser clients** under **Reconfigure > General settings**. On a compatible call the picture then appears as soon as the door station sends it. Leave **Send Camera** off to keep your side private. If your door station supports keypad release, open **Keypad** during the call and enter its configured code.

**Between rooms.** Dial **Office (102)** from the kitchen tablet. Answer at your computer upstairs, or take the call on your phone over mobile data in the Home Assistant Companion app. Both need access to the same Home Assistant server.

**Away for the afternoon?** Have the doorbell ring Office during working hours and Kitchen in the evening. If nobody answers, let the visitor [leave a message](#voicemail-and-conversation-recordings). Some combinations of browsers and SIP phones in a group carry audio only.

[See which routes carry video](docs/SIP_VIDEO.md#capability-matrix) · [Share one number across devices](docs/USER_GUIDE.md#share-one-account-across-your-phones) · [See a real MOBOTIX door call in an earlier card](https://github.com/n-IA-hane/esphome-intercom/blob/ded4014ab83e1c73333b377e867490450afaa24b/docs/images/pbx-mobotix-video-green.png)

<a id="installation"></a>
<a id="home-assistant-through-hacs"></a>

## Install

You need **Home Assistant 2026.11.1** or newer. You can make your first call without buying hardware or signing up with a phone company.

1. Open **Settings > Marketplace** (formerly HACS), find **VoIP Stack** and choose **Install**. Restart Home Assistant.
2. Open **Settings > Devices & services > Add integration**, select **VoIP Stack** and finish setup. The dashboard cards register automatically.

<a id="install-a-prerelease"></a>

The Marketplace installs the stable release, the right choice for a first installation. To try changes before they are released, follow the [preview guide](docs/INSTALL_PRERELEASE.md). An update includes the cards. Restart Home Assistant and reload the dashboard after it. Update ESP firmware separately. [Deployment guide](docs/DEPLOYMENT_GUIDE.md) · [Release notes](https://github.com/n-IA-hane/esphome-intercom/releases)

> [!IMPORTANT]
> **Browser calls need HTTPS.** Use an address with a certificate your devices trust. A dashboard can open over plain HTTP on your LAN while the browser blocks its microphone.

<a id="fastest-start"></a>

## Make your first call

You can try this with just a computer and a phone, or two different browsers on one computer.

On one computer, open Kitchen in Firefox and Office in Chrome. Switching views in the same tab keeps the current call open, so you need a second browser to answer it.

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

Cards use your Home Assistant login. Keep the generated SIP password for registering a desk phone or a softphone. [Illustrated first call](docs/USER_GUIDE.md#your-first-call) · [Troubleshoot audio](docs/USER_GUIDE.md#when-something-goes-wrong)

<a id="call-from-any-dashboard"></a>
<a id="a-home-assistant-softphone"></a>

## Cards, dashboard and call popups

Your browser becomes a phone. Put one on the kitchen tablet, one on your desk and one in the Companion app. The cards come with the integration, so there is nothing else to download or register.

| I want to… | Use | The sound comes from |
| --- | --- | --- |
| Make and answer calls as one extension | [**VoIP Stack Card**](#the-phone-card) in **SIP account** mode | This device |
| Watch every phone and take calls for others | [**VoIP Dashboard**](#the-dashboard) | The **Calling phone** you choose |
| Answer from any Home Assistant page | [**Call popups**](#the-call-popup) | This device |
| Use an ESP phone from another room | **VoIP Stack Card** in [**ESP mirror** mode](#use-an-esp-touchscreen-from-home-assistant) | The ESP |
| Keep the contacts beside other cards | **VoIP Stack Card** in **VoIP phonebook** mode | No calls, contacts only |

**To add one,** open a dashboard, select the pencil and **Add card**, then search for **VoIP**. Choose the account in the card's settings and save. You can put the same account on several devices.

<a id="the-phone-card"></a>

### The phone card

One card is one extension. Here Studio (101) goes through a normal day.

<table>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-ready.png" width="100%" alt="Phone card ready to call Raven, with keypad, voicemail and options below"><br><b>Ready.</b> The list holds your favorites. <b>Phonebook…</b> at the end opens everyone else. Pick a name and press <b>Call</b>.</td>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-incoming.png" width="100%" alt="Incoming call from Raven with a portrait between Answer and Decline"><br><b>Someone calls.</b> You see the photo, name and number before you answer.</td>
  </tr>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-in-call.png" width="100%" alt="Call with Raven with microphone, Hold, keypad, voicemail, park, transfer and options"><br><b>Talking.</b> The microphone button mutes you. <b>P</b> parks the call, the handset with an arrow transfers it. The red button hangs up.</td>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-on-hold.png" width="100%" alt="Raven on hold with a Resume button"><br><b>On hold.</b> Raven hears a short tone every ten seconds and can't hear or see you. <b>Resume</b> brings you back.</td>
  </tr>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-transfer.png" width="100%" alt="Transferring Raven to Kitchen"><br><b>Transfer.</b> Choose who should take over and press <b>Transfer</b>. Press the arrow again if you change your mind.</td>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-parked.png" width="100%" alt="Raven parked in slot 701 with a Resume 701 button"><br><b>Park.</b> Need to change rooms? Raven waits on <b>701</b>. Dial 701 from any phone, or tap <b>Resume 701</b> on a card.</td>
  </tr>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-missed.png" width="100%" alt="In a call with Raven, with a note that n-IA-hane called meanwhile"><br><b>Already talking?</b> The second caller leaves a note on the card. You can also send busy calls to another phone or voicemail.</td>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-voicemail.png" width="100%" alt="Two voicemail messages with caller, time and transcript"><br><b>Voicemail.</b> Read the message if speech-to-text is set up, or press play. The red badge counts the new ones.</td>
  </tr>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-video.jpg" width="100%" alt="Video from the front door with a courier, and all call buttons in the bar below"><br><b>Video.</b> When the door station sends a picture, it starts by itself. Every button stays in the bar.</td>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-keypad.jpg" width="100%" alt="Keypad over the front door video during the call"><br><b>Open the gate.</b> During a call the keypad sends tones (DTMF). Before a call it dials.</td>
  </tr>
</table>

The slider icon opens **Options**. The top part belongs to this browser or to the account, and **Call routing** decides where a call goes when you can't take it.

<table>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/card-options.png" width="100%" alt="Card options with Do Not Disturb, ringtone, media devices, groups and call routing"></td>
    <td width="50%" valign="top">
      <b>This browser remembers</b><br>
      Ringtone, microphone, speaker, camera and <b>Audio codec</b>. Keep <b>PCM 48 kHz</b> for uncompressed voice or try <b>Opus 48 kHz</b> to use less mobile data. Compatible browsers can switch devices during a call.<br><br>
      <b>Every phone on the account shares</b><br>
      <b>Do Not Disturb</b>, <b>Auto Answer</b>, voicemail, the favorites list, groups and queues.<br><br>
      <b>Call routing</b><br>
      <img src="docs/images/phone-cards/softphone-routing.png" width="100%" alt="Four forwarding rules: always, busy or Do not disturb, unavailable and unanswered">
    </td>
  </tr>
</table>

<details>
<summary>How do the cards and SIP phones exchange audio?</summary>

VoIP Stack starts a separate audio process with Home Assistant. During a call, the card can send voice directly to that process over WebRTC. If the direct connection fails, the card can still use Home Assistant's WebSocket.

Each phone negotiates its own format. For example, an ESP can play 48 kHz audio and send microphone audio at 16 kHz. The engine can forward compatible packets unchanged, split or combine them, or convert the audio when needed. [Audio paths and codec settings](docs/ACCOUNTS_AND_CLIENTS.md#call-audio)

</details>

<a id="the-dashboard"></a>

### The dashboard

This is the view for a wall tablet or a reception desk. You see the whole phone system at a glance, and one tap calls.

<picture>
  <source media="(max-width: 700px)" srcset="docs/images/phone-cards/dashboard-tour-mobile.jpg">
  <img src="docs/images/phone-cards/dashboard-tour.jpg" width="100%" alt="VoIP Dashboard of Studio with nine numbered areas, explained in the table below">
</picture>

| | What it shows | What you can do |
| :---: | --- | --- |
| **1** | **Your phone.** Calls start and arrive here. | Pick it under **Calling phone** in the card settings. A SIP account talks through this browser. An ESP uses its own microphone and speaker. |
| **2** | Voicemail with its unread count, keypad and options | The same tools as the phone card |
| **3** | **Blue: ringing,** with the name of who is calling | **Pick up** answers that call from your phone |
| **4** | **Red: in a call,** with the name of the other person | Tap for the call's details |
| **5** | **Green dot: available.** A grey tile is offline. | Tap to call |
| **6** | **Amber: calling** someone who hasn't answered yet | Tap for the call's details |
| **7** | Services such as **Open Gate** or **Announcements** | Tap to start the [automation](#let-home-assistant-handle-reception) behind it |
| **8** | People and companies with an outside number | Tap to call through your provider |
| **9** | **Phonebook** | Search everyone who isn't in your favorites |

A call for you appears at the top, even if you had scrolled down. While you talk, the microphone, **Hold**, **P** and transfer stay at the bottom of the screen.

<table>
  <tr>
    <td width="50%" align="center" valign="top"><img src="docs/images/phone-cards/dashboard-incoming.jpg" width="300" alt="Dashboard on a phone with an incoming call from Raven at the top"><br><b>Raven is calling you</b></td>
    <td width="50%" align="center" valign="top"><img src="docs/images/phone-cards/dashboard-in-call.jpg" width="300" alt="Dashboard on a phone during a call, with the call buttons at the bottom"><br><b>You're talking to Raven</b></td>
  </tr>
</table>

For a full screen like this, use a **Panel (single card)** view. The tiles follow [your own favorites](#one-phonebook-different-favorites) and their order. Want a gate on **Open Gate** and a stove on **Kitchen**? [Choose the icon in Home Assistant](docs/DIALING_CONTACTS.md#choose-an-icon).

<a id="the-call-popup"></a>

### The call popup

You're turning off the lights when the doorbell rings. The call opens on top of the page you're on.

<table>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/popup-ringing.jpg" width="100%" alt="Front door ringing in a popup over a Home Assistant dashboard"><br><b>It rings over any page.</b></td>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/popup-video.jpg" width="100%" alt="Front door video in the popup"><br><b>Answer and look outside.</b></td>
  </tr>
  <tr>
    <td width="50%" valign="top"><img src="docs/images/phone-cards/popup-minimized.jpg" width="100%" alt="The call reduced to a small bar with timer and red handset, over the dashboard"><br><b>Keep talking while you open the gate.</b> <b>X</b>, <b>Esc</b> or <b>Back</b> shrink the call to a small bar. Tap it to return. The red handset hangs up.</td>
    <td width="50%" align="center" valign="top"><img src="docs/images/phone-cards/popup-video-mobile.jpg" width="230" alt="The same popup on a phone"><br><b>The same on your phone.</b></td>
  </tr>
</table>

Turn it on once on every device that should ring:

1. On that device, open the phone card or Dashboard and choose **Options > Call popups**.
2. Select the account and tick **Receive call popups on this device**.
3. Choose **Popup size**. **Standard** suits a phone, **Large** a computer and **Full screen** a wall tablet. Save.

<p align="center">
  <img src="docs/images/phone-cards/popup-options.png" width="360" alt="Call popup settings for Studio with the three popup sizes">
</p>

To hold, park or transfer, open a view with the phone card or Dashboard. The call follows you there.

**What if Home Assistant is closed?** A phone puts a browser to sleep, so the page can't ring by itself. An [actionable notification](docs/USER_GUIDE.md#notify-a-phone-when-the-dashboard-is-closed) can wake it and open the call. The optional [Companion Phone build for Android](docs/USER_GUIDE.md#android-incoming-calls) rings like a normal incoming call, with audio.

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
    <td width="50%" align="center"><img src="docs/images/quick-contacts-phonebook.png" width="350" alt="The phone card lists Paige Turner's mobile and work numbers. The work number has a star and Undo is above the search."><br><b>Phone card</b><br>Choose a number, then press <b>Call</b>.</td>
    <td width="50%" align="center"><img src="docs/images/phonebook-numbers.png" width="330" alt="Dashboard search for Harbour Library with a phone icon beside each number"><br><b>Dashboard</b><br>The handset icon calls that number immediately.</td>
  </tr>
</table>

Want a directory beside your lights and cameras? Choose **VoIP phonebook** on a separate card. You can look up a number there without adding another phone or opening a microphone.

### Choose favorites once

Every SIP account has one list of favorites. Its phone card, the Dashboard, its ESP phones and [compatible desk phone keys](docs/PHONE_PROVISIONING.md#follow-an-accounts-favorites) show the same list in the same order.

1. **Add an account.** Your phones and services are already in **Favorites**. Drag, remove or add before you save.
2. **Tap a star in Contacts.** Choose which accounts keep the courier at hand. Everyone else can still look it up.
3. **Let a desk phone follow.** Its keys show the account's list. Add a key for the gate and it stays on that phone only.

<p align="center">
  <img src="docs/images/account-favorites.png" width="260" alt="The Favorites list of a new SIP account with handles to reorder, a pencil and a bin on every row">
  <img src="docs/images/quick-contacts-assign.png" width="260" alt="Courier has a star only for Reception. Office, Laptop, Kitchen and Workshop can find it in Phonebook.">
  <img src="docs/images/phone-keys-favorites.png" width="260" alt="The keys of a desk phone list the favorites of Reception and one key marked This phone only">
</p>

Change the order later in the phone card's **Options > Favorites** or in the account. Change lines on a shared ESP and you get the other account's list.

[Manage contacts and visibility](docs/CONTACT_SOURCES.md) · [Choose numbers and shortcuts](docs/DIALING_CONTACTS.md) · [Put the directory on an LDAP phone](docs/LDAP_PHONES.md)

### See who's calling

<img src="docs/images/phone-cards/raven-incoming-call.png" width="100%" alt="Raven calling a desk phone. Mina is available, Igor is on a call and Victor's phone is ringing.">

*Illustration of a SIP desk phone generated with AI. Photos, key labels and indicator colors depend on the handset and its configuration.*

Raven's calling. Mina can take it, Igor is busy, and the gate can wait. Link a Home Assistant person or upload a picture in **Contacts**. A compatible handset can show the [caller's photo](docs/LDAP_PHONES.md#contact-photos) while ringing. Busy Lamp Field (BLF) keys show the status of colleagues you monitor.

### What stays in the directory when a phone goes offline?

The contact stays put. You can still look up the person's other numbers. Three separate services keep a desk phone up to date.

| On the phone | Where it comes from |
| --- | --- |
| Names and numbers | [LDAP](docs/PHONEBOOK_PROTOCOL.md) supplies the shared directory to compatible SIP and ESP phones. |
| A light beside a colleague's name | [BLF and presence](docs/USER_GUIDE.md#busy-lamps-on-sip-phones) tell you whether the extension is ringing, busy or available. |
| A new message light or count | A message waiting indicator (MWI) follows the mailbox of the signed-in account. [Open voicemail](docs/VOICEMAIL.md) to hear the message. |

## Run it like an office PBX

A customer asks for Sales. The person you need is on another call, the courier is at the door and the only free phone is in the next room.

![An office receptionist answering a desk phone beside a Home Assistant switchboard](docs/images/voip-stack-office.png)

**You're covering Reception.** The courier rings the bell. **Front Door** turns orange and Raven's tile turns blue. You can see who's calling and whose phone is ringing. n-IA-hane is talking to the workshop, Mina is free and Victor is offline.

<picture>
  <source media="(max-width: 700px)" srcset="docs/images/phone-cards/reception-pickup-mobile.png">
  <img src="docs/images/phone-cards/reception-pickup.png" width="100%" alt="Reception dashboard with four live extension states, Pick up on Raven, two queues, a ring group, a conference, the door station, Open Door, an outside number and the phonebook.">
</picture>

Press **Pick up** on Raven's tile. You're talking to the visitor. Raven's phone stops ringing and the workshop call carries on.

<details>
<summary>See the same desk after pickup</summary>

<picture>
  <source media="(max-width: 700px)" srcset="docs/images/phone-cards/reception-connected-mobile.png">
  <img src="docs/images/phone-cards/reception-connected.png" width="100%" alt="Reception is now in a call with Front Door. Raven is available again and n-IA-hane is still talking to Workshop.">
</picture>

*We tried this in an isolated Home Assistant setup with a browser at Reception and SIP software phones. We checked audio both ways. The names and numbers are fictional.*

</details>

**Sales Queue** and **Support Queue** sit alongside your colleagues. Step away for lunch? Pause your queue membership in the phone card's settings. **Courier** dials a saved outside number through a provider line. To make **Open Door** work, connect that [automation contact](docs/AUTOMATION_DIALPLAN.md#automation-contacts) to your lock in Home Assistant.

<a id="put-the-caller-through"></a>
<a id="park-here-continue-over-there"></a>
<a id="answer-another-ringing-phone"></a>

### Transfer, park and pick up

| What just happened? | What to do |
| --- | --- |
| You need a moment to find an order | Press **Hold**. The caller waits while you check. Press **Resume** on the same account. |
| The caller needs a colleague | Press **Transfer call**, choose the destination and press **Transfer**. To introduce the caller first, use attended transfer on a compatible handset. |
| You need to continue in another room | Press **P** to park an audio call. Read the slot the PBX gives you, for example **701**, then dial **701** on the other phone. |
| Kitchen is ringing and you're in Office | Use **Pick up** on the Dashboard or dial `pickup+101` from Office while Kitchen is still ringing. |

**Parking** keeps an answered call alive while you move. The caller can hear music from Home Assistant Media. Set a return destination in case nobody retrieves the call. Nobody has to carry the wall-mounted kitchen tablet upstairs.

![Park a call in Kitchen and dial the assigned slot from Office to resume it](docs/images/park-and-retrieve.svg)

**Pickup** answers a phone that's still ringing, including an eligible member of an audio ring group. You can also use a Home Assistant action for pickup.

[Transfer a call](docs/USER_GUIDE.md#forward-or-transfer-a-call) · [Parking and pickup](docs/CALL_PARKING.md) · [Record a two-party audio call](docs/CALL_RECORDING.md)

### Ring groups and audio conferences

Choose **Add ring group or queue** in VoIP Stack, or **Add paging group** for announcements. Each ring group, queue, conference or paging group gets its own device in Home Assistant. Change which accounts belong to the group in Home Assistant. The ESP phones pick up the change without a firmware update.

![The first answer takes a ring group call. In a conference, participants talk together.](docs/images/ring-group-conference-group.png)

**One person should answer.** Add Kitchen and Office to a ring group called **Downstairs (110)**. Choose **Ring all** and call **110** from a third phone. Busy, disabled and Do Not Disturb settings affect who rings. When Kitchen answers, Office stops ringing. Set the group's own fallback for unanswered calls, even if the two accounts have voicemail.

**Everyone should hear each other.** Call a conference group instead. Members can join by dialing the group number. Enable conference ringing to invite members when a call starts. Choose auto-answer individually for phones that should join hands-free. Conferences are audio only.

**Dinner's ready.** Send a spoken announcement to a paging group, or [page live with two-way audio](docs/PAGING.md#two-way-audio-for-live-calls) and let the kitchen talk back. You can also give a [compatible Home Assistant speaker](docs/USER_GUIDE.md#make-a-live-announcement-on-a-speaker) an extension. Dial it and speak. The speaker plays your voice in the room. That connection is one-way.

[Group membership](docs/GROUPS.md) · [Queues and conferences](docs/GROUPS_AND_QUEUES.md) · [Paging](docs/PAGING.md)

### Put customers and the doorbell in the same queue

At our office, Accounting answers both. Operators sign in for the day, pause for lunch and sign out at the end of their shift. When the last operator signs out, a customer can leave a message. The courier at the door needs someone in Administration.

Use a **Call queue** to choose how operators ring, how long callers wait and what they hear. In the queue's fallback automation, **Call origin** tells you who originally called. The same queue can send those two callers to different destinations.

### Voicemail and conversation recordings

Open Kitchen's SIP account and expand **Incoming calls**. Turn off **Use system ringing time**, set **Ringing time** to 20 seconds and choose **Voicemail** under **If unanswered**. Also set **If unavailable** if callers should leave a message when the tablet is off. **When busy or Do not disturb** can send a caller to a colleague instead.

<table>
  <tr>
    <td width="50%" align="center"><img src="docs/images/voicemail-greeting.png" width="390" alt="Kitchen's voicemail greeting set to Read my text"><br><b>Type a greeting or use a recording</b></td>
    <td width="50%" align="center"><img src="docs/images/mail-inbox.png" width="360" alt="Phone card inbox with unread messages, previews and play buttons"><br><b>Listen or open a transcript</b></td>
  </tr>
</table>

With a voice configured, choose **Read my text** for the greeting. Turn on transcription to read messages on the card. A department can have a mailbox with no handset and [send recordings to a team inbox](docs/VOICEMAIL.md). Email delivery also works without transcription.

Save any messages you need before disabling a mailbox. Switching it off deletes its messages. To record a supported conversation, get everyone's consent and use the separate [call recording controls](docs/USER_GUIDE.md#record-a-phone-call). Hang up to finish a two-party recording. The audio must pass through VoIP Stack. Conferences and direct calls between phones are outside its scope.

### Read a voicemail as text

Open the message on the card or dial `mailbox` (usually `*97` on a keypad) to listen, repeat or delete it. Compatible ESP phones can send the keypad tones too. The recordings appear in Home Assistant Media.

Want a notification with just the text? Choose **Voicemail received**, then **Transcribe voicemail** with a speech-to-text provider and language you have installed. Use the result in your next action. The original message stays unread until you listen to it.

[Mailbox settings](docs/VOICEMAIL.md) · [Send a transcript in a notification](docs/AUTOMATION_DIALPLAN.md#turn-a-saved-voicemail-into-a-notification)

<a id="standard-sip-phones-accounts-and-outside-lines"></a>

### Connect desk phones and outside lines

Register a SIP app such as Zoiper, a desk phone or an analog telephone adapter with an account. SIP works over UDP or TCP. A device with a fixed SIP address can also be a static destination. For supported models, Home Assistant can discover the phone and VoIP Stack can provision its line and keys. [Check your model](docs/PHONE_DISCOVERY_MATRIX.md) · [Set up a handset](docs/PHONE_PROVISIONING.md)

Add a SIP provider when you want outside calls. Route the main number to Reception, a block of direct numbers to individual extensions and a second line to Support. Decide which accounts may call out. You can [keep an existing PBX](docs/CLASSIC_PBX.md) while you test.

<details>
<summary>Choose an outgoing line or connect two PBXs</summary>

Give each provider or other PBX a named line (trunk). Some providers require registration, others use a fixed, authorized address. Choose a preferred line per account or select one in a Home Assistant action.

On incoming calls, choose a phone, group, automation or an explicit route. Between PBXs you can preserve an extension, present a public direct number or use the company's main number. [Caller identity and calls between PBXs](docs/TRUNK_CALLER_IDENTITY.md) covers two Home Assistant installations as well.

</details>

[Connect a provider](docs/USER_GUIDE.md#configure-a-trunk) · [Route incoming numbers](docs/INBOUND_NUMBERS.md)

### Take your extension with you

A SIP app on mobile data and a desk phone at home can ring for the same office extension. Answer either one. Your video intercom and the ESP displays can stay on the local network.

<img src="docs/images/lan-wan-pbx.svg" width="100%" alt="Remote SIP phones connect to Home Assistant alongside a local video intercom, dashboard, ESP32-P4 and ESP32-S3 screens">

Use a VPN for private connections across networks. Direct internet registration is optional and carries unencrypted SIP and RTP. [Connect remote phones](docs/ACCOUNTS_AND_CLIENTS.md#sip-phones-over-the-internet) · [Video formats and conversion](docs/SIP_VIDEO.md#direct-media-and-conversion)

<details>
<summary>What happens when a phone keeps trying the wrong password?</summary>

Home Assistant alerts you when repeated authentication failures block an IP address. Fix the saved password first. An administrator can check the expiry time and lift the block under **VoIP Stack > Banned IPs**. Phones already registered from the same public address keep working. An address that goes back to guessing passwords is blocked for longer each time.

<img src="docs/images/sip-authentication-source-blocked.png" width="420" alt="Home Assistant notification for a temporary SIP authentication block on the example address 203.0.113.42">

</details>

<a id="let-home-assistant-answer"></a>

## Let Home Assistant handle reception

![A courier rings, nobody answers and the Assist receptionist offers to take a message](docs/images/assist-unanswered-doorbell.png)

Give the household assistant and the receptionist different numbers. Dial **403** from the kitchen and ask Assist to turn off the lights. A customer calling **Reception (404)** can ask for Sales or leave a message. Reception can transfer to the destinations you approve and has no access to the lights.

The receptionist uses the Assist pipeline you select. An internal assistant can control the devices you expose to Assist. Each has its own instructions. A terribly polite receptionist and a household assistant with a short temper can share the same PBX.

### Decide who gets the door

Use the automation editor to route calls by time, presence or caller. Here the doorbell rings a different phone on Saturday morning.

<img src="docs/images/doorbell-schedule.png" width="100%" alt="Home Assistant automation with a Saturday time condition and a selected phone for the doorbell">

Choose **Use the original destination if offline** if the regular phone should ring when the Saturday tablet is off. For several schedules, give the doorbell one **Automation** contact with a fallback phone, then use **Choose** in one automation. Equally specific rules with the same priority can conflict.

[Doorbell recipes](docs/AUTOMATION_DIALPLAN.md#doorbell-recipes) · [Queue settings](docs/USER_GUIDE.md#call-queues)

### Give the caller a choice

Create an **Automation** contact called **Welcome** and route the outside line to it. In **Call received**, select Welcome. Play a greeting, collect keypad tones and use **Choose** to send **1** to Sales or **2** to Support. Pick a destination for silence too.

In the [Welcome menu](docs/AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu), wait for a pause between digits or let the caller finish with **#**. This gives a caller dialing **111** time to enter all three digits before the menu acts on **1**. The trigger already identifies the call. Leave **Specific call** closed unless you need to select another one.

An Automation contact can also place a call. For example, when a delivery arrives, ring the stockroom, wait for an answer, play a text-to-speech message or a file from Media, then hang up. [Voice commands for Assist](docs/ASSIST_INTENTS.md) let you place calls by name.

[Your first greeting](docs/AUTOMATION_DIALPLAN.md#create-your-first-greeting-in-the-editor) · [Set up the two assistants](docs/ASSIST_INTENTS.md) · [Build a keypad menu](docs/AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu) · [Automation cookbook](docs/AUTOMATION_DIALPLAN.md)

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

Already have Kitchen (101)? [Move the ESP to that account](docs/USER_GUIDE.md#move-an-esphome-phone-to-another-sip-account) or [keep two lines on one ESP](docs/USER_GUIDE.md#keep-two-sip-accounts-on-the-same-esp). You can also configure a line on another PBX such as Asterisk or FreeSWITCH.

Use **Physical phones > Add** in a SIP account to select a phone. Choose the outgoing line on the ESP. [Link a person](docs/USER_GUIDE.md#assign-a-person-to-a-sip-account) to the account if you want to show their name and picture.

<p align="center">
  <img src="docs/images/esp-phone-picker.png" width="370" alt="Selecting Kitchen in the physical phone picker">
  <img src="docs/images/esp-sip-accounts.png" width="205" alt="Two registered lines on one ESP with Office selected for outgoing calls">
</p>

![The P4 FULL display with shared contacts, available colleagues, ringing phones and calls on hold](docs/images/p4-contacts-blf-demo.png)

<a id="control-an-esp-phone"></a>

### Use an ESP touchscreen from Home Assistant

The phone is upstairs. You're on the sofa. Open its **ESP mirror** card on your tablet, swipe to Contacts, tap **Phonebook** and hold a name to choose between an extension and a mobile number. Each gesture goes to the physical ESP. Its screen comes back to the card.

<p align="center">
  <img src="docs/images/phone-cards/esp-mirror-remote.gif" width="430" alt="ESP mirror demonstration. A swipe opens Contacts, a tap opens Phonebook and a long press reveals Alex's extension and mobile number.">
</p>

*Demo recorded with the actual card, WS3 screen captures and a simulated ESPHome display. The contacts are fictional. No call is placed.*

**The microphone and speaker stay on the ESP.** If you want to talk through the tablet, use the same line in **SIP account** mode instead.

1. Build the ESP with [screenshot and LVGL touch support](docs/USER_GUIDE.md#control-the-esp-from-a-dashboard). Attach its **Template Image** helper to the same ESPHome device.
2. Add a **VoIP Stack Card**, choose **ESP mirror**, select the phone and enable **Open in remote control mode**.
3. Press **Refresh now** to see the current screen. Tap **Live off** to start automatic updates. The button changes to **Live on**. Use **Enlarge** on a small screen.

The card uses snapshots, so refresh an old view before dialing. With the matching firmware, the ESP sends a new image only when the screen changes. Live updates stop when the card is hidden or after a minute without interaction. Leave remote control off to call a contact, answer or hang up with the regular mirror controls.

Have an LVGL screen without a phone? [ESP Remote Desktop](https://github.com/n-IA-hane/esphome-lvgl-touch) uses the same touch controls with [ESPHome Screenshot](https://github.com/n-IA-hane/esphome-screenshot).

### Share a microphone and speaker

![One device. Every voice. The music dips when Raven calls. The ESP uses a copy of the speaker audio to cancel echo in the microphone signal for wake word detection, Assist and VoIP.](docs/images/shared-audio-aec-pipeline.png)

Choose a **FULL** profile to run Assist, Micro Wake Word, timers and a phone on one device. On supported boards you can also play music with Sendspin. The audio profile handles microphone processing and echo cancellation. During a video call, supported profiles pause wake word detection and resume it when the audio hardware is ready.

[Watch the music fade under a reply](docs/images/ducking-barge-in.gif). Say the wake word while the assistant is speaking to interrupt it. If it struggles to hear you at full volume, [lower Master Volume one step](packages/README.md#barge-in-at-high-volume).

<details>
<summary>Volume, call status and video on the phone</summary>

<p align="center">
  <img src="docs/images/lvgl-audio-volume.jpg" width="220" alt="Master volume and microphone gain on a round display">
  <img src="docs/images/lvgl-hangup-reason.jpg" width="220" alt="The ESP reports that the other person hung up">
</p>

An ESP can send camera video, receive video on a display or do both with the appropriate hardware and firmware. A compatible ESP32-S3 display receives JPEG. A supported ESP32-P4 profile can receive H.264 or JPEG. For an H.264 door station and a JPEG display, [optional FFmpeg conversion](docs/SIP_VIDEO.md) in VoIP Stack lets the S3 show the visitor without decoding H.264 itself.

[Display examples](docs/DEPLOYMENT_GUIDE.md#full-display-examples) · [ESP audio components](docs/ESPRESSIF_COMPONENTS.md) · [PCM, G.722 and Opus](docs/ESP_AUDIO_CODECS.md)

</details>

### An assistant with a face, and sometimes an attitude

**Raven** is the default on FULL assistant displays. She listens, thinks and replies. The agent's instructions shape what she says. A small prefix in the reply tells the display how she feels about it.

<table>
  <tr>
    <td align="center" width="33%"><img src="docs/images/assistant-happy.jpg" width="200" alt="A cheerful reply on a round ESP display"><br><b>Happy</b></td>
    <td align="center" width="33%"><img src="docs/images/assistant-neutral.jpg" width="200" alt="A neutral expression on the same display"><br><b>Neutral</b></td>
    <td align="center" width="33%"><img src="docs/images/assistant-angry.jpg" width="200" alt="An impatient expression on the same display"><br><b>Apparently, not today.</b></td>
  </tr>
</table>

[LVGL Media](https://github.com/n-IA-hane/esphome-lvgl-media) plays MJPEG animations offline. Only the chosen character and size go into the firmware. Round displays crop the image to a circle and both P4 layouts use square clips. Choose `ai_avatar: n-IA-hane` for another character, or [prepare your own animations](yamls/README.md#choose-an-assist-avatar).

<a id="audio-best-practices-for-calls-and-assist"></a>

For these builds, use **ESPHome 2026.12.0** or newer. When moving a device to a new release, update the matching packages and upload the firmware for the new call controls and LDAP directory. If you copied an older configuration, [check the migration guide](docs/ESP_ENTITY_SURFACE.md).

**[Choose your board and firmware](yamls/README.md#how-to-use)** · [Pick features](packages/README.md) · [Tune microphone and echo](docs/AUDIO_TUNING.md)

## Supported hardware

Match the profile to the exact board and its wiring.
Support varies by board, revision and workload. The [catalog](packages/DEVICE_CATALOG.md) also
lists VoIP-only and experimental choices. The [component compatibility
reference](docs/STABILIZATION.md) describes the selected builder and sources.

| Device/profile | Support |
| --- | --- |
| [Spotpear Ball v2](yamls/full-experience/single-bus/spotpear-ball-v2-full-afe.yaml) | Field tested |
| [Waveshare ESP32-S3 Audio Board](yamls/full-experience/single-bus/waveshare-s3-full-afe.yaml) | Field tested |
| [Waveshare ESP32-S3 Touch LCD 1.85C-BOX V2](yamls/full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full.yaml) | Supported FULL AEC or averaged AFE |
| [Waveshare ESP32-P4 Touch LCD, full JPEG videophone](yamls/full-experience/single-bus/waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml) | Field tested |
| [Waveshare ESP32-P4 Touch LCD, portrait](yamls/full-experience/single-bus/waveshare-p4-touch-full-afe-portrait.yaml) | Experimental layout |
| [Generic ESP32-S3, single bus](yamls/full-experience/single-bus/generic-s3-full-aec.yaml) | Reference profile |
| [Generic ESP32-S3 with DVP JPEG camera](yamls/full-experience/single-bus/generic-s3-full-aec-camera.yaml) | Reference wiring for Freenove FNK0085 N8R8 with camera transmission |
| [Generic ESP32-S3, single bus, 4 MB flash](yamls/full-experience/single-bus/generic-s3-full-lite-aec.yaml) | Experimental with limited OTA headroom |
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
