# User guide

This guide describes the normal VoIP Stack workflow from installation to the
first local, SIP and trunk calls, then explains the everyday PBX controls.
ESP hardware is optional: you can use Home Assistant cards and ordinary SIP
phones on the same account. For the difference between an account, client,
contact and trunk, see [accounts and clients](ACCOUNTS_AND_CLIENTS.md) and
[basic concepts](CONCEPTS.md).

## Find the task you need

| I want to... | Start here |
| --- | --- |
| Choose which phone places a call | [Calling phone picker](#choose-the-calling-phone-in-the-editor) |
| Choose a card or Dashboard | [Available card views](#choose-a-card-view) |
| Receive a popup over another HA view | [Global call popups](#receive-calls-over-other-home-assistant-views) |
| Add a provider or another PBX | [SIP trunks](#configure-a-trunk) |
| Send an unanswered call somewhere else | [Ringing timeout and forwarding](#choose-what-happens-when-nobody-answers) |
| Move an answered call to someone else | [Transfer a call](#forward-or-transfer-a-call) |
| Leave and listen to messages | [Voicemail](#voicemail) |
| Continue a conversation on another phone | [Parking and pickup](#parking-and-picking-up-calls) |
| Call a phone and play an announcement | [Announcements](#make-an-announcement-without-a-browser) |
| React when a phone rings or its mailbox changes | [Native automation tools](#phone-state-in-automations) |

The screenshots use Home Assistant's visual editors. Choose phones by their
names; HA stores the identifiers for you.

**Release scope:** stable **2026.12.0** includes the Dashboard, global popups,
shared SIP accounts, persistent LDAP directory, queues, paging, physical-phone
provisioning and managed ESP registration, with matching firmware where applicable.
Compact phone cards, routing, groups, voicemail, recording, parking, pickup and
SIP BLF/MWI are also available in the earlier **2026.11.0** release.
Choose the intended release in HACS, restart HA and refresh its frontend after
an update. The [changelog](../CHANGELOG.md) retains release history.

## Install Home Assistant VoIP Stack

1. Open HACS and download **VoIP Stack**.
2. Restart Home Assistant.
3. Open **Settings > Devices & services > Add integration**.
4. Select **VoIP Stack**.
5. Keep SIP port `5060` and RTP base port `40000` unless another service uses
   them.
6. Set **Advertise host** only when automatic detection does not produce an
   address reachable by every phone.

In **2026.12.0**, the first setup creates one SIP account. Its default name
comes from the Home Assistant location name, for example `Casa`. Save a card
associated with this account and keep that HA page open, register a SIP client,
or enable call popups once on the receiving device. The enabled popup association
keeps the account callable when its app or dashboard is closed. Another card or handset on that account does not create another
extension. The earlier **2026.11.0** release creates a legacy browser phone instead; use
the stable card labels below when selecting it.

## Add the dashboard phone

1. Add the **VoIP Stack card** to a dashboard.
2. Select **SIP account** mode, or **Home Assistant softphone**
   on the earlier **2026.11.0** release.
3. Choose the account created during setup in **SIP account**, or the stable
   phone in **Home Assistant phone**, for example `Casa`. Select it by name in
   the visual device picker; you do not need to look up its ID.
4. Save the card.
5. Grant microphone permission when the browser asks. Grant camera permission
   only when this phone must transmit video.

After saving, the card controls the phone you selected. Incoming calls for that phone
move every connected card bound to the same Device to `ringing`. The browser
that answers becomes the media owner.

### Share one account across your phones

An HA **SIP account** card, an ESP, Zoiper and a desk phone can all use the same
account and extension. Incoming calls ring every available client; the first
answer connects the call and the other clients stop ringing.

1. Open **Settings > Devices & services > VoIP Stack** and the configuration
   gear for the account you want to share. An ESP already enrolled in VoIP Stack
   has its own **SIP account** here, ready to use.
2. Enter that account's **SIP username** and **SIP password**, together with your
   HA server's SIP address and port, in Zoiper or the other SIP phone.
3. For an HA card, choose **SIP account** mode and select that account. The card
   uses your HA login, so you do not enter the SIP password in it.

This works with any SIP account, whether you first used it on a card, an ESP or
another phone. See [accounts and clients](ACCOUNTS_AND_CLIENTS.md).

### Choose a card view

The visual card picker exposes two public card types: **VoIP Stack Card** and
**VoIP Dashboard**. Choose the existing phone by name in the
visual editor. The compact `custom:voip-stack-card` has three modes:

| Mode | Select | Media owner |
| --- | --- | --- |
| `sip_account` | An existing SIP account | The answering browser or Companion session |
| `esp_mirror` | An existing physical ESPHome phone | The ESP phone |
| `phonebook` | Shared directory, without another phone | No separate media session |

The `custom:voip-stack-dashboard-card` uses one selected `device_id`, with no
mode field. It combines extension status, contacts and the selected HA or ESP
phone's call controls. Its visual editor asks for **Calling phone**. Its saved
YAML has this shape:

```yaml
type: custom:voip-stack-dashboard-card
device_id: <phone_device_id>
```

Choose the phone by name in the visual editor. See the
[Dashboard demo at the top of the README](../README.md#voip-stack-for-home-assistant-and-esphome).

The phonebook mode shows the shared contacts without creating another phone.
Select a contact from a phone's card to use it as the destination.

![Shared phonebook with demo room phones and a door station](images/phone-cards/phonebook.png)

<a id="browser-phone-availability"></a>

### Account availability and closed browsers

An enabled account is callable with a valid, unexpired SIP registration, a
live HA document, or an enabled popup receiving association saved in HA.
The enabled popup association remains a receiver while the app or dashboard is
closed. A saved card alone does not do this. With none of these receivers, the
account's `unavailable` rule applies; an offered call that is not answered reaches
`no_answer` instead. An association does not create a live browser connection or
supply audio before its frontend opens and prepares its microphone.

Cards, dashboards and popups in the same HA document share one terminal runtime.
Navigating HA panels or closing a view keeps that document contact and any
owned call media. Closing the connection withdraws presence; an unobserved
connection loss expires its server lease. Browser visibility, CONTROL,
microphone permission, URL scheme and media READY do not filter online presence.
HA authorization still protects commands, private data and media.

Browser answer/originate uses the shared runtime's audio preparation. The PBX
publishes its authorized descriptor before waiting for READY. A failure before
answer rejects only that browser candidate; other candidates can continue, and
the document remains online while connected. Opening a card during a handset
call observes the account without acquiring that call's media. Automatic answer
runs in the document runtime even when no card is mounted.

After editing a YAML dashboard, use **Reload card associations** to reread its
saved configuration. On upgrade from 2026.11, legacy `ha_softphone` mode is
read automatically and normalized to `sip_account`; existing `card_mode` and
`device_id` references remain valid. No manual YAML change is required. See [account/document presence](ACCOUNTS_AND_CLIENTS.md#availability-and-live-documents)
for lease parameters and migration details.

### Receive calls over other Home Assistant views

Optional global call popups are available for an
existing account. This associates the HA client with that account, rather than
creating another card type or another phone to provision.

1. Open the intended phone under **Settings > Devices & services > VoIP Stack**
   and choose **Visit** on its Device page. Alternatively, open the phone
   card's **Options > Call popups**.
2. Select the existing **SIP account**.
3. Enable **Receive call popups on this device** and choose **Save**.
4. Allow microphone access and enable browser audio when prompted. Allow
   camera access only if you want to transmit video.

<table>
  <tr>
    <td width="50%"><img src="images/voip-popup-settings.png" alt="Enable call popups for an existing SIP account"/></td>
    <td width="50%"><img src="images/voip-popup-ringing.png" alt="Incoming call displayed over another Home Assistant view"/></td>
  </tr>
</table>

In **Options > Call popups > Popup size**, choose **Standard** (up to 560 px),
**Large** (up to 960 px) or **Full screen** for a wall tablet, then save.
The size applies to this browser only. Full screen fills the Home Assistant
view and follows screen rotation. Minimizing a call keeps its audio connected.

The association is saved in Home Assistant for this user and browser or
Companion instance. The local preference controls whether that instance shows
popups. Repeat the choice on each receiving device; it does not assign the
account globally to every browser used by that HA user. Finish the current call
before selecting a different account for the popup.
If you reset the saved frontend data, select the account and enable popups again
on that device.

On each smartphone, choose the receiving VoIP account in **Call popups**. For
example, select **Home phone** here and select **Home phone** as **Destination**
in the **VoIP call received** trigger. The `notify.mobile_app_...` action selects
the physical smartphone that gets the notice; the popup preference selects the
account. The primary Answer URL is `/?voip_answer=1`: it prioritizes that account's
incoming popup, otherwise the unique ringing account among phone cards in the
opened page. Two different ringing accounts require an explicit choice.

To turn popups off, clear **Receive call popups on this device** and save.
The selected phone is remembered together with the disabled preference.
Reloading a view, reconnecting to HA or restarting HA does not enable it again.
Other tabs at the same HA address follow the saved choice. Turning popups off
removes that instance's closed-app receiving association; another enabled popup,
live document or SIP registration can still keep the account callable. This does
not change DND/Auto Answer or hang up media already owned by a phone card.

To receive an operating-system notification while the app is closed, configure
the [native HA notification automation](AUTOMATION_DIALPLAN.md#actionable-doorbell-notification).
No dashboard needs to be opened before each call. Answer opens the frontend and
prepares its microphone/audio before connecting the same call. The notification
has one Answer button; tapping its body opens HA. Its two-trigger automation
clears the same notification tag when the call ends, including after forwarding.
Dismissing it removes only the notice, leaving the original ringing timeout and
configured fallback in place. The popup setting does not turn Companion into a
native SIP phone.

Incoming calls now open over other HA views, including views without a phone
card. The popup uses the same call controls and media as that phone's card.

| Action | Result |
| --- | --- |
| X, Esc or Back | Minimize the active call; audio continues during a connected call. |
| Tap the small caller/timer bar | Reopen the same call. |
| Decline while ringing | Reject the identified incoming call. |
| Hang up while connected | End the call and release its media. |

<img src="images/voip-popup-minimized.png" width="113" alt="Minimized call with caller, duration and explicit hangup control"/>

<details>
<summary>Video popup demonstration</summary>

![Video in the global call popup](images/voip-popup-video-demo.png)

Doorbell video-call demonstration in the global popup, using an illustrative
gate-camera feed.

</details>

During a connected call, keep the HA frontend open. Browser permissions and
mobile background suspension still apply. In the Companion app this runs inside the existing
WebView, without a native operating-system call channel. Use the
[notification recipe](AUTOMATION_DIALPLAN.md#actionable-doorbell-notification)
to open and answer a particular ringing call. To send callers to Assist or
another destination, choose a routing automation before terminating the call.

To open a particular phone-card view instead, use the recipe's
`/lovelace/voip?voip_answer=1&voip_account=...` variant with the account name or
extension. Global popups may remain disabled when that view has its receiving
card. `voip_call_id` is optional when the link must match one original call
exactly. Allow Companion microphone permission; if the WebView requests a tap to
activate audio, use **Answer** on the card. The browser prepares media before
sending Answer to HA. Notification delivery alone does not run a background
microphone or an Android call service.

## Read the phone card

The same icons are used in audio and video mode. The compact-card screenshots
use the Frosted Glass Dark theme with demo contacts and illustrative call states.

![Idle phone with keypad and options icons](images/phone-cards/softphone-idle.png)

![Incoming call with Answer and Decline controls](images/phone-cards/softphone-ringing.png)

| Control | What it does |
| --- | --- |
| Keypad (nine dots) | Enter a number, contact name or SIP URI. During a call, send DTMF digits. The icon changes to Contacts when it can return you to the phonebook. |
| Voicemail (two linked circles) | Open this phone's messages. It appears when messages are available and the phone is idle, not during dialing, ringing or an active call. |
| Transfer (handset with arrow) | Open the existing contact/keypad view to choose where to send the current call. Confirm with **Transfer**. |
| P | Park the established audio call. The returned slot is the number to dial to retrieve it. |
| Options (sliders) | Open this phone's answer, DND, mailbox, audio/video and routing settings. |
| Call / Hang up | Start the selected call or end the current conversation. In video mode, use the handset icon in the translucent bottom bar. |

![Phone options with audio, video and routing settings](images/phone-cards/softphone-options.png)

Options includes auto-answer, DND, mailbox, ringtone and media-device settings,
plus extension, group and queue membership. Under **Queues**, choose the queues
this account belongs to; each queue's **Available**, **Paused** or **Logged out**
control changes the operator state separately from membership. See
[groups and queues](GROUPS_AND_QUEUES.md) for queue policies and fallbacks.
The operator-state selectors also work when an ESP mirror is the only phone
card on that page. In ESP mirror mode these controls operate the selected
ESP's existing queue membership, and audio remains on that physical device.
For a browser client, **Send Camera** controls the camera of that card or popup.
In ESP mirror mode it uses the physical phone's native camera control.
Receiving video remains independent. For example, a dashboard phone with Send
Camera off can call a Companion phone and receive its camera when that phone
answers with Send Camera on.
Disabling **Enable this phone's mailbox** deletes its messages and settings.

For a browser phone, Options also selects the microphone, speaker and camera.
These device selections are shared by the cards in that browser or Companion
session. Leaving a selector unset keeps the current choice. During a call,
the tune button beside Hang up opens these controls, so you can change a headset
or camera without ending the call. Speaker routing depends on browser support;
otherwise choose the output in the operating system.

To use a custom sound, put a short audio file in a Home Assistant Media folder.
Open **Options** on the account card or Dashboard and choose **Ringtone sound**.
Open a folder in the list to see its audio files. Choose **Parent folder** to go
back or **Built-in ringtone** to restore the original sound.

**Ringtone** still switches ringing on or off. Choosing a sound leaves the
switch unchanged. A new card starts silent. A browser opted into incoming
popups rings by default until you choose otherwise. An explicit setting applies
to the card, Dashboard and popup for that account in this browser.

VoIP Stack saves the local Media item ID in the browser. At the start of
ringing it requests a fresh playback URL from Home Assistant. The sound loops
until ringing ends. Choose audio the browser can decode, up to 30 seconds and
1 MiB. If the file is unavailable, too large, unsupported or slow to load, the
built-in tone plays for that call. Browser autoplay rules still apply. ESP
phones keep their existing local ringtone.

**Microphone anti-alias filter** is enabled by default and saved per browser and
logical phone. A change takes effect when the next call opens its microphone.
The filter adds processing only when the negotiated transmit sample rate is
lower than the browser's capture rate. It is separate from the ESP's AEC/AFE
configuration. DND and Auto Answer belong to the account in HA. Send Camera,
browser device selection, ringtone and microphone filtering are client
preferences; other clients sharing the account keep their own camera choices.

Occupied parking slots appear as a left-aligned bullet list. Other phones that
are calling, ringing or busy appear on the right, with the bullets at the right
edge and the text in its normal reading order. These are backend call states,
shared with SIP BLF; external PBX extensions are not automatically monitored.
The phone you are currently speaking to is already shown in the call status
and is omitted from the activity list.

The lists do not move or resize Call, Answer, Decline or the toolbar icons.
Lists fit the space beside the call controls and scroll when necessary.
Empty lists occupy no space. They are hidden while
the keypad, options or video view needs that space. Voicemail stays in its own
button and is not duplicated in these lists.

![An established audio call, with Parking available](images/phone-cards/softphone-call.png)

The keypad closes when you start or answer a call. Open it again if an IVR or
door station needs DTMF. On short video cards it scrolls above the call bar.

The [historical MOBOTIX video-call capture](https://github.com/n-IA-hane/esphome-intercom/blob/ded4014ab83e1c73333b377e867490450afaa24b/docs/images/pbx-mobotix-video-green.png)
shows video received from a real door station in the VoIP Stack Home Assistant
card. **P is available for supported SIP video calls** when the PBX reports
that the call supports video parking. Unsupported video paths keep it disabled.
Switching off Send Camera alone does not make a call audio-only when the peer
is sending video. See [parking and pickup](CALL_PARKING.md) for supported media.

![DTMF keypad open during a call](images/phone-cards/softphone-dtmf.png)

Automations can use `voip_stack.send_dtmf` on an Automation contact's call or
on a phone's established call. The action uses the call's existing negotiated
RTP event sender, falling back to its actual SIP INFO dialog when needed.
It shares the same media transport and cleanup owner as speech and playback.

Inside a native VoIP call trigger, send the digits without selecting a phone.
As with `tts_say`, the Automation contact answers its incoming call if needed.
An ordinary HA automation can also originate from an Automation contact and
then send digits to the destination:

```yaml
- action: voip_stack.call
  data:
    source_automation: Door controller
    destination: Front door
    answer_timeout: 30
  response_variable: door_call
- action: voip_stack.send_dtmf
  data:
    digits: "1234#"
    duration_ms: 160
    gap_ms: 100
- action: voip_stack.hangup
```

The same execution binds the returned call and generation automatically.
When it owns multiple outgoing calls, pass `call_id: "{{ door_call.call_id }}"`
and `expected_generation: "{{ door_call.generation }}"` to select one.
The action does not transfer control to another automation execution. Digits,
TTS, media playback and waits share the application's operation lock, so wait
for one action to finish before starting the next. `wait_for_dtmf` receives
the remote peer's reply on both incoming and outgoing Automation calls.

For a normal phone call, select its SIP account device. When that phone has
more than one live call, supply `call_id`; `expected_generation` can guard a
stored call reference. This path reuses its active browser or PBX relay:

```yaml
action: voip_stack.send_dtmf
data:
  device_id: YOUR_SIP_ACCOUNT_DEVICE_ID
  call_id: "{{ active_call_id }}"
  expected_generation: "{{ active_call_generation }}"
  digits: "1234#"
  duration_ms: 160
  gap_ms: 100
response_variable: keypad_result
```

The optional response contains `call_id`, `generation`, normalized `digits`
and the number `sent`. Success means the negotiated sender completed, not
that the remote IVR accepted a command. An unauthorized phone,
ambiguous call, changed generation, inactive sender or failed SIP INFO produces
an action error. Ending the call cancels the sequence before another digit.
Application control follows the authorization of the other Automation actions:
internal HA automations and authenticated administrators are allowed, and
the existing controller and generation must still own the call. Phone actions
retain their native phone control permission. Other local applications, such
as an Assist or mailbox session not owned by an Automation contact, are not
implicitly taken over by this action. The action does not synthesize in-band
tones when neither negotiated RTP events nor SIP INFO are available.

For parking and retrieval, follow the [parking walkthrough](CALL_PARKING.md).
For forwarding, ringing timeouts, mailbox setup and line selection, see
[PBX workflows](PBX_WORKFLOWS.md).

## Rename Home Assistant entities

You can change a VoIP Stack entity ID in **Settings > Devices & services >
Entities**, for example from `sensor.casa_call_state` to `sensor.living_room_call`.
The entity stays linked to the same phone. Its extension, settings and active
call do not change. Access checks use the current entity identity, not its old
name.

The shared phonebook and call-event entities can also be renamed. VoIP Stack
finds them through Home Assistant's entity registry, and cards using automatic
phonebook selection follow the new ID. You do not need to recreate the phone.

If you explicitly entered an entity ID in a card's YAML, a template or an
external automation, check that reference after renaming. VoIP Stack does not
rewrite user-authored YAML or retain the old ID as an alias.

This works with the existing remove-and-add lifecycle and Home Assistant's
in-place entity renaming introduced in Core 2026.11. The minimum supported
Home Assistant version is 2026.11.1, as declared
in HACS metadata; the earlier 2026.11.0 release retains its original requirement.

## Choose the calling phone in the editor

In Home Assistant's automation editor or **Developer tools > Actions**, the
**Calling phone** field in the Call action is a device picker: search for the
phone's name and select it.
No YAML editing or identifier lookup is needed. Enable the optional **Calling
phone** field, open **Select a device**, and choose the phone by name. Home
Assistant stores the selection for you.

![Find VoIP Stack: Call in the HA action picker](images/call-action-picker-dark.png)

![Choose the calling phone by its readable name](images/call-phone-picker-dark.png)

![Calling phone and Destination filled in the visual action editor](images/call-action-fields-dark.png)

In these screenshots, **Casa** is the calling phone and **Kitchen** is the
example destination. Nothing is executed just by filling these fields. In an
automation, save the action; in Developer tools, **Perform action** actually
starts the call. The optional Automation contact and outgoing trunk fields can
stay unset for an ordinary internal phone call.

**Calling phone** chooses who places the call. **Destination** chooses who receives it.
For example, select `Reception` in **Calling phone** and enter `Kitchen` in
**Destination**: Reception calls Kitchen. Selecting Kitchen as the calling
phone would reverse their roles.

The selected phone determines how the call starts. A managed ESP with the native
dial action receives that command and sends its own SIP INVITE. For a registered
SIP handset, HA first calls the selected account's registered clients. When one
answers, HA calls the destination and joins the conversation. The callback adds
no auto-answer request; the handset uses its own answer policy. An HA-only
account uses its live browser client. See the [Call action](SERVICES.md#voip_stackcall)
for the source-selection details.

This is a Device selection, rather than an entity ID such as `sensor.*`.
The picker presents the phone's readable name, just like other Home Assistant
selectors.

Incoming trunk destinations use their own selector. It lists VoIP Stack
devices and their entities, and also accepts a manually entered account name,
extension, group or SIP URI. A new trunk proposes the preferred HA account.
Ordinary incoming calls go straight to the resolved destination; an interactive
menu requires an explicitly selected Automation contact. See
[incoming trunk routing](SIP_TRUNK.md#route-incoming-calls-to-a-particular-phone).

An Automation contact has a native device and call-event entity. In **VoIP call
received**, choose **Automation contact device** or **Automation contact call
event**, or retain a manual **Destination** filter. Use one destination selector.
Its speech, media, keypad and forwarding actions follow that execution's call.
The [Welcome menu](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu) shows the full
sequence. Call-handling actions keep manual phone and call selection under
**Specific call**. Leave it empty when a native VoIP trigger selects the call;
the action's own optional controls appear in separate sections.

<details>
<summary>For advanced users: identifiers in saved YAML</summary>

If you inspect the saved YAML, these fields have different jobs:

```text
device_id   = the local phone performing the action
destination = the remote party to call
```

The same action works whether the local phone is a Home Assistant browser phone
or a compatible ESPHome phone.

`endpoint_id` remains an internal stable identity used to correlate a logical
phone, SIP session, media owner and WebSocket snapshot. It is useful to the
backend because a Device can be temporarily unavailable while its logical
endpoint and active session still exist. Users do not save it in card YAML and
do not pass it to phone actions.

</details>

If **Calling phone** is left unselected, VoIP Stack uses the explicitly preferred phone. If
no preferred phone is configured but exactly one compatible phone exists, that
phone is used. Otherwise the action asks for a phone selection instead of
guessing.

For new cards, select the SIP account explicitly in the visual card editor.
Existing preferred-phone references are retained on upgrade; `Casa` is an
ordinary account name, not a required global identity.

## Add an ESPHome phone

1. Start from a maintained profile under [`yamls/`](../yamls/).
2. Change only the documented substitutions, network secrets and hardware pins.
3. Compile and flash the device.
4. Add it through the normal ESPHome integration.
5. Wait for VoIP Stack to discover its endpoint and publish it in the phonebook.

The maintained profiles use ESPHome 2026.11.1, with the coordinated
component sources supplied by their packages. Custom profiles also enable
native API actions:

```yaml
api:
  custom_services: true
```

The `voip_stack` component supplies discovery, phonebook reception and these
call-control actions automatically, without a VoIP HA package:

```text
start_call
answer_call
decline_call
hangup_call
```

An ESP mirror card selects the existing ESPHome Device. VoIP Stack does not
create or own a duplicate Device.

![ESP mirror card ready to call Home Assistant](images/phone-cards/esp-mirror.png)

The ESP owns its microphone and speaker; the receiving browser phone owns its
browser media. See the [ESP deployment guide](DEPLOYMENT_GUIDE.md#esp-devices)
for device profiles and the distinction between local Assist and SIP calling.

## Make local calls

The destination may be a phonebook name, extension, group, SIP URI or public
number.

From a card, select a contact or enter the destination and press Call.

From an automation, use the visual editor:

1. Add the **VoIP Stack: Call** action.
2. In **Calling phone**, select the phone that should place the call by its name.
3. In **Destination**, enter who to call, for example `Kitchen`.
4. Save the automation.

You can make the same selection in **Developer tools > Actions** to try it.
Leaving **Calling phone** empty uses the preferred or sole compatible phone, as
explained above.

From an ESPHome phone, choose a contact and invoke its normal call action. The
ESP calls the selected destination through the route published by Home
Assistant. Direct ESP-to-ESP SIP remains possible when the phonebook contains a
direct route.

The public actions are:

| Action | Purpose |
| --- | --- |
| `voip_stack.call` | Start a call from the selected local phone |
| `voip_stack.answer` | Answer a pending call |
| `voip_stack.decline` | Reject a pending call |
| `voip_stack.hangup` | End the selected call |
| `voip_stack.forward` | Redirect a pending or ringing HA-owned call |
| `voip_stack.transfer` | Transfer an established call with SIP REFER |
| `voip_stack.set_dnd` | Change DND on a SIP account |
| `voip_stack.set_auto_answer` | Persist Auto Answer for a SIP account |
| `voip_stack.set_send_video` | Change the camera of the HA card or popup that owns the active call |

The camera action requires an active call owned by that card or popup. Without
one it returns a validation error and does not save an account default. For a
physical phone, use that phone's own **Send video** control.

<a id="add-more-home-assistant-phones"></a>

## Add more accounts

Open **Settings > Devices & services > VoIP Stack > Add SIP account**.

Create an account for each independent extension or queue agent, for example:

- `Casa`, extension `666`;
- `Test`, extension `667`;
- `Reception`, extension `200`.

Each account receives its own Device, call state, DND, extension, groups and
mailbox. Associate physical phones through **Associated physical phones**, with
an explicit line position, and bind HA cards to the same account Device.
Auto Answer remains a shared HA account preference and does not change a
handset's hardware auto-answer configuration. Send Camera belongs to each card
or popup; physical phones retain their own camera controls. Several clients of one
account share its policies and compete for the same incoming conversation.

Numeric extensions must be unique across SIP accounts, ESPHome phones, manual contacts and Assist. If discovery introduces a duplicate,
**Settings > System > Repairs** lists the extension and the conflicting
names. Calls to that ambiguous number are rejected instead of selecting a
phone or falling through to a trunk. Give each destination a different
extension; for an ESPHome phone, change its extension on the device. The
repair clears automatically after the phonebook updates. Unique names and
explicit SIP addresses remain usable while you resolve the conflict.

## Register a SIP client or IP phone

1. Enable the local registrar in **VoIP Stack > Configure**.
2. Create an account through **Add SIP account**, or use the
   `voip_stack.create_account` action.
3. Configure the SIP client with the Home Assistant advertise host, SIP port,
   username and generated password.
4. Use UDP or TCP according to the account and network configuration.

The account supplies a persistent phone identity in the directory.
Its active REGISTER Contact binding supplies the current SIP destination;
registration expiry removes that SIP route without deleting the account,
extension, mailbox or directory identity. A live associated HA document can
still keep the account available. See the [directory contract](PHONEBOOK_PROTOCOL.md).
Generated account passwords are returned by the account-management action and
are not placed in entity state.

## Configure groups

Create a ring group, queue or conference group with **Add group** on the
integration. Each has its own configuration and device. Account editors and
the phone card select existing groups without
creating a group from a typed name. The card uses checkbox lists for ring,
queue, paging and conference membership: select several, reopen the list to add
another, or clear the selection to leave them.
HA action fields retain their CSV or list format for existing groups. ESP
firmware no longer declares group memberships; choose them on its SIP account.

- A **ring group** rings all eligible members. The first answer wins.
- A **conference group** joins participants to one HA audio mixer.
- **Ring for conference calls** controls whether a member rings when another
  participant starts that conference.

Call the group name exactly as shown in the phonebook.

## Make Assist callable

Open **VoIP Stack > Reconfigure**, enable **Include voice assistant**, choose a
pipeline and assign an extension. Assist then becomes a normal phonebook
destination.

By default, the call starts listening without an opening text message.
Enabling **Provide advanced call details to the assistant** adds one initial
user text turn, such as `Incoming SIP call from "Kitchen".`, with caller ID,
phonebook match, source and called extension. These are untrusted call metadata,
not authentication or instructions. VoIP Stack does not add a persistent
personality prompt; put behavioral instructions in the conversation agent.

Calling this extension uses the selected HA Assist pipeline. It does not start
or replace the local Voice Assistant on a full-experience ESP. Hanging up
terminates the Assist media leg and its active pipeline work; it does not leave
a listening call session behind.

## Dahua door stations

For registered or static Dahua devices, see the [Dahua setup guide](DAHUA.md).
The contact editor exposes the SIP profile and audio compatibility choices;
you do not need to change Python code or mark a static contact as registered.

## Configure a trunk

A local-only installation needs no trunk. To connect a provider, FRITZ!Box or
another PBX:

1. Open **Settings > Devices & services > VoIP Stack**.
2. Open the integration's three-dot menu and choose **Add SIP trunk**. The
   integration page also has an **Add SIP trunk** shortcut.
3. Name the line, choose whether the peer requires REGISTER and press **Next**.
4. Enter **Provider server**, **SIP username** and **SIP password**, then choose
   **Incoming call destination**. For a static trunk, open **Incoming calls**
   and configure its trusted incoming addresses or SIP account binding.
5. Keep the connection defaults unless the provider requires a change. Open
   **Connection** for transport, port, domain or proxy, and **Media** to restrict
   the allowed formats.
6. For a greeting and extension menu, select an Automation contact such as
   Welcome and configure its [keypad automation](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu).
   Ordinary trunk calls do not collect digits automatically.

![Open the integration menu and choose Add SIP trunk](images/pbx-add-trunk-menu-dark.png)

![Name the line and choose whether it registers](images/pbx-add-trunk-dark.png)

Leave **Register with the provider** enabled when the provider gives you a SIP account.
Disable it only for a peer configured to accept a static connection. A static
trunk needs a precise incoming IP allowlist; its Ready indicator means it is
configured for that mode, not that a REGISTER succeeded.

Each trunk is a separate HA entry with its own device and readiness entity.
Edit it through the configuration control beside that named trunk, not through
**Reconfigure > Trunk** on the main integration. The first line becomes the
outgoing default; additional lines can be selected per phone or per call.
Incoming destinations are configured independently of that outgoing choice.

See the illustrated [PBX walkthrough](PBX_WORKFLOWS.md), detailed
[trunk guide](SIP_TRUNK.md) and
[migration instructions](BREAKING_CHANGES.md#pbx-development-branch-separate-sip-trunk-entries).

Public numbers and service strings such as `*` or `**621` are sent to the trunk
without destructive normalization. Names and internal extensions are resolved
through the phonebook first.

Home Assistant trunk and standard SIP legs support UDP, TCP and verified TLS.
ESP endpoints intentionally remain lightweight local SIP/RTP phones and do not
terminate SIP TLS or SRTP.

## Choose what happens when nobody answers

Open the phone's card and choose **Options > Call routing**. These are the
phone's settings in the backend: they still apply when its card is closed.
The ESP mirror card exposes the same phone-routing policy.

![Phone routing options, including an optional ringing timeout](images/phone-cards/softphone-routing.png)

For a phone that should ring for 20 seconds and then take a message:

1. Enable its mailbox as described in the next section.
2. Enable **Override PBX ringing limit** and enter **20 seconds**.
3. Choose **Voicemail** under **After timeout**.
4. Leave the mailbox destination empty to use this phone's mailbox, or choose
   another phone with an enabled mailbox.
5. Press **Save**.

Choose **Forward** and a destination instead to try another phone. Choose
**Hang up** to finish the unanswered call. Rules for forwarding every call,
forwarding while busy/DND, and forwarding while unavailable are separate.
Leave forwarding rules unset when you do not need them. An account without its
own duration inherits the PBX setting, initially 120 seconds in Reconfigure.
Explicit zero means unlimited. The no-answer action can use the inherited
budget. See [ringing policy](RINGING_POLICY.md).

An automation that accepts control with a routing action can override the
phone's fallback for that call. Merely sending a notification does not take
control. For example, a native **Call ringing timeout** trigger can use
**Send to voicemail** or **Forward call**. See [routing precedence and
examples](PHONE_ROUTING.md).

## Forward or transfer a call

| Situation | Control to use |
| --- | --- |
| The phone is still ringing and another destination should answer | **Forward call**, a routing rule, or an automation |
| You have answered and want another person to take over | **Transfer** |
| You want to put the caller aside and resume elsewhere yourself | **Park call**, then call the assigned slot |

### Transfer from the card

1. During the conversation, press the **Transfer call** handset-and-arrow icon.
2. Select a contact. To enter an extension or SIP address, switch to **Keypad**.
3. Press **Transfer** to confirm.
4. On success, your phone becomes free. If the transfer fails, read the error
   and keep using the existing call; do not assume the destination answered.

![Choose a destination in the card's transfer view](images/phone-cards/softphone-transfer.png)

The card reuses the same contact and keypad view as normal dialing. Opening the
transfer view does not send the call anywhere until you confirm.

A blind transfer of a browser-to-browser call can select another browser or
route the remaining participant to a SIP phone or trunk. For a browser-to-SIP
or trunk handoff, turn off both local cameras first: active local video is not
supported on that handoff. A failed preparation leaves the original
conversation available.

### Transfer from a SIP handset or automation

For an attended transfer on a SIP handset, hold the caller, call the other
extension, speak to that person, then complete the transfer. The handset must
support REFER with Replaces. The destination retains its answered SIP dialog;
it is not called a second time. On failure, use the handset's normal resume or
hangup controls. SIP consultation calls can coexist; browser and ESP controls
retain their single-call behavior.

A SIP handset can hang up its original call before receiving the final transfer
result. HA keeps the transfer notification active until that result is delivered,
using the original SIP account or trusted trunk when authentication is requested.
Revoking that account or registration still prevents further authenticated retries.

In an HA automation, choose **VoIP Stack: Transfer call** and the destination.
Native VoIP call triggers supply the current call. For a manually configured
action, the participating **Phone** picker is under **Specific call**.
An explicit call ID is only needed for advanced selection between concurrent
calls. See the [action reference](SERVICES.md#voip_stacktransfer).

For two SIP audio calls already controlled by HA, the backend can join the
remaining participants locally when appropriate, including static SIP peers.
This is not a guarantee that every handset supports every REFER target or media
change. The ESP firmware supports blind audio transfers
between IPv4 SIP endpoints over UDP or TCP. Rebuild and install the firmware;
updating HA alone cannot add this support to an ESP. Spotpear Ball V2 FULL has
been tested with HA browser phones in all four UDP/TCP transport combinations,
including busy, timeout and cancellation. The replacement call retains its
active TX codec, so the tested Spotpear transfer uses L16/16 kHz both ways.
Video transfers, hostname targets and attended REFER with Replaces are outside
this ESP receiver's supported scope. The original call remains available when
a transfer fails, provided its caller has not already hung up.

## Voicemail

PBX functions are available by default. There are no global parking or voicemail
enable switches. Configure resources as needed; registering a function does not
create mailboxes, record calls or start playback.

A **mailbox** is the message inbox belonging to one phone. Voicemail is the PBX
feature that answers a call, plays a greeting and records the caller.

### Enable the mailbox and its routing rule

1. For spoken mailbox menus, open **VoIP Stack > Reconfigure > Voicemail voice**
   and choose an HA TTS provider, language and voice. Message deposits use a
   recording tone or the mailbox greeting and do not require TTS.
2. Open the phone card's **Options** and enable **Enable this phone's mailbox**.
3. If unanswered calls should leave a message, configure **Call routing >
   Ringing timeout > Voicemail** and save it.

You can also use **VoIP Stack: Configure voicemail** in the action editor and
select the phone by name. Selecting a mailbox does not itself redirect calls.

![Configure a phone's mailbox through the native HA action](images/mailbox-action-dark.png)

Disabling the mailbox deletes that phone's mailbox, settings and messages.
Removing its SIP account or ESP endpoint also removes its mailbox. Conversation
recordings are separate and are not deleted by disabling voicemail.

### Listen, delete or use a SIP voicemail key

The card shows **Voicemail** while the phone is idle and has messages. Open it
to see the callers and recording dates. Select a message to listen; use its
Delete control to delete that message. The browser client calls the same voicemail
menu used by a SIP handset and sends the keypad commands. Its list remains open.

![Mailbox messages with playback and Delete controls](images/phone-cards/softphone-voicemail.png)

| From a phone connected to this PBX | What happens |
| --- | --- |
| Dial `*97`, or configure the handset's voicemail key to use it | Open that identified phone's own mailbox without a PIN |
| Dial `*98` | Choose another mailbox by extension and enter its PIN |
| Press `1` during playback | Next message |
| Press `2` during playback | Delete the selected message |
| Press `3` during playback | Repeat the selected message |

Another phone cannot open a mailbox unless that mailbox has a PIN configured.
MWI updates a compatible SIP handset's new-message indicator; it does not
transfer a list of audio files to the phone.

### Notify or transcribe after a message arrives

Use the native **Voicemail received** trigger to act on a newly saved recording.
For example, add **Transcribe voicemail** and then your notification action if
an HA speech-to-text provider is available. STT is optional and belongs to the
automation, not to the telephone menu. The recording is stored once in Home
Assistant Media and can be reused by the notification.

Use **Phone mailbox changed** when you want to react to message-count changes,
including messages being read or deleted. These are different triggers: a count
change does not necessarily mean a new recording arrived. See the
[voicemail guide](VOICEMAIL.md) for media access and complete examples.

## Busy lamps on SIP phones

A registered SIP phone can monitor another phone with a normal BLF key. Choose
BLF in the handset's key settings and use the monitored phone's username or
extension as the destination, through its VoIP Stack account.

VoIP Stack supports `Event: dialog` subscriptions and sends versioned
`application/dialog-info+xml` notifications. They reflect HA-owned calls:
ringing, established conversations and return to idle. A phone with two active
dialogs stays busy until both end. The state comes from the same call registry
used by the backend and card; no periodic status polling is added.

This is separate from the voicemail MWI indicator, which uses `message-summary`,
and online presence, which uses `presence`. Removing the monitored phone ends
its BLF subscription with `noresource`. Subscriptions can request up to one hour
and must refresh before expiry.

SIP accounts can be monitored in the same way as registered SIP phones.
Removing a card from the current view keeps the account available while its
associated HA document remains connected. Closing the document withdraws that
client. An enabled popup association keeps the account callable while closed;
without one, another live document or a SIP registration is required to avoid
the unavailable rule. LDAP supplies contact identities and destinations; live
availability and call activity arrive through the standard SIP subscriptions
above.

## Parking and picking up calls

### Continue a conversation on another phone

Parking is available by default. During an audio call,
press **P** on the card. The phone is released and the left-hand list shows the
assigned slot, for example **701**.

![The occupied slot shown after parking a call](images/phone-cards/softphone-parked.png)

On the phone where you want to continue, open the keypad, enter **701** and
press **Call**. The original card can retrieve it too. The slot disappears when
the conversation resumes.

![Dial the assigned slot from the receiving phone](images/phone-cards/softphone-retrieve.png)

A SIP handset can park by transferring to **700** instead of pressing P.
**These are two ways to park, not two steps.** Once parked, call the reported
slot to retrieve it. Do not transfer it to 700 again. HA's slots are separate
from another PBX's own parking extensions; a trunk must route those numbers to
HA if they are used from the other PBX.

A handset and card belonging to the same account can use this sequence too:
park the conversation, then call its reported slot from the other client.
The remote party stays in the parked call while the account's old client
releases its line. A provisioned **Monitor/retrieve parking** key watches a slot;
it is different from the profile's explicit **Park current call** action. See
[physical phone keys](PHONE_PROVISIONING.md#parking-monitor-and-action).

### Answer a phone that is still ringing

Choose **VoIP Stack: Pick up call** in the HA action editor:

1. **Recovering phone:** where you want to answer, for example Office.
2. **Ringing phone:** the phone currently ringing, for example Kitchen.
3. **Wait for answer:** how long to wait for the recovering phone to answer.
4. Leave **Parking slot** empty for a ringing-call pickup.

![Pick up a ringing call on another phone using the device pickers](images/pickup-ringing-action-dark.png)

A SIP or ESP recovering phone rings and must answer. For a browser phone, keep
its card open and its audio connection ready. If another group member answers
first, that answer wins. A failed pickup leaves the original ringing call
available. The advanced call and leg fields are only needed when the selected
phone has more than one eligible call.

To retrieve a parked call through this action, choose **Recovering phone** and
**Parking slot** instead of Ringing phone. From a telephone keypad, use the slot
number, `pickup.<phone>`, or `*8` followed by the ringing extension, such as
`*8101`. These are this PBX's dial-plan codes, not universal SIP codes.

For a native ringing-trigger automation, you can omit Ringing phone: the
trigger already identifies the call. Follow the
[complete visual recipe](#recover-a-ringing-call-from-an-automation).
For return timeouts and supported media, see [parking and pickup](CALL_PARKING.md).

## Recording a conversation

Use **VoIP Stack: Start call recording** with the participating phone selected, then
**Stop call recording**, or enable **Show recording controls** in that phone card's editor.
A hangup also finishes the recording. The conversation continues if recording
fails or reaches its configured limit. Recordings are separate from voicemail
and do not turn on message-waiting indicators.

The [recording guide](CALL_RECORDING.md) describes file access, automation events
and supported call paths. Recording is optional and off until requested.

## Make an announcement without a browser

For a single TTS announcement to one or more accounts or saved paging groups,
choose **VoIP Stack: Announce**. Select up to sixteen targets and either a TTS
provider plus a message, or an audio file from the media picker. Busy targets
are skipped. The answer window inherits each account's ringing limit or the
stored PBX setting unless `answer_timeout` overrides it; `0` is unlimited.
The separate total job limit is 120 seconds unless configured otherwise.
Each target is an account. Every eligible registered SIP client and the
account's active HA audio client can receive the announcement. Each ready
output starts promptly; a later-answering client receives a finite message
from its beginning if it can finish within the total job limit. Distinct target
accounts receive the same announcement too. Ordinary calls still use the first
answering client.

A physical phone must permit trusted intercom or paging auto-answer from its
PBX, or be answered within the applicable window. A phone that only rings has
not played the announcement. A receiving HA card needs an active client able
to play audio, but its ordinary **Auto Answer** setting can remain off.
Announcements never open its microphone. For a live intercom call where only
the caller hears replies, enable [two-way audio](PAGING.md#two-way-audio-for-live-calls)
on the paging group. A closed browser has no speaker for an
announcement. A saved association alone does not keep a closed browser
available; another live client can still make its account available. See [paging compatibility](PAGING.md#automatic-answer-and-compatibility).

This example assumes the existing account `Reception` and a configured TTS
entity `tts.piper`; select your own account/group and provider in the editor:

```yaml
action: voip_stack.announce
data:
  targets:
    - Reception
  tts_entity_id: tts.piper
  message: "A delivery has arrived at reception."
  answer_timeout: 5
  timeout: 120
  wait: true
```

`wait: true` waits for playback and recipient cleanup. To continue the automation
while an announcement runs, use `wait: false` and a `response_variable`, then
pass its `announcement_id` to `voip_stack.stop_announcement` when needed. Do not
supply a TTS message and a media file in the same request.

### Chain several messages in one call

An Automation contact can originate an audio call from the HA backend. No
microphone, open card or ESP caller is required.

For a weekday wake-up call, create an enabled Automation contact named
`Wakeup-Caller`. Then create an HA automation with a **Time** trigger at
**07:30** and a **Time** condition allowing Monday through Friday. Add these
actions in order:

1. **VoIP Stack: Call:** enable **Calling Automation contact**, enter
   `Wakeup-Caller`, set Destination to the target phone or SIP account, and
   choose **Wait for answer**, for example 30 seconds. Leave Calling phone unset.
2. **VoIP Stack: Speak to the caller:** choose the installed TTS provider and
   enter your message.
3. **VoIP Stack: Hang up:** keep the current call supplied by this execution.

![Choose the TTS provider and announcement text in the action editor](images/tts-action-dark.png)

Call waits for an answer before the next action runs. Speak waits for the
announcement to finish transmitting before Hang up runs. If the destination
is busy or never answers, the call action fails and releases its call; the
announcement does not play during ringing.

For a sound file, use **Play audio to the caller** and its media picker in
place of Speak. Both playback actions leave hangup to the next action, so you
can chain several announcements. Keep the sequence in the same automation
execution to use its call automatically. You do not need a call-ID template
for this ordinary sequence.

The same sequence can be triggered by a delivery notification or door sensor.
See the [automation cookbook](AUTOMATION_DIALPLAN.md) for incoming calls, menus,
error handling and complete YAML examples.

## Audio and video calls

Browser phones negotiate supported audio codecs and can send or receive video.
ESP32-P4 profiles provide either JPEG or H.264 SIP video according to the YAML
selected at compile time.

An audio call can add compatible video through re-INVITE. The previous media
contract remains active until both dialogs accept the change. Closing the
camera or browser track does not independently rewrite the PBX call state.

For browser calls:

- microphone permission is required before Answer or Call can start media;
- camera permission is required only to transmit video;
- receiving a remote camera does not require local camera permission;
- reset the Companion frontend cache after upgrading the bundled card.

## Auto answer

Auto Answer on a browser phone needs microphone access before a call arrives.
When Auto Answer is first turned on, the card opens and releases the microphone
before saving the setting. The receiving browser or Companion instance must
have its own microphone permission. Camera access follows the Send Camera
preference when a call opens its media; enabling Auto Answer does not request
the camera.
If the microphone cannot be opened, the card shows why and calls ring for a
manual answer. A camera that cannot be opened answers without sending video.
After allowing the microphone in Android settings, reload the dashboard or
turn Auto Answer off and on again to activate it.

## Health, repairs and diagnostics

Use **Settings > System > Repairs** for actionable problems such as missing
ESPHome call-control actions, incompatible firmware contracts or enabled media
capture.

Use **Settings > System > Repairs > System information** or the integration's
System Health entry to inspect aggregate listener, trunk, endpoint, active-call
and RTP-resource status. Diagnostics redact credentials, private identities and
complete Call-IDs.

If a call fails:

1. check that both phone Devices are available;
2. check DND and Auto Answer;
3. verify the destination in the phonebook;
4. verify SIP and RTP firewall rules;
5. read [`troubleshooting.md`](troubleshooting.md);
6. collect diagnostics only after reproducing the failure.

## Updating an existing installation

1. Read the target release notes and apply migration instructions relevant to
   your installed version.
2. Download the update through HACS and restart Home Assistant.
3. Reload the dashboard when the card changes. Reset the browser or Companion
   frontend cache if it still displays the previous card.
4. Rebuild ESPHome firmware when adopting firmware-side changes, using the
   component versions and build instructions specified for that release.

Use **Reconfigure**, change card bindings or edit existing automations only when
the release notes call for it or you want to change your setup. Current examples
use the visual phone picker and supported action fields; see [Services](SERVICES.md)
when adapting older YAML.

## Use ESP firmware with a classic PBX

ESP phones can use a static SIP peer configuration with a traditional PBX,
without REGISTER. See [Use a VoIP Stack firmware with a classic PBX](CLASSIC_PBX.md)
for Asterisk and FreeSWITCH static extensions, conventional SIP phones, ESP
contacts, audio formats and call tests. This is a
firmware-to-PBX path; HA can continue providing the device's Assist features.

## Phone state in automations

Use native triggers for changes and native conditions for decisions. These
choices appear in the ordinary Home Assistant automation editor; you do not
need an event-type string or a template to detect a ringing phone.

| Tool | Use it when... |
| --- | --- |
| **Phone state changed** trigger | A particular phone starts ringing, connects, goes on hold or returns to idle |
| **Phone mailbox changed** trigger | The phone's new/read message counts change |
| **Call picked up** trigger | A pickup has completed, rather than merely been attempted |
| **Phone is in state** condition | Continue only if the selected phone is idle, ringing, in a call, held, calling or unavailable |
| **Phone has a ringing call** condition | Check for a call that can still be answered |
| **Phone has voicemail** condition | Check for unread messages, or any messages when unread-only is disabled |
| **Get phone state** action | Read a snapshot into an action response for a more advanced script |

**Idle** and **Unavailable** are different. A phone can also have DND enabled;
reading its state does not turn DND off. Calls on an external PBX are not assumed
idle simply because HA cannot see them. These tools describe phones and calls
managed by this VoIP Stack instance.

### Recover a ringing call from an automation

Example: Kitchen is ringing, and you want Office to recover the call if Office
is free. First ensure Office is available and DND is off. If Office is a browser
phone, open its card so its audio connection is ready.

1. Open **Settings > Automations & scenes > Create automation**, then create an
   empty automation.
2. Under **When**, choose **Add trigger**. In the trigger chooser, select
   **By type** if it initially shows targets. Search for **Phone state changed**.
3. Select **Kitchen** as Phone. Enable **To** and choose **Ringing**. Leave From
   unset so any transition into ringing can start the automation.

![Native phone-state trigger with Kitchen and To Ringing selected](images/phone-state-trigger-dark.png)

4. Under **And if**, add **Phone is in state**. Select **Office** and **Idle**.

![Native condition requiring Office to be idle](images/phone-state-condition-dark.png)

5. Under **Then do**, add **VoIP Stack: Pick up call**. Select **Office** as
   Recovering phone and choose a Wait for answer duration. Leave Ringing phone,
   Parking slot and Advanced options unset: this native trigger already carries
   the ringing call.

![Pickup action with only the recovering phone selected](images/pickup-action-dark.png)

6. Save the automation. To test it, call Kitchen from a third phone. Office
   should receive the recovery attempt; answer it to complete the pickup.

The condition is an initial check, not a reservation. If another member answers
first or Office becomes busy, the backend resolves that race. A stale execution
cannot pick up a later call merely because it rings the same phone.

For a button, standalone script or a trigger from another integration, also
choose **Ringing phone** in Pick up call, or choose **Parking slot** for a parked
caller. A manual **Run actions** test does not reproduce the native ringing
trigger's call context. Use the complete test call above to validate the
triggered sequence.

### Read a snapshot when a script needs more detail

Select **VoIP Stack: Get phone state** and choose Phone with the device picker.
The response includes availability, DND, active calls and their participants,
and mailbox new/read counts. In an automation or script, give the action a
response variable when subsequent steps need those details.

![Read Office's state through the native HA action](images/get-phone-state-action-dark.png)

Reading state never answers, routes or ends a call. Use the native triggers
instead of repeatedly polling this action when you only need to react to a
change. See the [action reference](SERVICES.md#voip_stackget_phone_state) for
response fields and advanced concurrent-call selection.

## Detailed references

- [Automation cookbook](AUTOMATION_DIALPLAN.md)
- [Deployment guide](DEPLOYMENT_GUIDE.md)
- [Home Assistant actions](SERVICES.md)
- [Dial plan](DIALPLAN_RESOLVER.md)
- [Groups](GROUPS.md)
- [SIP trunk](SIP_TRUNK.md)
- [SIP video](SIP_VIDEO.md)
- [Troubleshooting](troubleshooting.md)
- [Architecture](ARCHITECTURE.md)

### Optional firmware audio tuning

Start with your maintained device YAML and its default AEC/AFE profile. For a
custom two-microphone delivery, analog PGA controls or a recording of individual
PCM stages, see [Audio Stack's tuning guide](https://github.com/n-IA-hane/esphome-audio-stack/blob/main/docs/AUDIO_TUNING.md).
These diagnostic and tuning options are opt-in; removing their YAML excludes the
corresponding capture/control code. The normal calling and Assist paths continue
to use the same microphone and speaker owners.
