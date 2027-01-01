# VoIP Stack user guide

Call the kitchen from a tablet, answer the door from the office or read a
voicemail while everyone else is asleep. Home Assistant runs the phone system.
For your [first call](#your-first-call), call from a computer and answer on
your phone. You can be on different networks, even in different countries.
Both devices need access to the same Home Assistant server. An outside phone
line and ESP hardware are optional.

## Contents

- **[How the pieces fit together](#how-the-pieces-fit-together)**
- **[Your first call](#your-first-call)** · [Install Home Assistant VoIP Stack](#install-home-assistant-voip-stack) · [Add more accounts](#add-more-accounts) · [Add the dashboard phone](#add-the-dashboard-phone) · [Call another extension](#call-another-extension)
- **[Choose your phones](#choose-your-phones)** · [Choose a card view](#choose-a-card-view) · [Read the phone card](#read-the-phone-card) · [Use a smaller phone card](#use-a-smaller-phone-card) · [Share one account across your phones](#share-one-account-across-your-phones) · [Assign a person](#assign-a-person-to-a-sip-account) · [Account availability and closed browsers](#account-availability-and-closed-browsers) · [Receive calls over other Home Assistant views](#receive-calls-over-other-home-assistant-views) · [Android incoming calls](#android-incoming-calls) · [Add an ESPHome phone](#add-an-esphome-phone) · [Move an ESPHome phone](#move-an-esphome-phone-to-another-sip-account) · [Keep two SIP accounts](#keep-two-sip-accounts-on-the-same-esp) · [Register a SIP client or IP phone](#register-a-sip-client-or-ip-phone) · [Mobile SIP](#receive-calls-on-a-sleeping-sip-phone) · [Set up a managed desk phone](#set-up-a-managed-desk-phone) · [Connect a door station](#connect-a-door-station)
- **[Contacts and directories](#contacts-and-directories)** · [Add a contact](#add-a-contact) · [Caller photos](#show-a-callers-photo) · [Import contacts and sync an address book](#import-contacts-and-sync-an-address-book) · [Put the directory on a desk phone](#put-the-directory-on-a-desk-phone) · [Busy lamps on SIP phones](#busy-lamps-on-sip-phones)
- **[Groups and queues](#groups-and-queues)** · [Ring groups](#ring-groups) · [Call queues](#call-queues) · [Paging groups](#paging-groups) · [Conferences](#conferences)
- **[Outside lines](#outside-lines)** · [Configure a trunk](#configure-a-trunk) · [Route each incoming number](#route-each-incoming-number) · [Choose the outgoing caller ID](#choose-the-outgoing-caller-id) · [Control external calls](#control-external-calls)
- **[During a call](#during-a-call)** · [Audio and video calls](#audio-and-video-calls) · [Outgoing tones](#what-you-hear-when-you-call) · [Ringtones and automatic answering](#ringtones-and-automatic-answering) · [Forward or transfer a call](#forward-or-transfer-a-call) · [Parking and picking up calls](#parking-and-picking-up-calls) · [Record a phone call](#record-a-phone-call)
- **[Missed calls and messages](#missed-calls-and-messages)** · [Choose what happens when nobody answers](#choose-what-happens-when-nobody-answers) · [Voicemail](#voicemail) · [Transcribe new messages](#transcribe-new-messages) · [Read and listen to messages](#read-and-listen-to-messages) · [Send a SIP text message](#send-a-sip-text-message)
- **[Automations and Assist](#automations-and-assist)** · [Choose the calling phone in the editor](#choose-the-calling-phone-in-the-editor) · [Build a keypad menu](#build-a-keypad-menu) · [Make an announcement without a browser](#make-an-announcement-without-a-browser) · [Notify a phone when the dashboard is closed](#notify-a-phone-when-the-dashboard-is-closed) · [Make Assist callable](#make-assist-callable) · [Recover a ringing call from an automation](#recover-a-ringing-call-from-an-automation) · [Check phone state in a script](#check-phone-state-in-a-script)
- **[Maintenance and troubleshooting](#maintenance-and-troubleshooting)** · [Update an existing installation](#update-an-existing-installation) · [Rename Home Assistant entities](#rename-home-assistant-entities) · [When something goes wrong](#when-something-goes-wrong)
- **[Action index](#action-index)** · [Make and manage calls](#make-and-manage-calls) · [Move a call](#move-a-call) · [Handle callers and keypad menus](#handle-callers-and-keypad-menus) · [Choose how incoming calls are handled](#choose-how-incoming-calls-are-handled) · [Make an announcement](#make-an-announcement) · [Manage voicemail and send messages](#manage-voicemail-and-send-messages) · [Record a conversation](#record-a-conversation) · [Set phone preferences](#set-phone-preferences) · [Manage groups and queues](#manage-groups-and-queues) · [Maintain the shared phonebook](#maintain-the-shared-phonebook) · [Manage local SIP accounts](#manage-local-sip-accounts) · [Set up physical phones](#set-up-physical-phones) · [Troubleshoot as an administrator](#troubleshoot-as-an-administrator)

## How the pieces fit together

Suppose you want the kitchen tablet and a desk phone to ring together. Give
them **one SIP account** called Kitchen, extension **101**. To call the kitchen
from an office, give Office its own account, **102**.

| Term | What it means in this example |
| --- | --- |
| PBX | The switchboard inside Home Assistant. It decides where a call goes. |
| SIP account | Kitchen. It owns the extension, forwarding rules, mailbox and Do Not Disturb setting. SIP is the telephone protocol used by desk phones and many intercoms. |
| Extension | A short number you dial locally. Dialing 101 reaches Kitchen. |
| Client | Something that can answer for Kitchen, such as a browser card or a handset. The first client to answer takes the conversation. |
| Contact | A name you can dial. Front door might point to a SIP address. Welcome might start a Home Assistant automation. |
| Group | A single destination for several accounts. Downstairs could ring Kitchen and Office together. |
| Trunk | A connection to a phone provider or another PBX. It carries calls beyond your local extensions. |

**Which one should I add?** If two devices should share a number and a mailbox,
use two clients on the same account. If they need to call one another, give them
different accounts. If they need separate numbers *and* sometimes ring together,
add a [ring group](#ring-groups).

The rest of this guide uses **VoIP Stack settings** to mean **Settings >
Devices & services > VoIP Stack** in Home Assistant (HA). A phone card's
**Options** opens settings for that phone or browser. The integration's
**Reconfigure** menu changes settings for the whole PBX.

## Your first call

With VoIP Stack installed, you need two accounts and two open cards.
Use **Kitchen (101)** on your phone and **Office (102)** on your computer.
If you already have both accounts, go straight to
[adding the cards](#add-the-dashboard-phone). Once the call works, you can
[let callers wait for an operator](#call-queues) or
[play a greeting from an automation](AUTOMATION_DIALPLAN.md#create-your-first-greeting-in-the-editor).

### Install Home Assistant VoIP Stack

1. Install **VoIP Stack** under **Settings > Marketplace** (formerly HACS). If it is missing, check
   that Home Assistant is version 2026.11.1 or newer.
2. Restart Home Assistant. Open **Settings > Devices & services > Add integration**
   and select **VoIP Stack**.
3. Keep **SIP and media network** closed unless another service uses SIP port
   `5060` or RTP base port `40000`. SIP sets up the call. RTP carries sound
   and video for SIP phones.
4. Save the setup. The first account takes its name from your HA location.
   Open its configuration gear and give it a recognizable name and a unique
   extension. In this example, use **Kitchen** and **101**.

If a SIP phone registers but cannot reach the address HA announces, open
**Reconfigure > General settings > SIP and media network** and set
**Advertised HA host/IP** to a reachable address. Dashboard cards use your
existing Home Assistant connection.

### Add more accounts

In VoIP Stack settings choose **+ SIP account**. Create **Office** with
extension **102** and save. To register a handset later, open the account again
and select the eye beside **SIP password**. A dashboard uses your HA login.

Use a unique extension for each destination. If a number already belongs to a
phone, contact, group or Assist, choose another. HA lists conflicts it discovers
later under **Settings > System > Repairs**.

### Add the dashboard phone

Use a trusted HTTPS address before placing a browser call. A plain HTTP
address on your LAN can display the dashboard while the browser blocks
microphone access. Check the URL first, then the site's permissions.

1. Open an editable dashboard. If Overview only shows preferences, create
   a dashboard under **Settings > Dashboards**. Edit it and choose **Add card**.
   Open the card picker, search by card and select **VoIP Stack Card**.
2. Under **Card Mode**, choose **SIP account**. In the **SIP account** list
   below it, select **Kitchen (101)** and save.
3. Add a second card on another dashboard view. Select **Office (102)** and save.
4. On your computer, open the **Office** view. On your phone, open **Kitchen**
   in the Home Assistant Companion app or a browser. Keep both cards open and
   allow microphone access on each device. Use HTTPS for browser microphone access.
5. Tap the page or press a key on each device to allow sound. A new card
   with an account selected rings by default. Check **Options > Ringtone**
   if you previously muted it in that browser.

**Using one computer?** Open Office in Chrome and Kitchen in Firefox.
Use headphones to avoid feedback. Each browser tab handles one call at a time.
If you switch from Office to Kitchen in the calling tab, Office stays on the
call and Kitchen cannot answer it there.

Set **Card Name** to **Office** to show the name above the destination
list. Here **Office** is ready to call **Kitchen**.

<img src="images/phone-cards/softphone-ready.png" width="360" alt="Office phone ready to call Kitchen with the keypad and options below">

<a id="make-local-calls"></a>

### Call another extension

On the computer, open the **Office** card. Select **Kitchen** from the
contacts or open the keypad and enter
**101**. Press **Call**.

<img src="images/phone-cards/softphone-dial.png" width="360" alt="Keypad with extension 101 entered and the green Call button">

On your phone, press **Answer** on the **Kitchen** card.

<img src="images/phone-cards/softphone-ringing.png" width="360" alt="Kitchen ringing with Answer and Decline controls">

Say something from each end, then hang up. Both cards should return to idle.
Now call **102** from Kitchen on your phone and answer on the computer.

If neither card rings, first check that they point to *different* accounts,
both are enabled and Do Not Disturb is off. If you can answer but hear nothing,
start with [audio troubleshooting](#when-something-goes-wrong).

## Choose your phones

### Choose a card view

| What you want to do | What to add | Where you talk and listen |
| --- | --- | --- |
| Use a tablet as an extension | **VoIP Stack Card** in **SIP account** mode | On the tablet that answers |
| Control a nearby ESP phone from a dashboard | **VoIP Stack Card** in **ESP mirror** mode | On the ESP phone |
| Browse the shared contacts | **VoIP Stack Card** in **VoIP phonebook** mode | Browse here. Dial from a phone card. |
| Watch several extensions and call from one place | **VoIP Dashboard** | On the selected calling phone |

The **SIP account** list shows the name and extension of the phone you
want to use. Here the card belongs to **Office (102)**.

<img src="images/phone-cards/card-mode.png" width="360" alt="Card Mode set to SIP account with Office (102) selected">

In **VoIP Dashboard**, set **Calling phone** first. The extension tiles show
who is available, offline or already talking. Selecting a different calling
phone changes where the next call starts. Blue means ringing, red means in a
call and amber means calling. [See what each tile tells you](../README.md#the-dashboard).
Open **Phonebook** to
[search shared contacts or choose a second number](DIALING_CONTACTS.md).
Selecting a number here starts the call. On the SIP account card, choose
**Phonebook…** in the destination menu and press **Call** to confirm.

<img src="images/phone-cards/dashboard-first.png" width="360" alt="Office (102) as the calling phone with Kitchen (101) available">

When someone calls you, Answer and Decline stay at the top while you scroll.

<img src="images/phone-cards/dashboard-incoming.jpg" width="300" alt="VoIP Dashboard on a phone with an incoming call from Raven above the tiles">

If you edit YAML, the compact card is `custom:voip-stack-card`. Its three
`mode` values are `sip_account`, `esp_mirror` and `phonebook`. The dashboard
card is `custom:voip-stack-dashboard-card` and uses `device_id`. The visual
editor fills this in for you.

### Read the phone card

<img src="images/phone-cards/card-ready.png" width="360" alt="Idle phone with a contact selected and the keypad, voicemail and options icons">

- **Contacts** lets you select a destination. **Keypad** lets you dial a number.
  Use **Call** to start the call.
- **Answer** takes an incoming call. **Decline** refuses it on this phone.
  **Hang up** ends your conversation.
- **Options** contains audio, camera and routing choices. A change to the
  account's Do Not Disturb setting affects every client sharing the account.
  The microphone and camera used by a browser belong to that browser.
- **Voicemail** appears once a message exists. The red badge counts unread
  messages. Open the inbox to [read or listen](#read-and-listen-to-messages).

<img src="images/phone-cards/card-options.png" width="360" alt="Phone options for sound, video, groups and call routing">

### Use a smaller phone card

Turn on **Compact version** in the editor of a **SIP account** card. It fits
beside other tiles on a wall tablet. Normal size stays the default.

- While the phone is idle, you see the account's
  [favorites](CONTACT_SOURCES.md#keep-favorites-short). Tap one to call it.
- During a call, one row shows who it is, the call time and the buttons you
  can use, such as Answer, Decline or Hang up.

<img src="images/phone-cards/compact-idle.png" width="360" alt="Compact card with four favorites: Raven, Kitchen, Workshop and Front door">

<img src="images/phone-cards/compact-incoming.png" width="360" alt="Compact card with an incoming call from Raven and the Answer and Decline buttons">

<img src="images/phone-cards/compact-in-call.png" width="360" alt="Compact card during a call with Raven, showing the call time and Hang up">

The keypad, messages and options are on the normal card. To change them, open
a normal card for the same account. Both follow the same calls and settings.

To show a compact card only during a call, open the **Visibility** tab of its
editor and add an **Entity state** condition. Choose the account's **Call state**
sensor and set **State is not equal to** to idle. In YAML:

```yaml
type: custom:voip-stack-card
mode: sip_account
device_id: YOUR_KITCHEN_DEVICE
compact: true
visibility:
  - condition: state
    entity: sensor.kitchen_call_state
    state_not: idle
```

The hidden card still receives calls and appears when one arrives. Add it to
every view where you want to answer, or use
[call popups](#receive-calls-over-other-home-assistant-views) instead.

You can also start a call from your own button. Any card with a tap action can
do it. The call then appears in the compact card on the same view:

```yaml
type: button
name: Call the office
icon: mdi:phone
tap_action:
  action: perform-action
  perform_action: voip_stack.call
  data:
    device_id: YOUR_KITCHEN_DEVICE
    destination: Office
```

### Share one account across your phones

A call to the kitchen can ring the tablet, a desk phone and the ESP on the
counter. Whoever picks up first takes the call. The other phones stop ringing.

The examples below use **Kitchen (203)**. If you already set up Kitchen as
**101** in the [first call](#your-first-call), keep your number.

<img src="images/sip-account-clients.png" width="510" alt="Kitchen 203 is one SIP account shared by an ESPHome phone, a SIP desk phone, a laptop softphone, a dashboard card and Companion Phone on Android.">

| To answer on | How to connect it to Kitchen |
| --- | --- |
| [ESPHome phone](#add-an-esphome-phone) | In Kitchen's **Physical phones**, add the ESP. Home Assistant sends the login to the phone. |
| [SIP desk phone or softphone](#register-a-sip-client-or-ip-phone) such as Zoiper | Register with the Home Assistant server address, SIP port and Kitchen's SIP username and password. |
| [Dashboard card](#choose-a-card-view) | In **SIP account** mode, select Kitchen. The browser uses your Home Assistant login. |
| [Companion Phone on Android](#android-incoming-calls) | Enable incoming calls in the compatible app. Select the phone under **Companion phones** on Kitchen. |

Call Kitchen from a different account to try it. To switch phones during
a conversation, [park the call and pick it up](#parking-and-picking-up-calls).

#### Assign a person to a SIP account

In **VoIP Stack > SIP accounts**, create or edit an account, choose
**Home Assistant person** and save. You can assign a Home Assistant person
without a photo or leave the field empty for a shared room phone.
If several lines share a contact, they share this person. Check the other
line names shown in the editor before you save. Clear the field to remove the assignment.

**Make this account unavailable when away** is optional under **Account options**.
If the linked person leaves the Home zone, new calls follow this account's
offline rule. A call in progress continues. At home the line becomes available
again if a phone or app can answer. A missing person or unknown state leaves
normal availability in effect.

For example, enable the option on Office and leave it off on Mobile. Both
accounts can share Alex's picture while only Mobile rings when Alex is away.
A softphone on the same account as Office follows Office's rule.

<img src="images/sip-account-assigned-person.png" width="394" alt="Kitchen extension 203 is assigned to Raven and uses Kitchen ESP as a physical phone">

If you rename the person entity, the account follows the new entity ID.
Deleting the person clears the assignment and leaves the account in place.

An available local picture can appear in the directory and on supported
caller displays. Assigning a person grants no access and leaves call routes
unchanged. Choose **Companion phones** separately to ring those devices.

### Account availability and closed browsers

A phone marked available has a route for incoming calls. It may still be
silent. For example, a saved popup lets an automation send a notification
that brings a closed app back to the call. The browser itself can only play
a ringtone while it is running and allowed to play sound.

| Situation | What to do |
| --- | --- |
| Only the view containing a card rings | Enable call popups on that device. |
| The whole app is closed | Use an [actionable notification](#notify-a-phone-when-the-dashboard-is-closed), a registered handset or a compatible native receiver. |
| The card shows a call answered elsewhere | Speak on the device that answered. The other cards show the shared account's state. |
| A room should be unreachable after hours | Set Do Not Disturb or a forwarding rule on its account. Closing a tab leaves other clients available. |

### Receive calls over other Home Assistant views

For a wall tablet, keep the phone card on a convenient view for outgoing calls.
An incoming popup can appear over the calendar, a camera or another dashboard.

1. On the tablet, open the card's **Options > Call popups**.
2. Select the account and enable **Receive call popups on this device**.
3. Under **Popup size**, choose **Standard** (up to 560 px), **Large**
   (up to 960 px) or **Full screen** for a wall tablet. Select **Save**.
   The size stays in this browser.
4. Reload a view without a phone card and call the extension from another
   phone. Confirm that the first incoming call appears after the reload.

<img src="images/phone-cards/popup-options.png" width="360" alt="Choose the SIP account, enable call popups on this browser and pick their size">

<img src="images/phone-cards/popup-ringing.jpg" width="640" alt="Front door ringing in a popup over the Home view">

Press **X**, **Esc** or **Back** to minimize. Tap the caller in the small bar
to reopen. The red handset ends the call. The card and popup share one answer,
so opening either view keeps the same conversation.

<img src="images/phone-cards/popup-minimized.jpg" width="640" alt="Minimized call in the bottom corner with a timer and a separate hangup button">

On a phone it works the same way:

<table>
  <tr>
    <td width="50%" valign="top"><img src="images/phone-cards/popup-ringing-mobile.jpg" width="100%" alt="Front door ringing in a popup on a phone, with its photo between Answer and Decline"><br><b>Ringing</b></td>
    <td width="50%" valign="top"><img src="images/phone-cards/popup-minimized-mobile.jpg" width="100%" alt="The same call minimized at the bottom of the phone screen, with the timer and the hangup button"><br><b>Minimized</b></td>
  </tr>
</table>

To stop receiving popups here, clear the checkbox and save. Repeat setup on
each receiving device. Clearing browser data also clears its local preferences.

### Android incoming calls

The optional [Companion Phone APK](https://github.com/n-IA-hane/companion-phone)
is an independent Android build of Home Assistant Companion. It adds native
incoming audio calls. The official Companion app can use the dashboard and
notification workflow described above.

1. Sign in to the server running VoIP Stack. Give the phone a distinct name.
2. **Check Incoming calls before opening the SIP account editor.** In Companion
   Phone open **Settings > Companion app > your server > Security**. Turn on
   **Incoming calls** if it is off. The earliest Companion Phone APK requires this step.
3. Allow microphone access and notifications. Set **Persistent connection**
   to **Always** so HA can deliver calls while the dashboard is closed.
4. In VoIP Stack settings, edit Kitchen, select the device in **Companion phones**
   and save. To give the handset its own number, create another account instead.

**Only see the explanation, with no picker?** Check that the app is connected
to the same server and has permission to receive calls there. Close the account
editor and reopen it. The picker appears once a compatible phone reports support.

Native Android calls also work away from home. If the phone rings but you
hear no audio, the invitation arrived. Check the separate WebRTC audio connection.
On mobile networks you may need a VPN or a TURN relay. Check the
[Android setup and known installation limits](https://github.com/n-IA-hane/companion-phone#give-your-phone-an-extension)
before relying on it away from home.

### Add an ESPHome phone

When you add an ESP to Home Assistant through **ESPHome**, VoIP Stack
automatically creates a SIP account, links the phone and sends it the login.
This works with our [standard VoIP profiles](../yamls/README.md#how-to-use).

**The ESP is the physical phone. The SIP account is the line.** The line has
its own name, optional extension, voicemail and call rules. You can keep the
automatic account, use an existing line or create a new one with a different
name. One ESP can answer calls to more than one line.

After you [install VoIP Stack](#install-home-assistant-voip-stack) and add
the ESP, open **Settings > Devices & services > VoIP Stack**. Search for
the device name. Under **Hubs**, choose the gear beside its **SIP account**.

<img src="images/esp-account-search.png" width="408" alt="Search results for Kitchen ESP. The gear on the upper SIP account row opens the account editor.">

In the example, **Line name** and the handset under **Physical phones**
both say **Kitchen ESP**. The names can be different. You can call the
account by name in the directory. To dial it with a keypad, enter a number
you haven't assigned yet under **Extension** and select **Submit**.

<img src="images/esp-first-account.png" width="400" alt="The automatic Kitchen ESP account has a generated SIP login and Kitchen ESP linked under Physical phones.">

If this is the only line you need, you're done. To use another line, decide
whether to [move the phone](#move-an-esphome-phone-to-another-sip-account)
or [keep both accounts](#keep-two-sip-accounts-on-the-same-esp).

On **Spotpear Ball V2 FULL**, swipe up from Assist to see Contacts. Tap
the keypad above the list to dial an extension. Tap the contacts icon
above the number to go back. During a call, the keypad sends DTMF tones
for voice menus. Swipe down to return to the call controls.

#### Control the ESP from a dashboard

Add a **VoIP Stack Card**, choose **ESP mirror** and select the phone.
The ESP supplies the microphone and speaker. To answer on the tablet itself,
use **SIP account** mode and select the same account.

<img src="images/phone-cards/esp-mirror.png" width="360" alt="An ESP mirror card controls the physical handset.">

**Use the phone's screen instead of the dialer.** On an ESP with screenshot
and [LVGL touch support](https://github.com/n-IA-hane/esphome-lvgl-touch/tree/dev), create a Home Assistant [Template Image helper](https://github.com/n-IA-hane/esphome-screenshot#optional-home-assistant-capture-and-view-with-one-click)
for its screenshot and attach it to the same ESPHome device. In the card editor,
turn on **Open in remote control mode** (YAML `remote_control: true`). The
remote screen replaces the contact picker and Call button. Leave this option
off for the usual ESP mirror controls.

Leave the five fields empty for automatic setup. If needed, choose the screen
image (`remote_image`), backlight (`remote_backlight`) and screenshot sensors
(`remote_capture_id` and `remote_capture_status`). For `remote_service`, enter
only the ESPHome action prefix, for example `waveshare_p4_touch`, without
`esphome.`. Selecting a different phone clears these manual settings.

Press **Refresh now** to wake the display and refresh it before touching any
controls. Tap to press a button, hold to open its alternatives, or drag to
scroll. Use **Enlarge** on narrow screens. Gestures go to the actual device,
including dial and hangup actions.

Choose **Live off** to start updates. **Live on** means the card is checking
the display. Press it to stop and show **Refresh now** again. Each gesture
requests an updated view even when live updates are off.

With `take_screenshot_if_changed` in the firmware, the card samples
once a second on small displays and every two seconds on large displays
such as the 1280 by 800 P4. It stops when hidden or after one minute
without interaction.
Only changed JPEGs receive a new ID. The display is a sequence of snapshots,
so refresh an old view before placing a call.

#### Move an ESPHome phone to another SIP account

Keep the device in **ESPHome**. While the phone is idle, open **Settings >
Devices & services > VoIP Stack**. If the ESP should stop answering its
original line, choose what to do with that account first.

* **Keep the old account.** Open its gear, find **Physical phones**, click
  the bin beside the ESP, then choose **Submit**.
  Its other phones, voicemail and settings stay in place.

  <img src="images/esp-phone-linked.png" width="386" alt="The bin beside Kitchen ESP in Physical phones unlinks only that handset.">

* **Delete the old account.** If it was only for this ESP and you no longer
  need it, use the three dots beside the gear on its **SIP account** row
  and choose **Delete**. This removes that account for all its phones,
  including its mailbox and recordings. Save anything you want to keep first.

  <img src="images/esp-account-delete.png" width="386" alt="The upper three-dot menu beside the account gear contains Delete for the Kitchen ESP SIP account.">

**Choose the line the ESP should answer.**

* **Existing account.** Open the gear beside the SIP account you want.
  If a tablet or desk phone already answers that line, keep it connected.
* **New account.** Select **+ SIP account** at the top of the integration
  page. Enter the **Line name** and optionally an **Extension**. This
  lets you give the line a different name without renaming the ESP.

<img src="images/esp-account-actions.png" width="600" alt="The SIP account button with a plus sign is next to Add hub on the VoIP Stack integration page">

In either account editor, choose **Physical phones > Add**, select the ESP
and choose **Add** in the dialog. Select **Submit** to save the account.

<img src="images/esp-phone-picker.png" width="386" alt="Kitchen ESP selected in the physical phone picker. Choose Add, then submit the account.">

VoIP Stack sends the credentials to the phone. On the **ESPHome** device
page, look under **Sensors** for the new line. Once it shows **Registered**,
call the account from another phone. Any other phones sharing that account
can answer the call too.

<img src="images/esp-one-sensor.png" width="386" alt="The Kitchen ESP hardware page shows a single registered line named Kitchen.">

<details>
<summary>What if I want the automatic account back?</summary>

VoIP Stack remembers that you deleted it. To create a fresh account for an
unassigned ESP, open the menu on the **VoIP Stack** hub, choose **Reconfigure >
Re-enroll an ESPHome phone**, select the device and choose **Submit**.
The new account starts with a new password and an empty mailbox.

<img src="images/esp-re-enroll.png" width="386" alt="Re-enroll an ESPHome phone with Kitchen ESP selected.">

</details>

#### Keep two SIP accounts on the same ESP

Leave the first account linked. Open the other SIP account or select
**+ SIP account** to create one. Choose **Physical phones > Add**, select
the same ESP, choose **Add**, then **Submit**. You can keep the automatic
account as one of the lines.

Open the ESPHome device page. **Sensors** lists each configured line.
In the screenshot, calls to either **Kitchen** or **Office** ring this ESP.

<img src="images/esp-line-sensors.png" width="386" alt="Kitchen ESP has separate registered SIP lines for Kitchen and Office.">

On the phone, open **Options > SIP accounts**. Tap **Set as default** on
the line you want to call from. The blue row shows your choice. The accounts
and the outgoing preference survive a restart.

<img src="images/esp-sip-accounts.png" width="300" alt="Kitchen and Office are connected. Office is selected for outgoing calls.">

A phone handles one conversation at a time. The default firmware fits two
accounts, including manual ones. If the ESP is missing from the list, check
[available lines and firmware](ESP_REGISTRATION.md#choose-a-sip-account).

### Register a SIP client or IP phone

Use this route if the handset already has an account setup screen. Open the SIP
account to use. The eye icon shows its password. If you once turned off phone
sign-in, check **Enable local SIP accounts** under **Reconfigure > General
settings**.

| Handset field | Value |
| --- | --- |
| Registrar or server | Home Assistant's reachable address |
| SIP port | The local SIP port, normally `5060` |
| Username and password | The **SIP username** and **SIP password** of the selected account. Select the eye to read the password. |
| Transport | UDP or TCP, matching the network and phone configuration |

Save and check that the handset says **Registered**. Dial **101** from Office.
If the password changes later, update every handset using that account.

### Receive calls on a sleeping SIP phone

Suppose the kitchen tablet and a mobile SIP app share **101**. The tablet
rings first. If the app wakes up and registers while 101 is still ringing,
you can pick up the same call on the mobile. Answer on either one and the
other stops ringing.

For an iPhone running Yak Phone, [Yak Phone Push](https://github.com/nonnname/ha-yakphone-push)
provides the push notification. Register the app with the SIP account above.
Configure the [VoIP Stack automation](https://github.com/nonnname/ha-yakphone-push#voip-stack-automation)
for that account and select the iPhone. Away from home, the phone still needs
a working route to your SIP server, for example through a VPN.

**Keep the account reachable while the app wakes.** One way is to enable
[call popups](#receive-calls-over-other-home-assistant-views) on the same
account. That saved choice keeps the call open even with the page closed.
If every receiver is offline, normal unavailable routing applies. A later
registration cannot bring back a call that has already ended.

See [registration while ringing](RINGING_POLICY.md#registration-changes-while-ringing)
for time limits. Android Companion Phone uses its Home Assistant login
and [its own setup](#android-incoming-calls).

### Set up a managed desk phone

Use provisioning when you want HA to prepare the handset's lines and keys.
Discovery finds supported hardware. Provisioning supplies its configuration.
You can enable either separately.

1. Open **Reconfigure > Phone discovery and provisioning** and turn on **Enable
   physical phone provisioning**. Check **Home Assistant URL for phones**, the
   address the phone will use to download its configuration.
2. Choose **Add physical phone** or open the phone's discovery card. Confirm
   its MAC address and model. Assign an existing account to its first line.
3. Open **Lines, favorites and keys**. Add the lines, then turn on **Use the
   account's favorites** or add your own keys. Save and follow the phone
   profile's instructions to load the configuration.
4. Check registration on the handset and make a call. A downloaded file
   only confirms that the phone collected the settings.

See [supported discovery methods](PHONE_DISCOVERY_MATRIX.md) and
[managed phone setup](PHONE_PROVISIONING.md) for DHCP, model profiles and updates.

### Connect a door station

A door station that can register with a PBX can use its own SIP account.
Set the button's call destination to Kitchen or a ring group. If the device
only accepts direct SIP calls, add its SIP address as a contact for calls
*to* the door. That contact does not let the button call you, because Home
Assistant refuses calls from devices it does not know. For the button, choose
**Add SIP trunk**, allow only the station's address and select Kitchen under
**Incoming call destination**. [Follow these
settings](SIP_TRUNK.md#who-can-call-home-assistant).

To see the visitor, turn on **Enable SIP video for browser clients** under
**Reconfigure > General settings**. It starts off. Test the button and calling
back separately. See the
[Dahua guide](DAHUA.md) for model-specific requirements.

## Contacts and directories

Open **Contacts** in the Home Assistant sidebar as an administrator.
Choose **Phonebook**, **Extensions** or **Services**, or search across **All**.
Use **Filters** for a specific type such as queues. Open **Contact details**
to edit an account's identity and reach its line settings.

The account card and Dashboard group a person's visible numbers with their
linked SIP accounts. Tap once to call a single destination. With several
choices, select the line or number to dial. A star always saves the exact
destination, so tapping a favorite calls it immediately.

<img src="images/contacts-overview.png" width="760" alt="The Contacts panel lists people with their numbers, then an automation, a queue and the SIP accounts with their extensions">

Every SIP account has one list of favorites. Select the star of a contact to
choose who has it. Cards, ESP phones and desk phone keys show the list in the
same order. An ESP phone has room for
[the first 56 favorites](CONTACT_SOURCES.md#the-esp-contact-limit).

[People can also appear as Home Assistant devices](CONTACT_SOURCES.md#show-people-as-home-assistant-devices)
with their photo, numbers and email address, ready for dashboards and automations.

### Add a contact

To keep several SIP accounts and a private mobile number on one person's
contact, open **Contacts** in the sidebar. Choose **Add contact** or
**Contact details** beside an existing account. See
[link SIP accounts to one contact](CONTACT_SOURCES.md#link-sip-accounts-to-one-contact)
for forwarding, ringing time and account settings.

Choose **Add call destination** in VoIP Stack settings to give a number or
service a name you can dial. The type determines what happens when you call.

| Choose | Example | What happens |
| --- | --- | --- |
| **Number or SIP address** | Front door, extension 103, with the door station's SIP address | Calling 103 reaches the station. |
| **Number or SIP address** | Maintenance, with an external number | The call uses an eligible outside line. |
| **Automation** | Welcome, extension 200 | Home Assistant runs the automation listening for calls to Welcome. |
| **Media** | Kitchen speaker, extension 613 | The speaker plays your voice as a live, one-way announcement. |

For a door station with a SIP address, add a short extension to reach it
from a keypad. For a contact with only an outside number, choose the contact
by name or dial its full number. A local extension alone won't send that
call through a trunk.
An Automation contact is a trigger you can dial. In the automation editor choose
**VoIP call received** and select the contact. Your automation then
[receives the caller, the number dialed and the line](AUTOMATION_DIALPLAN.md#use-the-data-a-trigger-passes-to-your-automation).
For an Automation contact, set **Destination if not handled** so callers have
somewhere to go while you build the [keypad menu](#build-a-keypad-menu).

#### Make a live announcement on a speaker

Call a Google Nest or another compatible Home Assistant media player from
an internal phone or the VoIP Stack card. The speaker plays your voice in
the room. The announcement is one-way. You cannot hear the room through
the speaker's microphone. Hang up to finish.

In **Settings > Devices & services > VoIP Stack**, choose **Add call destination > Media**.
Enter **Kitchen speaker** under **Name** and select your **Media player**.
For keypad dialing, enter an unused number such as **613** under
**Optional extension**. Select **Submit**. You can now choose the speaker
by name or dial **613**. VoIP Stack adds a destination without creating a device.

<img src="images/kitchen-speaker.png" width="390" alt="The Kitchen speaker media contact uses extension 613.">

You can also call a player directly. For `media_player.kitchen_speaker`,
dial `media.kitchen_speaker`.

The player must be able to stream MP3 audio from Home Assistant. Live calls use
48 kHz mono at 128 kbit/s. The caller's microphone and negotiated codec
determine how much detail reaches the speaker. If the player supports
native announcements, it handles the interruption and resumption of music.
Otherwise, the PBX leaves music playing and returns a busy signal.

<img src="images/phone-cards/card-phonebook.png" width="360" alt="Shared contacts in a phonebook card, with search at the top">

#### Show a caller's photo

| Who is calling? | Where to set the picture | What the receiving ESP needs |
| --- | --- | --- |
| Someone with a SIP account here | Edit the caller's SIP account and choose **Home Assistant person**. Home Assistant uses that person's profile picture. | `caller_images`, included in our LVGL phone profiles |
| Someone in your address book | In **Contacts**, edit a manual contact. Upload a picture under **Photo** or choose **Home Assistant person**. | `caller_images` for a matched incoming call, or `directory` and `contact_photos` for LDAP lookup |

An uploaded contact photo takes priority over **Home Assistant person**. If the
call itself includes a picture, the phone uses it first. You can also use
[photos from vCards, CardDAV or a local folder](CONTACT_SOURCES.md#contact-photos).

On the [receiving phone](ESP_REGISTRATION.md#show-a-caller-photo-on-an-esp-screen),
**Options > VoIP > Receive caller images** starts on. Turn it off there or
in Home Assistant to use a plain background. The phone remembers your choice.

<img src="images/directory-photos.png" width="480" alt="Two contacts with portraits and a manually added kitchen speaker in Home Assistant">

### Import contacts and sync an address book

To copy the phonebook, use [**Contacts > Export**](CONTACT_SOURCES.md#export-contacts).
Choose CSV for a spreadsheet, vCard for a phone or VoIP Stack JSON to
compare destinations with another installation. The export covers all
matching pages. Private contacts require a separate check mark.
Numbers marked **Hide this number from Phonebook and exports** and local
SIP account links stay in Home Assistant even when you include unshared
contacts.

For a one-time import, select **Import**, choose the file and review the
preview in **Merge** mode. If an extension belongs to a phone or a speaker,
the preview names it so you can correct the file or skip the conflict.
**Replace manual contacts** removes the previous list of panel contacts.
VoIP Stack keeps accounts, groups and synchronized contacts with their
original editors. See [managed destinations](CONTACT_SOURCES.md#review-managed-destinations)
for restoring a missing media or automation contact.

For a directory you maintain elsewhere, use **Add address book**.

1. Enter the CardDAV server or address book URL and its credentials.
2. Select the books you want and choose a sync interval. Edit synced names
   and numbers on the CardDAV server. Changes flow from that server to HA.
3. Choose **Caller ID only** to show names on incoming calls, **All contacts**
   to publish the entire book or **Selected categories** to publish a subset.
4. Save, wait for the first sync and search for a known number. If a local
   number fails to match, check the home region used to interpret it.

A synced contact can identify a caller without appearing on a desk phone.
If you want a permanent destination for a forwarding rule, create a manual
contact. See [contact sources](CONTACT_SOURCES.md) for matching, imports
and the number of entries an ESP phone can display.

### Put the directory on a desk phone

**CardDAV brings contacts into HA. LDAP lets a phone look them up.** If the
handset supports LDAP, check **Reconfigure > LDAP directory** and enter
these values in the handset's directory settings.

| Setting | Example for the Kitchen account |
| --- | --- |
| Server | Home Assistant's reachable hostname |
| Port | `1389` by default |
| Search base | `ou=phonebook,dc=voip` |
| Bind identity | `uid=kitchen,ou=accounts,ou=phonebook,dc=voip` if the SIP username is `kitchen` |
| Password | Kitchen's current SIP password |

Use TLS or a protected network for the directory connection. Search for
Office on the handset. If the search works but a synced name is missing,
check **Share with phones** on the address book. See [LDAP phone setup](LDAP_PHONES.md)
for certificates, search filters and supported fields.

### Busy lamps on SIP phones

A busy lamp field (BLF) is a handset key that lights up when another extension
rings or is busy. Set a key to **BLF** and use Office's SIP username or extension
as its target. Call Office, answer and hang up. Watch the lamp follow those
changes. A voicemail lamp indicates new messages. The two indicators have
separate jobs. See [handset keys](PHONE_PROVISIONING.md#keys-and-directory).

ESP phones with a display show the same states beside each shared contact.

![P4 FULL interface with a shared contact list and BLF call states](images/p4-contacts-blf-demo.png)

_P4 FULL interface demo: shared contacts, available, ringing, in call and on hold._

## Groups and queues

| When someone calls | Choose |
| --- | --- |
| The first person to answer should take the call | [Ring group](#ring-groups) |
| The caller should wait for an available operator | [Call queue](#call-queues) |
| The caller should talk to several rooms at once | [Paging group](#paging-groups) |
| Everyone should hear everyone else | [Conference group](#conferences) |

Select **Add ring group or queue** in VoIP Stack settings for ring groups,
queues and conferences. Choose the group type, give it a name and an unused
extension, then add members. Paging has its own **Add paging group** entry.

Each group has an **Enabled** switch on its HA device. Use that switch in a
schedule to close the office at night and keep the member list for tomorrow.

### Ring groups

Create **Downstairs**, extension **110**, and add Kitchen and Office. Choose
**Ring all** to offer the call to both at once. Set a ringing limit and a
fallback destination for the group. For example, try Downstairs for 20 seconds
and then send the call to Reception.

Call **110** from a third account. When Kitchen answers, Office stops ringing.
Check what happens when nobody answers as well. A group has its own routing
rules, so configure its fallback even if individual members have voicemail.

### Call queues

Let **Kitchen** call **Support** and have **Office** take the call.

1. In VoIP Stack settings, select **Add ring group or queue > Call queue**.
   Enter **Support** as the name and set **Group settings > Extension** to **120**.
2. Under **Members in order**, add **Office** as an **Account device**.
   An operator with a tablet and a desk phone counts once.
3. Under **Fallback destinations**, set **Common fallback** to **Voicemail
   for Office (102)**. Keep the Office mailbox enabled and save.
4. Open the Office phone and make sure its operator is online, logged in
   and available. Call **120** from Kitchen and answer on Office.

Now pause Office and call again. The caller should reach the Office mailbox.
Resume Office before your next test. New queues need at least one logged-in
operator who is online with pause and Do Not Disturb turned off. If Office
is busy on another call, the caller can wait. Existing queues keep their
saved entry rules.

For several operators, add one account per row and choose **Ringing and
timing > Call distribution**. Drag rows into order if needed. Under **Queue
limits**, try three waiting callers and 60 seconds of total wait. **Hold
audio** controls what they hear. Set separate fallbacks for a full queue,
a timeout or a closed office as needed.

| Distribution | Who gets the next offer? |
| --- | --- |
| **Ring all** | All agents who can take the call |
| **Round robin with memory** | The next eligible agent after the last one offered a call |
| **Longest idle** | The eligible agent who has gone longest since finishing a call |
| **Configured order with escalation** | The first eligible agent in the list, then the next after an unsuccessful attempt |

On the Dashboard, open **Options > Your status in each queue** and choose
**Logged in**, **Paused** or **Signed out** for each queue.
Pause an agent for lunch without removing the account. Use **Pause after a
call** to give operators time to finish notes. If an available agent stays
silent, check whether that phone is busy, offline or in Do Not Disturb.

See [queue operation and activity](GROUPS_AND_QUEUES.md) for missed offers,
automatic pauses, queue statistics and handset keys.

### Paging groups

Create **Upstairs**, extension **130**, with Bedroom and Study as receivers.
From Kitchen, dial **130** and say "Dinner's ready." A one-way page asks
compatible phones to answer automatically. A handset may require you to
allow paging from your PBX first.

Turn on **Two-way audio (intercom)** in the group to let the rooms reply.
Each recipient accepts the call manually. Kitchen hears both replies, even
if they overlap. Bedroom and Study hear Kitchen but cannot hear one another.
When Kitchen hangs up, the page ends for everyone.

The **Answer window** limits how long phones have to join. **Maximum duration**
limits the whole page. Only local callers can start a live page. For a spoken
message from an automation, use [Announce](#make-an-announcement-without-a-browser).
It always sends one-way audio. [Paging details](PAGING.md) cover receiver
limits and compatibility.

### Conferences

Choose **Conference group**, give it a name such as **Family** and add the
participating accounts. Call the group to talk together. Each participant can
hear the others. In an account's **Groups and queues** settings, use **Ring
for conferences** to decide whether that phone should ring when someone
starts the conference. A member can also join by calling the group.

Use the [conference guide](GROUPS.md#conference-group) to check membership
and which calls start ringing other phones.

## Outside lines

### Configure a trunk

A trunk connects the PBX to a telephone provider or a second PBX. If all
your calls are between local rooms, you can skip this section.

1. In VoIP Stack settings, choose **Add SIP trunk**. Give the line a name
   such as **Office line**.
2. Select **Register with the provider** if the provider supplied a SIP login.
   For an address-based connection, follow the provider's instructions and
   restrict **Trusted incoming addresses** to the actual peer.
3. Enter **Provider server** and the supplied credentials. Under **Connection**,
   check the transport, port, domain and any outbound proxy.
4. Set **Incoming call destination** to Office. If this line should carry
   ordinary outside calls, choose **Default outgoing connection**.
5. Call the public number from a mobile phone. Check that Office rings and
   both sides can hear. Then call out and check which number the recipient sees.

<img src="images/pbx-add-trunk-menu-dark.png" width="460" alt="Add SIP trunk in VoIP Stack settings">

<img src="images/pbx-add-trunk-dark.png" width="460" alt="Name a line and choose whether it registers">

With multiple lines, set a preferred outgoing trunk on an account or choose
**Outgoing SIP trunk** for a particular **Call** action. See the [SIP trunk
guide](SIP_TRUNK.md) for network addresses, media, provider requirements and
large call setup messages.

### Route each incoming number

One trunk can carry several public numbers. **Caller** tells you who called.
**Called number** tells you which of your numbers they dialed.

Start with a test call to each number. Check the called number in call
activity or the automation trace. If you see the same login name for both,
edit the trunk's **Incoming calls > Called number source**. A provider might
put the public number in the **To** field while sending the same SIP username
for every call. Ask the provider which field it supplies.

Once the numbers are distinct, enable **Let automations route incoming calls**
and use the **VoIP call destination requested** trigger to send one number to Support and the
other to Office. Leave a default destination for unmatched calls. Use
[the incoming number walkthrough](INBOUND_NUMBERS.md) for number blocks,
prefix changes and a complete example.

### Choose the outgoing caller ID

Set **Outgoing caller identity** on the trunk. Use **Trunk identity** for a
single public number, **Caller identity** to present the account's configured
public number, or **Account username** for private calls between PBXs.
Set the account's public number and name in **Outgoing caller ID**. Your
provider decides which numbers it will accept. Confirm the result on a
receiving phone. See [caller identity and calls between PBXs](TRUNK_CALLER_IDENTITY.md).

### Control external calls

Accounts can call external numbers by default. To keep the hallway phone
local, open the **SIP account** device in Home Assistant and turn off
**Can call external numbers** under **Configuration**. Automations can read
or change this switch. It shares the permission set in the account editor
and by the **Set external call access** action.
Internal calls and incoming calls still work.

To allow only a caretaker's number, open the account editor and expand
**Outgoing caller ID > Allowed number exceptions**.
Enter one exact number per row with digits and an optional leading `+`.
The entries `0039061234` and `+39061234` are different. Leave the list empty
to block all outside numbers for that account. Turning the switch on and
off preserves the exceptions.

A refused call normally ends with the phone's own error tone. To tell the
person why, set **If an external call is not allowed** in the same section.
Choose an Automation contact that speaks, a colleague, a group or a voicemail
box. Follow [Explain a refused external call](AUTOMATION_DIALPLAN.md#explain-a-refused-external-call).

This permission applies to new calls, forwards and transfers through the PBX.
It affects every client sharing the account. Test one allowed destination and
one blocked destination. See [external call permissions](SERVICES.md#external-call-permissions)
for keypad menus and calls involving several accounts.

## During a call

### Audio and video calls

Video on cards is off until you turn it on. Open **Reconfigure > General
settings**, select **Enable SIP video for browser clients** and submit. To share
your own camera too, turn on **Allow browser camera transmission** on the next
page.

Answer a door station with **Send Camera** off. You can see the visitor as
soon as the station sends video. Your camera stays off until you choose to
share it. The native Android receiver handles audio calls. Use a video-capable
card or handset to see the door.

<img src="images/phone-cards/popup-video.jpg" width="640" alt="Visitor video in a call popup">

To switch headsets during a browser call, open the controls beside **Hang up**.
Select the microphone and speaker. If the browser offers no speaker selector,
change the output in the operating system.

Open **Keypad** during the call to send tones (DTMF). For example, press
**1** to choose a menu item. Before a call, the same keypad enters a number
to dial.

<img src="images/phone-cards/card-keypad.jpg" width="360" alt="Keypad for sending tones over the front door video">

### What you hear when you call

The SIP account card and Dashboard share one audio output on the same page.
Only the browser handling the outgoing call plays these tones. To choose the
local sound, open [Settings > System > Home information](https://www.home-assistant.io/docs/configuration/basic/).
Under **Region**, set **Country** and select **Save**. This setting applies
to the whole Home Assistant installation.

| What the destination reports | What you hear |
| --- | --- |
| Ringing (SIP 180) | Ringback until the call is answered, cancelled or remote audio starts. |
| Forwarded, queued or progressing (181, 182 or 183) | These updates alone start no tone. An audio offer can arrive before any sound. |
| Busy (486 or 600) | Two short busy tones. |
| Service unavailable (503) | Two short congestion tones. |

Remote audio takes priority during dialing, so a provider announcement replaces
local tones. Cancelling stops those tones. Muting your microphone only affects
what you send. Browser autoplay restrictions can prevent
playback. The **Ringtone** option below controls incoming calls separately.

The browser recognizes AT, AU, BR, CA, CH, CZ, DE, ES, FR, GB, IT, NL, PT,
SA and US. Other or missing country codes use the ITU default.

For an ESPHome phone built from these packages, add `voip_tone_country: IT`
under `substitutions` for Italian tones. Choose `"OFF"` to disable local
tones or leave the default `ITU`. In a stand-alone configuration, the
setting is `tone_country` under `voip_stack`. Rebuild and install the
firmware after changes. The `on_call_progress` trigger exposes `code` for
181, 182 and 183.

### Ringtones and automatic answering

A SIP card with an explicitly selected account starts with ringing enabled
when the browser has no saved ringtone choice. If the browser blocks sound,
interact with the page to unlock it. Existing choices take precedence.
Incoming popups ring by default. Set **Options > Ringtone** to choose the
behavior for this account on this browser, including its dashboard and popup.

For a custom ringtone, put a browser-compatible audio clip in Home Assistant
Media (up to 30 seconds and 1 MiB). Pick it under **Ringtone sound**.
The sound repeats until ringing stops. Choose **Built-in ringtone** to reset it.

To recognize a caller or tell which team is ringing, set up
[distinctive ringing and caller labels](DISTINCTIVE_RINGING.md).

Use **Auto Answer** only where an incoming call may open the room microphone
without someone pressing Answer. Grant microphone permission when prompted.
This preference follows the account. Configure a physical handset's automatic
answering separately. Companion Phone requires a manual answer.

### Forward or transfer a call

**Forwarding** decides where future calls go. Set it in
[Call routing](#choose-what-happens-when-nobody-answers).
**Transfer** moves the conversation you are having right now.

1. Press **Transfer call** on the active card.
2. Select a contact or use **Keypad** to enter an extension or SIP address.
3. Press **Transfer**. If it fails, return to the original conversation.

<img src="images/phone-cards/card-transfer.png" width="360" alt="Choosing Kitchen to take over the call with Raven">

Before moving a call between two browsers to a SIP handset or trunk, turn
off both local cameras. To introduce the caller first, use a handset with
attended transfer. Put the caller on hold, call your colleague, speak to them
and complete the transfer on the handset. In an automation use **Transfer call**.

### Hold and resume

On the SIP card or VoIP Dashboard, press **Hold** to pause a conversation.
Press **Resume** on the same account to continue. Once hold is accepted,
the PBX blocks your audio even if your phone keeps transmitting. The other
person hears a short tone every ten seconds and cannot hear or see you.
If both people press **Hold**, each must resume their own side. Resuming
keeps your previous camera choice. If the other phone rejects the request,
the current call remains available.

Use **Park** instead when you want to retrieve the call from another phone.

<img src="images/phone-cards/card-on-hold.png" width="360" alt="Phone card with Raven on hold and a Resume button">

### Parking and picking up calls

**Already talking and need to change rooms?** Press **P** on the card during
an audio call. On a SIP phone, transfer to **700**. The caller waits while
you move to another phone.

<img src="images/phone-cards/card-in-call.png" width="360" alt="Parking button P in a call with Raven">

Read the assigned slot, for example **701**. Dial that slot on the other
phone and press **Call**. The slot becomes free when you resume.

<img src="images/phone-cards/card-parked.png" width="360" alt="Raven parked in slot 701, with a button to resume the call">

<img src="images/phone-cards/card-retrieve.png" width="360" alt="Dial the assigned slot to resume the conversation">

**Still ringing in the other room?** From Office, dial **`pickup+101`**
or **`*8101`** to answer Kitchen (101). On **VoIP Dashboard**, press **Pick up**
on Kitchen's blue tile. In an automation, add the **Pick up call** action. Choose
Office as **Recovering phone**, Kitchen as **Ringing phone** and leave **Parking
slot** empty.

![Choosing the phone that rings and the phone that will answer](images/pickup-ringing-action-dark.png)

See [parking and pickup](CALL_PARKING.md) for slot numbers and time limits.

### Record a phone call

Get everyone's consent first. Enable **Show recording controls** in the
card editor. During a supported two-party call, start recording, then stop
when you have what you need. Automations can use **Start call recording**
and **Stop call recording**. Open **Media**, choose **My media** if prompted
and look in **VoIP_Stack > Kitchen** for Kitchen's recordings.
See [call recording](CALL_RECORDING.md)
for supported calls and storage.

## Missed calls and messages

### Choose what happens when nobody answers

In Kitchen's **Options > Call routing**, choose the reason for forwarding.

| Situation | Rule to use |
| --- | --- |
| Send every call straight to Office | **Always forward to** |
| Kitchen is busy or has Do Not Disturb on | **When busy or Do not disturb** |
| No client can take the call | **When unavailable** |
| A phone rings and nobody picks up | **When nobody answers** |

The account editor has the same rules under **Incoming calls**, named
**Always**, **When busy or Do not disturb**, **If unavailable** and
**If unanswered**.

For example, tick **Override PBX ringing limit**, enter **20** under **Ringing
seconds** and press **Save ringing timeout**. Then choose **Voicemail** under
**When nobody answers**. The first entry is Kitchen's own mailbox; the
**Voicemail** category lists the others. Also set **When unavailable** if
callers should leave a message when the tablet is off. A rule is saved as soon
as you choose it. The ringing time needs its own button.

<img src="images/phone-cards/softphone-routing.png" width="360" alt="Four forwarding rules, each with its destination, and the ringing time">

Tap a rule to open the list. Search for a phone or a contact, choose one of
your own numbers, or type a number or SIP address.

An unset timeout inherits the PBX limit, initially 120 seconds. Zero lets
the phone ring indefinitely, so a timeout rule will never run. Check
[phone routing](PHONE_ROUTING.md) if an automation also handles the call.

### Voicemail

1. New accounts already have a mailbox. On an older account, check
   **Enable this phone's mailbox** in Kitchen's options.
2. Set the [forwarding rule](#choose-what-happens-when-nobody-answers).
   Creating the mailbox alone leaves the ringing behavior unchanged.
3. From Office, call 101 and let it ring. Leave a message after the tone.

Open Kitchen's SIP account and expand **Voicemail greeting and access**.
Choose **Tone only**, **Play a recording** or **Read my text**. If a
[voicemail voice](VOICEMAIL.md#configure-the-mailbox-and-menu-voice) was
already configured when you created Kitchen, the greeting starts with a
short invitation to leave a message in that voice's language. Edit the
text, recording limit and optional mailbox PIN here.
The **Configure voicemail** action remains available for automations.

**Turning the mailbox off permanently deletes the messages, files, PIN and
mailbox settings.** The switch is **Enable this phone's mailbox** on the card,
**Voicemail** in the account editor and **Enable mailbox** in the action. To
stop accepting messages and keep old ones, remove the voicemail routes instead.

For spoken menus, choose a **Voicemail voice** under **Reconfigure**.
Dial `mailbox`, or `*97` on a numeric keypad, for your own messages. Dial `*98`
and enter the extension and PIN for another mailbox. Set its PIN before trying this from another phone. You can change
both star codes under **Reconfigure > Function codes**.

### Transcribe new messages

Read the address or booking number someone left without replaying the
entire message. First configure a speech-to-text provider in Home Assistant.

1. In **Settings > Devices & services > VoIP Stack**, open **Reconfigure**
   on the integration entry and choose **Voicemail transcription**.
2. Select your **Speech-to-text provider** and a **Transcription language**
   it supports. Save once for all accounts that use these defaults.
3. Edit the SIP account. Under **Account options**, enable **Voicemail** and tick
   **Transcribe new messages** directly below it. Save and leave a new message.

An account sends its recordings only while **Transcribe new messages** is on.
A new account starts with it on if a working provider and language are already
set here, so turn it off where you don't want it. A cloud provider processes
the recordings off site. Accounts with their own provider and
language keep those settings. To stop transcription without losing messages,
turn off **Transcribe new messages** and leave **Voicemail** on.

The transcript appears beside the recording. The audio remains available
if recognition fails. Transcription leaves the message unread.

### Read and listen to messages

Open the mailbox icon on the phone. The red count shows unread messages.
The icon stays until you delete the last message. Press the triangle to
call the mailbox and hear that message. Your line stays busy during playback.
Open a preview to read the full text and mark it read, even during another call.

<img src="images/mail-inbox.png" width="360" alt="Mailbox with two unread messages and a voice-only message from Reception">

<img src="images/mail-theatre.png" width="360" alt="Opened transcript with the new venue and time for a screening">

To listen without placing a call, open **Media** in Home Assistant, choose **My media** if
prompted, then open **VoIP_Stack** and the account folder. Playing a file
here leaves the mailbox's unread count unchanged. Read transcripts on the
phone card. Home Assistant filters text files out of the Media browser.

You can keep your own audio in the same folder. For example, create
`VoIP_Stack/Announcements` for spoken notices and `VoIP_Stack/Music on Hold`
for queue audio. Select the saved file from the Home Assistant media picker.

To get each recording in your inbox, set up
[voicemail by email](VOICEMAIL.md#receive-voicemail-by-email).

See [voicemail](VOICEMAIL.md) for telephone keys and how to transcribe a
saved recording.

### Send a SIP text message

Choose **VoIP Stack: Send SIP message**, select the **Recipient** and type
a **Message**. To send a transcript instead, select **Source mailbox** and
supply the **Message ID**. The receiving SIP client must support messages.
Acceptance by the client gives no read receipt. See
[SIP text messages](SERVICES.md#send-a-sip-text-message).

## Automations and Assist

Open **Settings > Automations & scenes > Create automation**. Start with
an empty automation. Under **When**, use **Add trigger > By type** and
search for the relevant call or phone event.

For a [first greeting](AUTOMATION_DIALPLAN.md#create-your-first-greeting-in-the-editor),
choose **VoIP call received**, set **Automation contact device** to your
contact and leave the other filters empty. Add **Speak to the caller**.
Select a text-to-speech provider, enter the message and call the contact
from a phone to try it.

| What should happen? | When to run the automation |
| --- | --- |
| Route night calls before anyone wakes up | **VoIP call destination requested**, before the first phone rings |
| Greet a caller or send a notification | **VoIP call received** |
| Try another room after 15 seconds | **VoIP call unanswered**, with **Time without an answer** set to 15 seconds |
| Pause music and resume it later | **VoIP call connected** and **VoIP call ended** |
| Respond to a key during a conversation | **VoIP call keypad digit received** |
| Light a lamp for missed messages | **Phone mailbox changed**, then the **Phone has voicemail** condition with **Unread messages only** |

See [all call triggers and filters](AUTOMATION_DIALPLAN.md#choose-when-to-intervene).

### Choose the calling phone in the editor

Under **Then do**, search for **VoIP Stack: Call**. The calling phone is
where the conversation starts. The destination is who should ring.

![Finding Call in the action picker](images/call-action-picker-dark.png)

Choose the phone by name. For example, choose Kitchen if the person
standing in the kitchen wants to talk to Office.

![Choose a calling phone](images/call-phone-picker-dark.png)

Set **Destination** to Office and run the action while Kitchen is available.

![Calling phone and destination in the editor](images/call-action-fields-dark.png)

To have the system speak when someone answers, choose an Automation contact
as the caller, wait for an answer, use **Speak to the caller**, then **Hang up**.

### Build a keypad menu

Give the [Automation contact](#add-a-contact) **Welcome** extension **200**.
Start a Home Assistant automation with **VoIP call received** and select
**Welcome**. In this example the caller can press **1** for the kitchen
as soon as they hear the word "kitchen".

**1. Play the greeting.** Add **Wait for keypad input**. Open **Optional prompt**,
then choose a text-to-speech provider and enter the message or select an
audio file. The first digit stops the greeting and counts toward the answer.

<img src="images/keypad-prompt.png" width="390" alt="Optional prompt in Wait for keypad input with a speech provider and a two-choice greeting.">

**2. Accept one digit.** Stay in the same action. Collapse **Optional prompt**
and expand **Options** just below it. Change **Maximum digits** from `32`
to `1`. The first digit now completes the choice immediately, even with
**Pause between digits** set to three seconds. The total waiting limit
includes the greeting.

<img src="images/keypad-maximum-digits.png" width="390" alt="Options in Wait for keypad input with Maximum digits set to 1.">

**3. Route the call.** Add **Choose**. In the first branch add
**Caller keypad input matches**, select **Input collection completed**
and set **Expected digits** to `1`. Add **Forward call** to **Kitchen**.
Use a second branch for `2` and choose its destination. In the default
branch, forward to **Office** so callers who stay silent can reach someone.

<img src="images/automation-keypad-condition.png" width="390" alt="Caller keypad input matches checks for a completed entry equal to 1.">

Call **200** locally and try both choices and silence before routing an
outside number to **Welcome**.

For a greeting that must finish before the caller can enter digits,
place **Speak to the caller** before **Wait for keypad input** and leave
**Optional prompt** empty. An optional end key finishes the entry and
is excluded from the collected digits.

![Text-to-speech action with the message and voice selected](images/tts-action-dark.png)

For a key pressed after a person answers, use the
[connected call recipe](AUTOMATION_DIALPLAN.md#dtmf-during-a-connected-call).
**Send keypad input** sends tones in the other direction, for example to navigate
another phone system's menu.

### Make an announcement without a browser

Choose **Announce**, select a phone or the Upstairs paging group and supply
a spoken message or audio file. For example, have the washing machine's
finished cycle trigger "Laundry is ready" upstairs. The receiving phones
must support paging. Busy phones are skipped. To hear replies, place a
live call to a [two-way paging group](#paging-groups).

### Notify a phone when the dashboard is closed

Use **VoIP call received** with Kitchen as the destination. Send the
Companion app an actionable notification. Its Answer button opens
`/?voip_answer=1` in Home Assistant. Set up the receiving browser's call
popup and grant microphone access first. Clear the notification when the
call ends so an old doorbell alert cannot be mistaken for a live call.

Follow the [doorbell notification example](AUTOMATION_DIALPLAN.md#actionable-doorbell-notification)
for the complete automation. For a native Android call screen, see
[Android incoming calls](#android-incoming-calls).

### Make Assist callable

For one role, you need one Home Assistant voice assistant. For both roles,
keep your home assistant and create a second one for Reception. Use separate
conversation agents so outside callers only get telephone controls.

In **VoIP Stack > Add telephone assistant**, select the voice assistant
under **Assist pipeline** and assign an unused extension. Dial it from a
phone. An existing **Include voice assistant** extension in **Reconfigure**
stays internal. Keep it when adding Reception.

[Set up the two roles, test a transfer and route an outside call](ASSIST_INTENTS.md#do-i-need-two-voice-assistants).

For the reverse task, saying "Call Kitchen" to a voice satellite, enable
**Enable Assist intents** under **Reconfigure > General settings**. Copy the
[sentences for your language](ASSIST_INTENTS.md#install-or-update-your-sentences)
into the Home Assistant configuration directory, for example
`custom_sentences/en/voip_stack.yaml`, and run the `conversation.reload`
action. The phone that heard the request places the call.

### Recover a ringing call from an automation

When Kitchen rings, offer the call to Office if Office is idle.

1. Choose **Phone state changed**. Set **Phone** to Kitchen and **To** to
   Ringing. Leave **From** unset.

![Kitchen starts ringing](images/phone-state-trigger-dark.png)

2. Under **And if**, choose **Phone is in state** and select Office and Idle.

![Check whether Office is idle](images/phone-state-condition-dark.png)

3. Add **Pick up call**, choose Office as **Recovering phone** and set
   **Wait for answer**. The trigger already identifies the ringing call.
   Leave **Ringing phone** and **Parking slot** empty.

![Pickup using the call identified by the trigger](images/pickup-action-dark.png)

Call Kitchen from a third phone, then answer Office to finish the pickup.

### Check phone state in a script

For a simple decision, use **Phone is available** or **Phone has voicemail**.
For several details at once, use **Get phone state** and save its response
in a variable. The script can then inspect the call and message counts
from the same moment.

![Read Office's state from the action editor](images/get-phone-state-action-dark.png)

## Maintenance and troubleshooting

### Update an existing installation

Read the [migration notes](BREAKING_CHANGES.md), update VoIP Stack from
the Marketplace and restart Home Assistant. Reload each dashboard and
make a local call. ESP phones keep their installed firmware until you
[rebuild and upload it](../yamls/README.md#how-to-use).

### Rename Home Assistant entities

Open **Settings > Devices & services > Entities** and edit the entity ID.
The phone keeps its extension and settings. Cards using automatic phonebook
selection follow the change. Update any IDs typed into YAML or templates.

### When something goes wrong

| Symptom | First check |
| --- | --- |
| No phone rings | Call the extension directly. Check registration, Do Not Disturb and forwarding. In the SIP account editor, check **Account options > Enable account**. |
| `This browser is already handling another phone call.` | The calling tab is busy. Answer on another device or in a different browser. |
| A card works only on one view | Enable [call popups](#receive-calls-over-other-home-assistant-views) on that browser. |
| The call connects but nobody hears you | Check the selected microphone, browser permission, HTTPS and mute. Test a local call before trying the trunk. |
| No picture from the door station | Turn on **Enable SIP video for browser clients** under **Reconfigure > General settings** and **Allow video calls** under the account's **Account options**. |
| Video arrives but the visitor cannot see you | Turn on **Allow browser camera transmission** on the page after **General settings**. Then enable **Send Camera** on the card and allow camera access. |
| The mailbox is empty | Check the unanswered route and the ringing limit. Call again and leave a message after the tone. |
| Only outside calls fail | Check trunk status, the account's calling permissions and the number sent to the provider. |
| A SIP phone will not register | Check its SIP username and password. After repeated wrong passwords its address can be blocked, so look under **VoIP Stack > Banned IPs**. See [phones that cannot register](ACCOUNTS_AND_CLIENTS.md#check-a-phone-that-cannot-register). |

Open **Activity** for the affected device and find the call by time.
In the Home Assistant logs, follow the same call number. An arrow
`->` shows where the call went. A double arrow `<->` marks the two
parties talking. Use debug logging to investigate a specific failure,
then turn it off. In **Reconfigure > General settings > Diagnostics**, leave
**Show sensitive data (DTMF, PINs, etc.)** off when collecting logs to share.

See [troubleshooting](troubleshooting.md) for diagnostic steps and
[the service reference](SERVICES.md) for action parameters.

## Action index

In the Home Assistant automation editor, choose **Add action** and search for **VoIP Stack**. The first column shows the English action name. Use the ID in YAML.

### Make and manage calls

| Action | YAML ID | What it does |
| --- | --- | --- |
| Call | `voip_stack.call` | Dial from a phone. An Automation contact can also place an audio call and wait for an answer before the next step. |
| Answer call | `voip_stack.answer` | Answer a ringing call on the selected phone. |
| Decline call | `voip_stack.decline` | Reject a ringing call. |
| Hang up | `voip_stack.hangup` | End the current call. |
| Set send video | `voip_stack.set_send_video` | Turn the local camera on or off for this call in the card or popup handling it. Incoming video and saved settings stay unchanged. |
| Get phone state | `voip_stack.get_phone_state` | Check a phone's status, calls and mailbox counts. |

### Move a call

| Action | YAML ID | What it does |
| --- | --- | --- |
| Forward call | `voip_stack.forward` | Send a ringing or active call to a destination or to the extension the caller entered. |
| Transfer call | `voip_stack.transfer` | Move a connected SIP call to another destination. |
| Hold call | `voip_stack.hold` | Pause an active browser conversation on the selected account. |
| Resume call | `voip_stack.resume` | Continue a conversation that this account placed on hold. |
| Park call | `voip_stack.park` | Leave a connected audio call in a numbered slot so another phone can retrieve it. |
| Pick up call | `voip_stack.pickup` | Take a call ringing on another phone or retrieve a call from a parking slot. |

### Handle callers and keypad menus

| Action | YAML ID | What it does |
| --- | --- | --- |
| Wait without answering | `voip_stack.wait_unanswered` | Keep the call ringing for a set time. If this is the last step, the call ends unanswered. |
| Speak to the caller | `voip_stack.tts_say` | Read a message aloud on the Automation call and wait for speech to finish. |
| Ask a question | `voip_stack.ask_question` | [Ask for a spoken answer or a key](AUTOMATION_DIALPLAN.md#ask-for-a-spoken-or-keypad-confirmation) and use the reply in the next step. |
| Play audio to the caller | `voip_stack.play_media` | Play an audio file on the Automation call. The next step runs when playback finishes. |
| Wait for keypad input | `voip_stack.wait_for_dtmf` | Collect digits with an optional prompt that the first key interrupts. A three-second pause completes the entry. Use the result in a condition or forward to that extension. |
| Send keypad input | `voip_stack.send_dtmf` | Send keypad digits to the other end of an Automation call or a connected phone call. |

### Choose how incoming calls are handled

| Action | YAML ID | What it does |
| --- | --- | --- |
| Select inbound call destination | `voip_stack.select_inbound_destination` | Choose where a new incoming call goes, for example to a ring group or Assist. |
| Advanced: Apply route decision | `voip_stack.route` | Decide how to handle a pending inbound SIP call, for example by forwarding it, returning busy or keeping the default route. |
| Advanced: Set call deadline | `voip_stack.set_deadline` | Set a timer while calling or ringing. When it expires, an event lets your automation decide what happens next. |
| Advanced: Cancel call deadline | `voip_stack.cancel_deadline` | Cancel the timer and leave the call in its current state. |

### Make an announcement

| Action | YAML ID | What it does |
| --- | --- | --- |
| Announce | `voip_stack.announce` | Send speech or an audio file to phones or paging groups. Busy phones are skipped. |
| Stop announcement | `voip_stack.stop_announcement` | Stop one announcement by its ID and end its calls. |

### Manage voicemail and send messages

| Action | YAML ID | What it does |
| --- | --- | --- |
| Configure voicemail | `voip_stack.set_voicemail_settings` | Set up the mailbox, greeting, PIN and transcription separately from forwarding. **Disabling a mailbox permanently deletes its messages, files, PIN and settings.** |
| Send call to voicemail | `voip_stack.send_to_voicemail` | Hand the call to an enabled mailbox after any custom greeting. The mailbox ends the call after recording. |
| Get voicemail message | `voip_stack.get_voicemail` | Get the existing message file and media ID while keeping its read status. |
| Transcribe voicemail | `voip_stack.transcribe_voicemail` | Turn a saved message into text with a Home Assistant speech-to-text service. Its read status stays the same. |
| Send SIP message | `voip_stack.send_message` | Send text or a saved transcript to a registered SIP account. Acceptance alone gives no read receipt. |

### Record a conversation

| Action | YAML ID | What it does |
| --- | --- | --- |
| Start call recording | `voip_stack.start_recording` | Record both sides of a connected call when audio passes through Home Assistant. |
| Stop call recording | `voip_stack.stop_recording` | Finish the recording and get the file while the call continues. |
| Get call recording | `voip_stack.get_recording` | Get the saved recording's file path and Home Assistant media ID. |
| Delete call recording | `voip_stack.delete_recording` | Delete a recording and its details. |

### Set phone preferences

| Action | YAML ID | What it does |
| --- | --- | --- |
| Set do not disturb | `voip_stack.set_dnd` | Turn Do Not Disturb on or off for a SIP account. |
| Set auto answer | `voip_stack.set_auto_answer` | Choose whether running browser clients answer automatically for this account. |
| Configure account settings | `voip_stack.set_account_settings` | Save the assigned person, extension, group membership or automatic answering preference. |
| Configure phone routing | `voip_stack.set_phone_settings` | Set the outgoing trunk and routing rules for future calls. Leave fields out to keep their current values. |
| Set external call access | `voip_stack.set_external_call_access` | Allow or block new outgoing trunk calls for a phone, including forwards and transfers. Incoming, internal and ongoing calls stay available. |

### Manage groups and queues

| Action | YAML ID | What it does |
| --- | --- | --- |
| Set phone group membership | `voip_stack.set_phone_memberships` | Choose an account's ring groups, queues, conference groups or paging groups. Paging membership requires an administrator. |
| Set phone queues | `voip_stack.set_phone_queues` | Choose which queues a SIP account belongs to. |
| Set queue operator state | `voip_stack.set_queue_agent_state` | Log an existing queue member in or out, or pause and resume new assignments. |
| Configure queue | `voip_stack.configure_queue` | Change an existing queue's ringing, capacity, fallback destinations or hold audio. |
| Get queue state | `voip_stack.get_queue_state` | Check the queue rules, waiting callers and available operators now. |
| Get queue activity | `voip_stack.get_queue_activity` | Review individual queue events saved by Home Assistant Recorder. Requires an administrator. |
| Get queue metrics | `voip_stack.get_queue_metrics` | Review call counts, wait times and operator workload for a period covered by Recorder. Requires an administrator. |

### Maintain the shared phonebook

| Action | YAML ID | What it does |
| --- | --- | --- |
| Add Phonebook Contact | `voip_stack.add_contact` | Add a manual contact or replace an existing one. |
| Find contacts | `voip_stack.find_contacts` | Search by name, organization or number and use the visible numbers in an automation. |
| Update contact | `voip_stack.update_contact` | Change a name, an email address, one type of number or the default number. |
| Remove Phonebook Contact | `voip_stack.remove_contact` | Remove one manual contact by name. |
| Export Phonebook | `voip_stack.export_phonebook` | Get a private JSON export of the phonebook as an administrator. |
| Set Phonebook Contacts | `voip_stack.set_contacts` | Replace the manual contact list with a JSON import. Ring groups included in the import also update the shared groups. |
| Clear Phonebook Contacts | `voip_stack.clear_contacts` | Remove all manual contacts. |
| Refresh phone directory | `voip_stack.push_phonebook` | Refresh the shared directory and ask configured physical phones to refresh their LDAP directory. |

### Manage local SIP accounts

In `voip_stack.create_account` and `voip_stack.set_account_settings`, use
`person: person.raven` to [assign a person](#assign-a-person-to-a-sip-account)
or `person: ""` to clear the assignment. Omit `person` to keep the current
value, including when replacing an account. The administrator responses to
`create_account` and `list_accounts` include `person` only when assigned.

| Action | YAML ID | What it does |
| --- | --- | --- |
| List SIP Endpoint Accounts | `voip_stack.list_accounts` | Review accounts, assigned people, external call permissions and number exceptions as an administrator. Passwords stay hidden. |
| Create SIP Account | `voip_stack.create_account` | Create or replace a local account for a SIP phone that registers with Home Assistant. |
| Enable SIP Endpoint Account | `voip_stack.enable_account` | Allow the account to register again. |
| Disable SIP Endpoint Account | `voip_stack.disable_account` | Block registration and clear the current registration. The account stays saved. |
| Rotate SIP Endpoint Password | `voip_stack.rotate_account_password` | Generate a new password and clear the current registration. Save the password from the administrator response and update the phone. |
| Remove SIP Endpoint Account | `voip_stack.remove_account` | Delete the account and clear its current registration. |

### Set up physical phones

| Action | YAML ID | What it does |
| --- | --- | --- |
| Refresh catalog of supported phone models | `voip_stack.refresh_phone_profiles` | Download the latest catalog of supported models. Update existing phones' setup instructions separately in their settings. |
| Prepare phone provisioning | `voip_stack.provision_phone` | Prepare the current configuration for the phone to download. |
| Get phone provisioning state | `voip_stack.get_phone_provisioning_state` | Compare the prepared and downloaded versions. A download alone cannot confirm that the phone applied the settings. |
| Rotate phone provisioning credential | `voip_stack.rotate_phone_provisioning_token` | Invalidate the old download link. Set the new private URL on the phone before its next download. |

### Troubleshoot as an administrator

| Action | YAML ID | What it does |
| --- | --- | --- |
| Reload card associations | `voip_stack.reload_card_associations` | Read saved dashboards again to update which cards belong to each account. |
| Capture SIP signaling | `voip_stack.capture_sip` | Start before a test call and stop afterwards to get a temporary capture for Wireshark. It contains SIP signaling, including numbers and addresses. Audio is excluded. |
