# Changelog

## 2027.1.1

### Call out with your direct number

- A trunk with direct numbers can show each account's own number on outgoing
  calls. Everyone else, and any outside caller forwarded out again, shows the
  main number. Choose it in **Outgoing caller identity**.
- Turn your direct number on and off with a desk phone key and its lamp, with
  the **Use direct number** switch in Home Assistant, or by calling
  `directnumber` from any SIP phone.
- The card has **Advanced** under **Call**: choose the line of the next call and
  whether to show your direct number.

### Voice on a call

- Assist and **Ask a question** hear a caller who speaks quietly. A soft or short
  answer could be taken for background noise and treated as silence.

### Desk phones

- The keys of a desk phone open while VoIP Stack is still starting, also with a
  call queue configured.

## 2027.1.0

### One person, one name

- A contact linked to a SIP account now answers on that account when you call
  the name from a phone, a card, an automation or Assist. Before, the name could
  dial the contact's mobile. A number marked **Preferred** still comes first.
- `mobile+Alex`, `home+Alex`, `work+Alex`, `fax+Alex`, `other+Alex` and
  `extension+Alex` select one destination. This also works for imported and
  synced contacts, which previously could not be called by name.
- Several numbers without a preferred one are never guessed. Assist asks, a
  phone or an automation is refused. Saving, importing or adding contacts no
  longer marks a number as preferred on its own.
- A number shared by two contacts, such as a family landline, can be dialed
  again. It was refused as ambiguous.
- **Find contacts** returns the visible numbers of a person to an automation,
  each with its type. **Update contact** changes one number, the default, the
  email address or the name without rewriting the rest.
- Searching for `Example Dan` finds Dan Example. A name with a digit, such as
  Studio 2, no longer matches every number that contains it.
- When a destination matches several numbers, the error now says so and suggests
  `mobile+Name`.

### People as Home Assistant devices

- The device of a SIP account now shows its linked person: photo, mobile, work,
  home, fax and other numbers, email address and default number.
- Add VoIP Stack a second time, or accept the proposed entry, to get a device
  for every other shared contact. Renaming or deleting that device renames or
  deletes the contact. Linking the contact to an account moves the same entities
  to the account.
- **Default number** changes what the name alone calls, from a dashboard or an
  automation run by an administrator.
- Private numbers and contacts limited to selected accounts are never shown.
- [Guide](docs/CONTACT_SOURCES.md#show-people-as-home-assistant-devices)

### One list of favorites

- Every SIP account has one list of favorites and the star is the only switch.
  **Include in shared favorites** is gone. Cards, the Dashboard, ESP phones and
  desk phone keys show the same list in the same order.
- Phones, queues and other services start in every list. So does a contact you
  type by hand. Contacts from a file or a synced address book wait for a star.
- Choose and order the favorites while you create an account. Later, the stars
  on a card and in **Contacts** and the account settings change the same list.
- In **Contacts**, one window sets who can find an entry and who has it in its
  favorites. **All accounts** changes every star at once, also for several
  selected contacts.
- A desk phone shows favorites and its own keys in one list. Drag, remove or
  add a key there and only that phone changes. **Restore the account's
  favorites** brings them back.
- After an update from 2026.12.2, phones, services and contacts typed by hand
  are in every list. Contacts from a synced address book or an imported file
  wait for a star. Until then, find them under **Phonebook**.
- [Choose who gets a favorite](docs/CONTACT_SOURCES.md#keep-favorites-short)
  or [set the keys of a desk phone](docs/PHONE_PROVISIONING.md#follow-an-accounts-favorites).

### Phones on mobile networks and attacks from the Internet

- A smartphone that renews its TCP registration late is no longer shown as
  offline while its connection is still open. Calls keep reaching it.
- A registration processed after its connection closed no longer leaves a phone
  listed that cannot be called.
- Sign-ins and calls from a blocked Internet address get no reply. An address
  that goes back to guessing passwords is blocked for twice as long each time, up
  to 24 hours.
- A blocked address no longer sends a Home Assistant notification. It writes one
  log line and appears under **VoIP Stack > Banned IPs**.
- Forged packets can no longer get somebody else's address blocked.
- The far end of a trunk call can no longer ask the PBX to transfer it to an
  outside number at your expense. Transfers to your extensions still work.
  A connected PBX can no longer transfer a call to an outside number this way.
- Silence and growing blocks now also apply to public IPv4 addresses when **SIP
  phones over the Internet** is off and the port is forwarded.
- Replies no longer reveal which SIP accounts exist.
- In the account settings, a new or changed SIP password needs at least 8
  characters and must differ from the name, login and extension. Saved passwords
  keep working.
- Broken or unexpected packets from strangers no longer fill the log, slow down
  Home Assistant or hold call ports. Unban buttons are now named
  `button.sip_unban_1`, `button.sip_unban_2` and so on.
- [What to expect when a port is open](docs/ACCOUNTS_AND_CLIENTS.md#when-strangers-knock-on-the-open-port)
- One phone with a wrong password no longer cuts off the phones that are already
  registered from the same address.
- [Guide](docs/ACCOUNTS_AND_CLIENTS.md#switching-networks)

### Every call button in reach

- Your card opens on your first favorite. Before, it could open on the first
  service in the list, such as a gate.
- In a full-page Dashboard, **Answer** and **Decline** stay at the top while you
  scroll. During the call, Mute, Hold, Park and Transfer stay at the bottom.
- On a phone, the timer, the voicemail badge and the buttons of a video call no
  longer cover each other. The keypad stays readable over the picture.
- The call popup shows the photo of the person who is calling.
- After you park a call, the card says which slot it waits in.
- A voicemail message from another extension shows its number beside the name.
- Choose an icon for the **Call** entity of a phone or an Automation contact.
  Favorites, Dashboard tiles and the forwarding list show it. A photo comes
  first. [Choose an icon](docs/DIALING_CONTACTS.md#choose-an-icon)
- The [README](README.md#cards-dashboard-and-call-popups) now explains the phone
  card, the Dashboard and the call popup with a picture of every state.
- The **Phonebook** window shows the extension of each phone, for example 103.
  It used to show the SIP username.

### A phone card the size of one row

- Turn on **Compact version** in a SIP account card to see only the favorites
  while the phone is idle. Tap one to call it. During a call, one row shows who
  it is and the buttons you can use. Normal size stays the default.
- [Use a smaller phone card](docs/USER_GUIDE.md#use-a-smaller-phone-card)

### Ask Assist for a number

- **What is Alex's number?** now works on satellites, in internal phone calls
  and in the Home Assistant chat. The sentences are available in six languages;
  [update your sentence file](docs/ASSIST_INTENTS.md#install-or-update-your-sentences)
  to use them without a language model.
- Assist can also call or offer a fax or another number of the same person.

### Calls and queues behave as you set them

- When the first caller leaves a queue, the next caller can reach a free
  operator even while the first caller's fallback phone is still ringing.
  A caller who hangs up during the exit message is now recorded as a hangup.
- A call placed on hold from the card stays connected when the other phone
  or VoIP Stack renews the session. Audio and video stay on hold until you
  resume.
- When the other side puts a call on hold and resumes it, a later session
  renewal no longer removes the audio or ends the call.
- A TCP or TLS line reconnects to its known server when a DNS lookup fails,
  and a TLS line with a silent server stops without a long wait.
- If a local mailbox answers an automation call, asking a question or waiting
  for a digit now returns without a reply. The automation can still leave a
  message or try the next person.
- An automation that only observes a call no longer prevents a separate
  automation listening to the call event from routing it.
- If restarting the audio process takes longer than the first caller can
  wait, startup continues so the next call can connect.
- Diagnostic downloads now hide incoming number ranges, routing and fallback
  destinations, caller identities, receptionist greetings and queue messages.
- **Wait without operators** now also counts while the queue greeting plays. A
  long greeting could let the total wait expire first and skip the destination
  you chose for a queue without operators.
- Hold music continues between queue announcements. It used to start again at
  every interval, even for callers who do not hear that announcement.
- Holding **Decline** or **Hang up** while the call changes no longer ends the
  next one, on the phone card, on a mirrored ESP and on the minimized call.
- The dashboard says why a call failed, for example **Busy** or **No answer**,
  for a few seconds after its tiles return.
- With **Provide advanced call details**, Assist receives the steps of a
  forwarded call in the right order. A queue that had passed the call to an
  extension without an answer was missing.
- A desk phone's **Provisioning** sensor now tells an update that was requested
  from one that was never confirmed or was refused. All three looked like a file
  waiting for the phone.
- Dialing `mailbox` from an account without voicemail is refused at once. The
  phone used to wait in silence. An unexpected error while Home Assistant looks
  for the destination now ends the call too.
- An ESP with every line taken stays in the SIP account's phone list and shows
  how many lines are in use, instead of disappearing.
- After you save an account, a phone, a group or another item, the closing
  message now appears in the language of Home Assistant.

### Choose where a call goes from one searchable list

- Each forwarding rule in the phone card now opens Home Assistant's own
  searchable list, with an icon for every kind of destination. Categories
  separate SIP accounts, your numbers, the phonebook and voicemail. This
  phone's mailbox comes first, and all extensions are listed, including those
  outside its favorites. The choice is saved at once.
- A rule can now follow any number of the linked contact: mobile, home,
  work, fax or other. Previously only the mobile was accepted. A private number
  is shown in full only to administrators. During a forwarded call, events,
  sensors, history and the caller's phone show the person's name instead.
- The account settings offer the same categories. A category left empty now
  explains what is missing instead of refusing the form without a message.
- **Configure phone routing** accepts an action for every rule, with the new
  value `number` for the linked contact's numbers. Existing rules and
  automations keep working.
- The account settings open even when the public phone catalog cannot be
  reached. Lines already configured stay as they are.

### Ready for Home Assistant 2027.1

- An open call popup shows contacts you change during the call on Home Assistant
  2027.1 too. Thanks to [@Rustam751](https://github.com/Rustam751) for finding and
  fixing it in [#214](https://github.com/n-IA-hane/esphome-intercom/pull/214).

### Know when a page still runs the previous card

After an update, a page left open or cached shows a small red note in the
phone card and the dashboard until it is refreshed. The note stays hidden
during a call. It works from this version onward and needs the automatic
frontend resource; an address added by hand carries no version to compare.

### Change a contact without a pause

With 900 synced contacts, saving one kept Home Assistant busy for 0.6 to 1
second. The other contacts are no longer processed again. The same change now
takes about a third of a second.

### Small fixes in contacts and cards

- A phone that registers no longer clears the destination you chose on a card,
  interrupts a call that is starting, or closes the phonebook you are reading.
- Changing the visibility or favorites of many contacts no longer fails with
  "Contacts changed" because a phone registered in the meantime. Ticked
  contacts stay ticked when the list is refreshed.
- One damaged card no longer stops a whole address book from syncing.
- A contact disabled in an earlier version shows **Enable this contact** in its
  editor. Before, it could only be deleted and created again.
- The contact editor explains a missing name, a wrong number or a wrong SIP
  address in the language of the user.

### Say "Call the kitchen"

- In English, "Call the kitchen" now reaches a contact or an area named
  Kitchen. A contact whose real name starts with "The" still comes first.

### Dial numbers written with spaces

A number such as `+1 (202) 555-0114` reached the provider with its spaces and
punctuation when it was typed in a rule, an action or a phone. An outside line
now receives only the digits. Names and extensions match as before.

### Calls between two PBXs, door video and long announcements

- When the answering phone identifies itself just after pickup, the PBX
  keeps connecting the call. Previously an identity update could make the
  caller hear a disconnect just after the other phone answered.
- A receive-only H.264 Baseline phone can now display video offered as
  Constrained Baseline on the same payload. Converted H.264 carries equivalent
  timing information that avoids a decoding failure on some receivers.
  Debug logs explain why an answer falls back to audio only.
- An announcement can recover up to 250 ms of scheduling delay while the
  same audio is queued. A pause can still be audible, but short pauses no
  longer keep adding delay for the rest of the announcement.

### Keep telephone tools available in Assist

VoIP Stack now identifies its tools in the shared Home Assistant Assist
API with the required `voip_stack__` prefix. Existing spoken sentences,
intent names and automation actions stay the same. If a custom agent
prompt names a tool explicitly, use its full name, such as
`voip_stack__VoipCall`. The telephone-only receptionist keeps its own API.

### Keep the first words of an Assist reply together

When a voice provider delivers the start of a sentence in quick bursts,
VoIP Stack now passes the available speech to the audio engine together.
It waits at most one 20 ms audio interval for more, even with a slow provider.
If playback runs out of audio mid-sentence, the log reports how many silent
packets the engine inserted. A natural pause in the recording does not count.
The final audio counters include packets sent just before hangup.

### Return call quality reports to remote phones

A remote phone could receive speech while its RTCP reports went to the
private address it advertised. When an authenticated phone offers the
usual audio and control port pair, reports follow its verified audio
address. A matching report from the phone can confirm a translated control
port. Separate control destinations and provider routes stay unchanged.

### Say why an external call is not allowed

- An account that cannot call external numbers can now be connected to an
  internal destination instead of hearing an error tone. Choose it in **If an
  external call is not allowed**: an Automation contact that speaks, a
  colleague, a group or a voicemail box. Without a choice, nothing changes.
- [Guide](docs/AUTOMATION_DIALPLAN.md#explain-a-refused-external-call)

### Smoother audio on ESPHome phones

Converting a 16 kHz microphone to a 48 kHz PCM call could lose one packet
about every ten seconds. The converter now keeps the input and output on
the same clock. The Spotpear Ball V2 phone and FULL profiles also share
the display configuration and can send pixels straight from PSRAM.
The first packet's encoding time no longer delays the next microphone
packet. Repeated calls reuse the speaker queues when their sizes match.
Rebuild the device with the matching ESPHome components for these changes.

### Two-way audio on SIP phones using Opus

Some desk phones accepted a call but started no audio when the SDP named
the codec in uppercase. VoIP Stack now writes `opus/48000/2` in both offers
and answers and still accepts either spelling. Codec priorities, payload
numbers and packet timing stay the same.

### Keep calls moving while Home Assistant is busy

One audio process handles SIP calls, paging, conference mixing and the
playback of queued voice prompts. It starts with the integration. A browser
can keep its 48 kHz PCM audio on a direct WebRTC data channel while Home
Assistant handles call controls. Choose **Opus 48 kHz** under the card gear in **Media devices > Audio codec**
to save bandwidth. PCM remains the default. The existing WebSocket takes
over if WebRTC cannot connect.

[Audio timing measurements](docs/WHATS_NEW_2027_1_0.md) and
[audio transport and troubleshooting](docs/ACCOUNTS_AND_CLIENTS.md#call-audio)

### Reach the right destination on incoming provider calls

If a TCP or TLS provider connection drops, VoIP Stack looks up the servers
again. It can return to the first server or follow a changed DNS address.

An incoming call now uses the line's media address settings, including
when you put the caller on hold and resume. Each registered UDP line can
advertise the public SIP address and port its provider observed.

If an outside caller reaches an offline extension that forwards to a
mobile, the PBX starts audio on both provider lines behind NAT. This lets
the router admit the caller's voice even when neither side has spoken yet.
[Check a mobile diversion](docs/SIP_TRUNK.md#incoming-and-outgoing-media-through-nat)

On a voice call between SIP phones, either side can request video later.
Both sides must accept the change. If the other party declines, the voice
call continues.

If a phone loses its connection while still registered, the PBX can follow
**When unavailable** as soon as the invitation expires. Callers no longer
wait for SIP cleanup before they reach the next destination or voicemail.
The active call count and conversation duration stop at hangup.

### New SIP accounts start with voicemail

Automations can send callers straight to a new account's mailbox. When the
shared speech provider is configured and usable, new accounts also start
with transcription enabled. Existing account settings, call forwarding and
email delivery stay unchanged. The mailbox folder appears on first recording.

### Keep calls to registered UDP phones connected through NAT

Some phones repeat a private address when answering. VoIP Stack now uses
the address and port observed at registration when the phone repeats that
same Contact endpoint. This fixes calls dropping about 32 seconds after
answer. A SIP caller can also redial as soon as the PBX acknowledges
hangup, even while the other phone takes time to close its call.

### Answer a door call even when video negotiation fails

If an initial SIP answer accepts audio but returns an unsupported video codec,
VoIP Stack can keep the audio call connected. Home Assistant **Repairs** now
identifies the last known phone or trunk whose incoming offer could not be
used. A malformed optional frame rate no longer discards usable audio.

[Video calls](docs/SIP_VIDEO.md) can switch between agreed formats on a
dashboard or a direct SIP relay. Compatible Main and High H.264 door cameras
can reach the browser without conversion. A phone that only receives video
leaves the dashboard on the contact list.

### Keep the doorbell reachable

- You can be heard at Dahua door stations that list PCMU but speak PCM/16000,
  when they call and when you call their registered account. VoIP Stack now
  answers in the codec the station uses. No setting is required.
  [Guide](docs/DAHUA.md#dahua-registered-with-home-assistant)
- A phone in standby that never replies no longer keeps the other lines busy.
  As soon as the call ends, the doorbell, the caller, the called phones and
  their cards can call or ring again. Before, they could stay busy for up to
  32 seconds.

**Select inbound call destination** can send a caller straight to a mailbox
or use it if the selected phone is offline. When equally ranked automations
choose conflicting routes, Repairs lists the identified automations.
[Check the priority rules](docs/AUTOMATION_DIALPLAN.md) before relying on
an unattended door station.

### Read what your phone is dialing

Every PBX function now has [one readable name](docs/FEATURE_ADDRESSES.md) that
future releases will keep. Provisioned phones call `mailbox` for voicemail and
its message light. A supported Fanvil BLF key answers a ringing colleague with
`pickup+101`.
The phone card and phone menus open a message by its date and time, such as
`mailbox*20261208162704`. The same digits end its file name. The `*97` and `*8101`
codes remain as aliases, so existing keys and automations need no changes.
In **Reconfigure > Function codes** you can also choose a numeric prefix to sign
in to a queue or pause. The phones receive the new settings at their next provisioning update.

### Voicemail is one clear file

A new message is saved directly as Ogg Opus while the caller speaks, for example
`Test/Casa-2026-12-27_12-05-38.opus`. The folder is the mailbox and the file name
is the caller, date and time. The same name identifies the message in events,
actions, the card and phone menus. Earlier messages take their new name at the
first start and keep their audio.

### Stay in control during a call

Hold and resume calls from either phone card. A minimized call stays above
the Map panel. If someone rings while the line is busy, the card keeps the
latest missed caller visible after hangup. Tap the notice to dismiss it.

### Control a distant ESP display

[Watch the ESP mirror demo](docs/WHATS_NEW_2027_1_0.md#reach-the-esp-screen-from-your-dashboard).
Swipe, tap or hold on the dashboard to operate the physical display. Updated
ESP phones also show a speaker icon for media players in Contacts.

### Let reception take a message

A receptionist can check an approved phone, optionally check whether its
assigned person is in the Home zone, and [send the caller to voicemail](docs/ASSIST_INTENTS.md#check-availability-and-take-a-message).
Choose each permission separately. Callers can leave messages without
gaining access to recordings.

### Transfer callers to a queue with an automation

A receptionist can now transfer calls to an approved queue even if the
queue uses an automation for unanswered calls. The queue keeps its
[configured exits](docs/ASSIST_INTENTS.md#transfer-to-a-queue-with-an-automation).
The assistant cannot call the automation directly.

### See who is calling

A compatible desk phone can display a [caller photo](docs/LDAP_PHONES.md#contact-photos)
while it rings. Phones sharing one extension can request different image
formats. Add the picture once in **Contacts**. When you create an extension
from a contact, the account editor suggests the person you chose for the photo.

### Hear the difference between ringing and waiting

The [card and Dashboard](docs/USER_GUIDE.md#what-you-hear-when-you-call)
play local progress tones. A provider announcement takes priority. Updated
ESP firmware also distinguishes a ringing phone from a forwarded or queued call.
Compatible calls now use the packet duration requested by each receiver,
including 60 ms G.723.1 packets, without adding codecs to the SIP offer.

### Separate two lines from the same provider

Choose a [local SIP port](docs/SIP_TRUNK.md#register-two-udp-lines-with-the-same-server)
for each registered UDP trunk when both lines share a server. The incoming
number preview distinguishes offline extensions from unassigned numbers.
**Open provisioning** on a physical phone now takes you directly to its
[private setup URL](docs/PHONE_PROVISIONING.md#dhcp-and-manual-provisioning).

### Register with providers that publish only SRV records

Set **Remote SIP port** to **0** to
[find the provider server through DNS](docs/SIP_TRUNK.md#find-the-provider-server-through-dns).
If one server does not answer, the line tries the next and stays on the one that
works.
Existing lines keep their saved port.

### Manage Contacts and personalize Favorites

Administrators can open [Contacts](docs/CONTACT_SOURCES.md) in the Home Assistant
sidebar to manage numbers and visibility. Open **Phonebook** on a card to
call or transfer. Star a number to add it to the
[Favorites](docs/DIALING_CONTACTS.md) of your account. Contacts shows the
new count as soon as the star changes. Reloading Contacts now keeps
the directory available.

### Hear who is calling and see which team they need

Set a [caller label and a ringtone](docs/DISTINCTIVE_RINGING.md) on a ring
group or a queue. Only the current team label appears. A personal ringtone
takes priority, followed by the team, incoming line and phone.

### One contact for a person with several extensions

In [Contacts](docs/CONTACT_SOURCES.md), link a person's existing accounts or
create a new one. Keep a mobile number private and choose it for direct-call
[forwarding](docs/PHONE_ROUTING.md). Editing that number updates linked rules.
The phone can also show the caller's name when the provider repeats the
same number in a different national format.

### Give each department its own inbox

Choose a [voicemail destination](docs/VOICEMAIL.md) to take a message without
ringing a handset. Enter the [email address in Contacts](docs/VOICEMAIL.md#receive-voicemail-by-email)
once. **Send recordings by email** and **Transcribe new messages** work
independently. Editing the address updates linked mailboxes with email
enabled. You can edit an account with voicemail off while a phone connects.

### Route calls by number, team and availability

- Preview [direct dial blocks and exact numbers](docs/INBOUND_NUMBERS.md)
  before saving a SIP line. Unassigned extensions cannot turn into public calls.
- Configure [queue entry and exit conditions](docs/GROUPS_AND_QUEUES.md),
  escalation, announcements, keypad exits and spoken operator confirmations.
- Dial an [internal assistant](docs/ASSIST_INTENTS.md) to start your usual
  Home Assistant pipeline. Only receptionists have a destination list,
  selectable call controls and simultaneous call limits.
- Use Assist to sign in, sign out, pause, resume or check your queue state.
  Leave a voicemail by name or change forwarding to your linked mobile.
  [Update the sentences](docs/ASSIST_INTENTS.md#install-or-update-your-sentences)
  for native recognition. Agents using the Assist API receive the phone tools.
- Additional [phone profiles](docs/PHONE_PROVISIONING.md) can be supplied by
  separately installed integrations. The built-in catalog remains available.

## 2026.12.2

### ☎️ Your ESP is a SIP phone

Adding an ESPHome phone with a standard VoIP profile automatically creates
its first SIP account. To use a different account, open the account's gear
under **Settings > Devices & services > VoIP Stack**. To create one with a
different name, choose **+ SIP account**. Under **Physical phones**, add the
ESP and select **Submit**.

<img src="docs/images/esp-phone-picker.png" width="386" alt="Select the ESP under Physical phones on a SIP account.">

Keep the first line to receive calls on both accounts. To move the phone,
unlink it from its old account. Deleting the account also deletes its voicemail
and recordings and disconnects every other phone using it.

On the handset, **Options > SIP accounts** lets you choose the outgoing line.
The ESPHome device page shows registration for each line. Update both the
integration and firmware for managed lines. Standard profiles support two
accounts, including manual ones. See the [illustrated setup](docs/USER_GUIDE.md#add-an-esphome-phone)
and [how to configure up to four lines](docs/ESP_REGISTRATION.md#choose-a-sip-account).

### 📒 Contacts and the phone cards

- The [Contacts panel](docs/CONTACT_SOURCES.md) shows internal destinations
  alongside address book contacts. Export the filtered list, check conflicts
  before importing and restore missing media or automation destinations.
- The Phonebook card keeps the selected sensor, title and reading position
  across updates. Long numbers fit narrow cards.
- The Dashboard distinguishes destinations with the same name and keeps
  controls available when the selected account or language changes.
  If a different call arrives between pressing and releasing **Answer**,
  the new caller keeps ringing until you choose to answer.

### More changes

- Speak through Google Nest and other compatible Home Assistant media players
  from an internal phone or the VoIP Stack card. Live announcements stream
  as mono MP3 at 48 kHz and 128 kbit/s. See [speaker setup](docs/USER_GUIDE.md#make-a-live-announcement-on-a-speaker).
- A keypad menu can now read the question while it listens. The first key
  interrupts the prompt and counts toward the answer in
  [Wait for keypad input](docs/SERVICES.md#voip_stackwait_for_dtmf).
  See the [single-key menu in the editor](docs/USER_GUIDE.md#build-a-keypad-menu).
- Each SIP account has a **Can call external numbers** switch for automations.
  Existing number exceptions still apply.
- The [wired P4 example](yamls/voip-only/esphome-native/generic-p4-ethernet-voip.yaml)
  uses ESPHome's I2S microphone and speaker. The wiring follows the Waveshare
  ESP32-P4-ETH. The board still needs a physical test.

- Contacts can have a photo. Choose and crop it in **Contacts**, or bring it
  along from a vCard import or a CardDAV address book. Phones find a link to
  the photo in the LDAP directory, and contact categories are published as
  `businessCategory`. See [contact photos](docs/CONTACT_SOURCES.md#contact-photos).
- Link a Home Assistant person to a SIP account. Our LVGL phone profiles
  include `caller_images` in `firmware_features` so their portrait can fill the
  ringing and call screens. **Receive caller images** starts on. Answering
  keeps the portrait in place from the first frame, without the green flash.
  Video takes priority.
  For other address book pictures, add `contact_photos` to
  [the phone's feature list](docs/ESP_REGISTRATION.md#show-a-caller-photo-on-an-esp-screen).
  You can also associate a person with a contact or use a local photo folder.

- Show short Assist replies on round displays even when the text arrives
  before the response screen opens.
- Clarify how to call another extension across networks and why the calling
  tab cannot also answer the call.
- On ESP32-S3, the video renderer uses `esp_new_jpeg` by default
  and falls back to `esp_jpeg` when needed. Display geometry stays unchanged.
- Audio Stack preserves the hardware volume curve on startup when
  `master_volume_min_db` is omitted. Maximum volume is unchanged.

### Fixes and credits

- If the phone starts before Wi-Fi has an address, it checks again every
  second for a local IP. Previously the first SIP registration could wait
  another 30 seconds. The retry rules for PBX errors stay the same.
- A speaker that starts playing music just as you dial keeps playing unless
  it supports native announcements.
- Disabling a SIP account pauses its managed ESPHome line. If you change
  the password while it is disabled, the ESP gets the new settings when
  you enable it.
- Removing a managed ESP no longer creates duplicate Home Assistant entities
  when the phone disconnects during voicemail cleanup.
- If you have two account editors open, saving an ESP assignment preserves
  newer desk phone settings. Reopen the editor if the selected device has changed.
- When you rename a person in Home Assistant, linked contacts follow the
  new entity ID. Removing the person clears the link so a new person
  cannot inherit it.
- [@carlmegens](https://github.com/carlmegens) contributed [photos and categories](https://github.com/n-IA-hane/esphome-intercom/pull/202)
  and the [ESPHome LDAP support](https://github.com/n-IA-hane/esphome-voip-stack/pull/7).
- [@oraad](https://github.com/oraad) contributed [Arabic translations](https://github.com/n-IA-hane/esphome-intercom/pull/199)
  and [the correct default trunk label](https://github.com/n-IA-hane/esphome-intercom/pull/200).
- [@danieldietzler](https://github.com/danieldietzler) contributed [provider discovery through SRV records](https://github.com/n-IA-hane/esphome-intercom/pull/205).
- Fixed [@apaneiro's report about accented names on round displays](https://github.com/n-IA-hane/esphome-intercom/issues/201).
- The headless Waveshare S3 Audio board now uses the ESP-IDF default for TLS
  buffers after [@dverbena's TTS report](https://github.com/n-IA-hane/esphome-intercom/issues/194).

## 2026.12.1

- Set a speech-to-text provider and language once in **Reconfigure > Voicemail
  transcription**. Enable **Transcribe new messages** under **Voicemail** on
  each SIP account. Existing per-account provider and language settings
  continue to take priority.

- **Firmware breaking change.** The firmware profiles require ESPHome 2026.12.0
  and select ESP-IDF 6.1.1 on S3 and P4. See [migration and downgrade
  notes](docs/BREAKING_CHANGES.md#development-firmware-for-esphome-202612).

- Open **Media > VoIP Stack** in Home Assistant to browse voicemail,
  recordings, transcripts and SIP text messages by account. Existing files and playback links stay in place.

- Follow calls in Home Assistant Activity and INFO logs. Short references
  keep concurrent calls separate. The event appears first, followed by
  the route or connected parties. Showing keypad digits and PINs is opt-in.
- Save optional voicemail transcripts using a Home Assistant STT provider.
  Read, listen and delete from the account card, popup and Dashboard.
  New recordings can use WAV or Ogg Opus and readable mailbox folders.
  Send text or saved transcripts to registered phones with SIP MESSAGE.
- Choose a local HA Media ringtone in the browser. Preserve settings made
  before the first account update, including when a previous value exists.
- Use the existing service device switch to enable a group. The editor
  keeps its setting and a disabled HA device blocks new calls.
- Keep ordinary SIP ringing when a physical ESP phone lacks a line action.
  Selecting the logical account keeps its hands-free callback behavior.
- Add examples for missing doorbell calls, a recorded visitor reply
  and a separate camera beside the account card.

- Add optional two-way audio for live paging groups, with manual answer.
  Recipients answer individually. Only the caller hears their replies.
  Announcements and existing groups keep their one-way behavior.

- Allow selected external numbers while an account's external calls are
  blocked. Resolve number contacts on explicitly selected lines before checking
  access. Expose the permission and exception count to automations, and the
  full list in the administrator's `list_accounts` response.

- Restore hands-free account calls started by HA actions without requiring
  global Auto answer. Request automatic answering on the calling leg for that
  call only, then connect the destination through the same retained client.
  Ordinary incoming calls keep their existing answer policy. Shared-account
  clients still compete for the same calling leg.
- Keep an incoming callback's popup and minimized call controls available when
  it becomes the calling leg and the user changes HA views. Normal outgoing
  calls continue to leave the incoming-call popup closed.
- Add external contact sources.
  Copy contacts one way from a CardDAV address
  book using the new **Address book**
  row on the integration page. Synced contacts name incoming callers by their
  international number and can be dialed by their preferred number, or their
  SIP address when they have no number. They never create phones, devices,
  entities or saved destinations. A failed sync keeps the last good copy.
- Add an administrator **Contacts** panel to search, add, edit and delete
  contacts, import a `.vcf` or `.csv` file with a preview of duplicates and
  route conflicts, order address books and set the home region and the ESP
  static contact reserve.
- Share contacts per address book (**Caller ID only**, **All** or **Categories**)
  with a per-contact override. Phones, the phonebook sensor and dashboard cards
  and Assist use the shared set. Private contacts can still name callers.
- Keep managed ESP phones within their 64-entry directory limit. Every internal
  entry is kept and shared contacts are trimmed in priority order to fit, after
  a reserve for static contacts. Desk phones receive the full shared set.
- Keep native contacts on the integration page and retain the existing
  configuration version. Panel contacts and CardDAV data use private storage.
  The optional `include_contacts` export includes private address books.
- Make `add_contact` and `remove_contact` refuse to rewrite contacts that cannot
  be read. `set_contacts` and `clear_contacts` act on both the store and the
  subentries, Automation contacts included.

### Fixes and thanks

- A SIP phone can answer a call already ringing on its account after waking up
  or changing ports. Thanks @nonnname for [#187](https://github.com/n-IA-hane/esphome-intercom/pull/187)
  and for testing on a locked iPhone. See [mobile registration](docs/RINGING_POLICY.md#registration-changes-while-ringing).
- Early card preferences survive the first account update. Thanks @alxtikhonov ([#180](https://github.com/n-IA-hane/esphome-intercom/pull/180)).
- Two-way paging started with @jamestalmage ([#184](https://github.com/n-IA-hane/esphome-intercom/pull/184)).
- Thanks @oraad for CardDAV address books ([#185](https://github.com/n-IA-hane/esphome-intercom/pull/185)).
- Thanks @hruba202 for clearer Czech trunk and automation labels ([#188](https://github.com/n-IA-hane/esphome-intercom/pull/188)).

## 2026.12.0

- Trigger Call received when the PBX offers a call to the receiving account,
  including phones that answer without sending 180 Ringing. Keep account and
  group filters tied to the offered destination across forwarding.
- Keep implicit automation controls on the triggering SIP account. An associated
  ESP is controlled through its native API only when that physical client is
  explicitly selected. ESP mirror controls retain their existing behavior.

- Keep the Waveshare S3 Touch LCD 1.85C V2 FULL firmware within its OTA
  partition with size optimization for both AEC and AFE display profiles.
  The full feature set is retained.

- Match Dashboard SIP accounts to their registered ESP clients without showing
  the selected account as another phone. Voicemail playback shows its active
  call in the header with the normal Hang up action.

- Remove the redundant firmware feature-name checker. YAML packages select
  capabilities and dependencies; ESPHome validates the selected components.
  An older copy of the checker can no longer reject directory, BLF or MWI.

- Keep voicemail controls visible on an idle VoIP Dashboard when its own
  account has messages. Opening the mailbox uses the existing message controls;
  an empty mailbox returns to the ordinary dashboard.

- Deliver `call_received` to the receiving SIP account before answer, including
  direct SIP destinations and calls placed from a browser. Forwarding automations
  use the receiving account consistently without duplicating incoming events.

- Add French integration translations and Assist sentence examples from
  [koying (#155)](https://github.com/n-IA-hane/esphome-intercom/pull/155),
  adapted to current SIP accounts. French UI coverage is partial; newer
  untranslated entries retain English text.
- Apply Czech wording improvements from
  [hruba202 (#144)](https://github.com/n-IA-hane/esphome-intercom/pull/144)
  to the current account and trunk forms.
- Add current trunk display names to call events and preserve receiving and
  placing line identities during transfers, from
  [oraad (#167)](https://github.com/n-IA-hane/esphome-intercom/pull/167).

- Keep the maintained camera fork on both release channels when switching YAML
  sources. Release recipes use `main`; development recipes use `dev`.

- Keep ESP mirror calls on the selected phone's native controls even when its
  SIP account also supports HA cards. Contact selection, answer and hangup stay
  on the ESP; mirror calls do not acquire browser media.
- Keep physical ESP phones available in the ESP mirror card editor when their
  SIP accounts also support HA cards. A removed phone can be reassigned to
  another physical phone without changing SIP account selection.
- Save settings on automatically provisioned SIP accounts without reporting a
  conflict with that same account.
- Keep camera controls on each card, popup or physical phone. Remove the
  account's Send video form field and duplicate switch; clients sharing the
  account keep their own camera choices and public action fields stay accepted.
- Simplify native account and trunk configuration with common fields first and
  separate closed sections. Show physical-phone bindings by handset and line,
  keep four incoming-call rules in one menu each, and distinguish account from
  physical-phone editors. Blank trunk-password edits preserve the saved value.
- Move the external-call permission into **Outgoing caller ID** in the account
  editor. The existing administrative action changes the same saved permission;
  the former External calls switch is retired.
- Negotiate audio automatically from declared client capabilities without global
  or account codec preference lists. Keep independent trunk format allowlists
  and each leg's negotiated rates and packet times.
- Separate action options from the closed **Specific call** footer across the
  existing Home Assistant actions. Keep generation and dial-attempt guards
  accepted in YAML while hiding them from the visual editor. Complete practical
  labels and help in English, Italian, German, Czech and Brazilian Portuguese.
- Collect up to 32 keypad digits by default and finish after a three-second
  pause, without requiring `#`. Keep an optional end key separate from the pause
  timer and retain existing explicit values. Native keypad conditions can match
  the completed input without templates or response variables.
- Select several paging groups without keyboard modifiers, save once or clear
  all memberships, and show the confirmed selection using readable group names.
- Explain firmware and account Repairs with readable phone names, maintained
  YAML links and steps in all five languages. Saving unchanged trunk connection
  settings keeps its existing client even while the peer is unreachable.
- Update ordinary SIP accounts' call-state sensors from the same committed
  phone state used by call conditions and availability.

- Start another call after cancelling a pending transfer. The original
  transfer action completes with its cancellation result and cannot leave
  the card's Call button disabled or interfere with a later transfer.
- Keep the caller's name and extension together during a transfer, and show
  the retained phone as busy while the new destination rings. Parked callers
  show their parking destination instead of the phone that has left the call.
- Retrieve parked calls and pick up ringing extensions after a routing
  automation has finished, without an incorrect busy response.
- Refresh the dashboard after navigating back to an active call, and show
  remote hold changes without reloading the page. Answer with video uses the
  camera choice for that call while preserving your saved Send video preference.
- Hold an established video stream before moving its media endpoint when
  parking. A failed move restores the original call; an immediate pickup cannot
  be ended by the previous parking task finishing late.
- Enable the card's Park action for video calls supported by the PBX. Retrieve
  the call on an audio-only SIP phone, or keep video with a compatible phone.
  Parking it again preserves the source's video offer for a later video pickup.
  This also supports video calls between two browser clients, keeping the retained
  browser's camera control independent of the other phone's video.
- Keep the resumed video's directions tied to the current phones. The previous
  browser's camera choice no longer limits a new videophone after pickup;
  the retained SIP phone's own video preferences are respected.
- Keep audio calls connected when a Home Assistant pickup action rings a SIP
  phone, reusing the parked call's existing audio and RTCP connections.
- Restore the card's video when retrieving a parking slot through an automation
  route, keeping late notifications from an earlier call away from its media.
- Reconnect the retained browser's audio when pickup returns to a local call,
  preserving its running video. Migrated account identities keep their media
  lifetime checks, and browser pickup drains the previous audio receiver first.
- Request a fresh picture from compatible video sources after pickup, so the
  new receiver can decode promptly. Failed recovery feedback does not stop RTP.
- Keep audio connected when a hostname or outbound proxy sends symmetric RTP
  from the selected SIP peer. Media source filtering uses that peer's numeric
  address while retaining the logical SIP destination and rejecting strangers.
- Wait for audio shutdown before changing AEC mode. If shutdown times out,
  keep the current mode instead of reconfiguring a processor still in use.
- Complete the Italian account-recovery Repair instructions, including explicit
  retirement of a duplicate legacy call-state sensor.
- Start a Welcome menu once when the call reaches that Automation contact.
  Forwarding to a ringing phone no longer starts the IVR again; a call sent
  back to Welcome can enter the menu again.
- Keep the other camera running when one party switches Send video off or on,
  without an unnecessary camera restart on the opposite side.
- Show readable field names in native Home Assistant Repairs, keep advanced
  settings collapsed initially and open the form without a spurious error.
- Handle empty legacy parent settings during migration and preserve pending
  retired-trunk-menu notices until their native Repair is saved. Preserve the
  existing account, subentry, device and entity
  identities, credentials, mailbox and card references. Clear completed retry
  Repairs and keep credential values and raw exceptions out of Repair guidance.
- Recover an upgrade blocked by duplicate historical call-state sensors through
  Home Assistant Repairs. Review the old and current sensor, update references
  to the current one, then explicitly confirm retirement of the old sensor.
  The account, current sensor, device and SIP credentials are retained.
- Preserve each legacy provider's settings and enabled state when creating
  named trunk entries. Keep an explicit default or no-default choice, and do
  not merge a separate existing provider into the migrated line.
- Offer native VoIP Stack devices and entities in the incoming trunk destination
  selector, alongside manually entered routes. Propose the preferred HA account
  for a new trunk and preserve existing explicit destinations. Ordinary incoming
  calls route without automatic digit collection.
- Give Automation contacts their own native HA device and call-event entity.
  Select either in the call-received trigger, then play TTS or recorded audio,
  collect menu choices or a full extension, and forward that same call. The
  Welcome recipe waits for a pause between digits and optionally accepts `#`.
- Accept explicit zero for unlimited parking residence, queue maximum wait,
  conversation recording duration and voicemail message duration. Keep finite
  initial values and saved positive limits. Other input, preparation, no-agent
  and retry waits retain their finite constraints; storage quotas still apply.
- Expand the PBX and upgrade guides with shared SIP registrations, managed ESP
  provisioning, direct incoming routing and explicit Welcome menus. Preserve
  the earlier hardware evidence separately from acceptance of this release.

- Keep legacy incoming-trunk aliases attached to the original account after
  login migration. Deleting that account no longer rings another account
  selected in a Home Assistant card.
- Preserve disabled audio RTCP when the browser updates its negotiated media,
  including Dahua calls that change audio format.

- Add new programmable phone keys at the end of the draggable list without a
  manual position field. Use the sole configured SIP account automatically,
  or choose a named account when the phone has several lines.
- Offer the complete PBX directory for speed-dial keys, including ring groups,
  queues, conferences, paging, Assist and automations. Preserve the destination
  through validation and the generated Fanvil or Snom configuration. Keep BLF
  limited to destinations that support phone-state subscriptions.
- Clarify what updating a telephone model's configuration instructions does.
  Use dark backgrounds in the existing call diagrams and replace the mobile
  notification animation with a real Android Companion recording.

- Edit queue membership and distribution order in one native, draggable list
  of Home Assistant phone devices. Explain the queue's ring, retry and waiting
  timers separately from each phone's personal no-answer policy.
- Reorder programmable phone keys directly in their main list. Preserve
  explicit position changes, new assignments and unmanaged gaps, and remove
  the separate key-order page.

- Deliver incoming trunk calls to the mailbox selected by the phone's forwarding
  policy and keep the same call and media owner through recording and hangup.
- Resolve a selected local phone by its identity before interpreting names
  containing an at-sign or a trunk service-code prefix.
- Freeze coordinated component and catalog revisions once per CI run. Include
  uncovered mutations in the test-effectiveness score and check the ESPHome
  test interpreter before starting firmware-backed software tests.

- S3 profiles now set the flash mode through ESPHome's native `esp32.flash_mode`
  option. WS2812 status lights use `channel_colors` and keep each board's color order.
- Phone provisioning tests now use the catalog revision recorded with the
  release candidate. The Snom 360 profile supports twelve SIP lines and twelve
  programmable keys. Update the model profile to use them on an existing phone.
- A saved automatic ring group no longer produces a collision warning when
  its member phones publish the same group with the same membership.
- Incoming trunk calls to a shared SIP account now ring its registered desk
  phone and its Home Assistant card. Either can answer, including when the
  account has the same name as the Home Assistant installation.
- Updated ESP firmware can register again after a managed password change even
  when the PBX rejects the old phone-status subscriptions. During a call,
  **VoIP Diagnostics** shows current packet counters on demand. Periodic
  sampling in device activity is reserved for firmware with `audio_debug` enabled.
- The SIP account card excludes its own account from the destination list
  even when a desk phone shares the line. Other available card-only accounts
  can be dialed from the same list.
- Snom 360 BLF keys use the selected line's SIP address when monitoring a
  name containing spaces, so dialing and monitoring reach the same account.
- Maintained firmware recipes are built with ESPHome 2026.11.1. The shared packages load
  the selected voice and playback backports when the profile uses those features.
- Choose a device by its Home Assistant name and icon when assigning a desk
  phone line or BLF key. Single-position profiles show
  both selections directly in the form. An automatically generated key label
  fits the phone's display, even when the device name is longer.
- An existing 2026.11 browser phone named `Casa` becomes a SIP account
  with the username `Casa` on upgrade. Its extension and dashboard references
  stay on the same record. Spaces and capital letters in the legacy phone name
  are preserved in a newly assigned login. Existing SIP credentials are preserved.
- Managed ESP phones have a SIP account device in VoIP Stack. Open it to see
  registration and call state. The ESPHome hardware device retains its audio
  controls, sensors and existing dashboard references.
- A [new managed ESP phone](docs/ESP_REGISTRATION.md#how-the-esp-gets-its-sip-username)
  uses its ESPHome friendly name, falling back to the node name. With MAC
  suffixes enabled, it uses the node name already suffixed by ESPHome.
  Previously enrolled ESP phones keep their saved login and password.

- Configure a discovered desk phone with an optional first SIP account. A
  DHCP change leaves the manual address field empty. The physical device's
  configuration link lets administrators copy the complete provisioning URL.
- Deliver the model's correct file or directory through SIP PnP or DHCP.
  A confirmed DHCP discovery can now reach its first file download after HA
  restarts. Add DHCP detection for 26 documented Yealink models. Document
  [how switch port timing can affect provisioning at boot](docs/PHONE_PROVISIONING.md#phone-discovered-but-still-waiting-for-its-file-after-boot)
  using a verified Snom 360 case.
- Distinguish a file waiting on the PBX, a download and a registration from
  the physical phone. The updated Snom 360 profile supports configuration
  refresh, alongside the existing Fanvil X3U Pro application method.

- Offer Snom 360 handsets already known to Home Assistant's DHCP discovery,
  including on networks where the phone's SIP multicast is not delivered.
  DHCP and SIP use one discovery card and require explicit adoption.

- Keep the caller's card and dashboard in outgoing progress while a local
  application or remote destination rings. Incoming answer controls, popups
  and automatic answer follow the offer for the selected account.
- Allow an administrator to choose existing paging groups in the phone card's
  options. Both editors update the same group records, including empty groups.
- Run the dashboard snapshot check against the shipped JavaScript modules.
  Verify that each queue offer ends on the same attempt that started it,
  including when a browser and a SIP handset share an account.
- Fix conference shutdown when the last participants hang up together and the
  mixer is finishing its last tick. The hangup actions complete and free the
  accounts for the next call. Reported in [#166](https://github.com/n-IA-hane/esphome-intercom/issues/166).

- Discover SIP phones independently of provisioning. An unadopted handset
  appears in Home Assistant without receiving a configuration URL. Recognize
  the percent-encoded MAC announced by Snom 360 firmware.

- Show the parties in completed call activity for the PBX and its SIP accounts.
  Enable Home Assistant debug logging to follow number normalization, routing
  decisions, phone policies, queue offers and fallbacks by Call-ID.
- Refresh the portrait Companion screenshot using Frosted Glass Dark and
  clean up the print texture of the illustrated doorbell call flow.

- Validate the desk-phone provisioning address when enabling provisioning.
  When the automatic address is unavailable, the form and phone status explain
  how to configure HTTPS or allow HTTP on a trusted LAN.
- Use consistent Italian call controls in the compact card, popup and
  dashboard. Keypad buttons retain keyboard focus, and voicemail actions
  identify the caller and date for screen readers.
- Document the HA upgrade and backup restore paths, the matching ESPHome
  recommended builder, and optional G.722 on compatible ESP phones.

### Official component alignment and independent rendering

- Offer an experimental [adaptive speaker volume switch](docs/ESP_ENTITY_SURFACE.md#optional-adaptive-volume)
  in the YAML profiles that include the shared Audio Stack controls.
- Opt in to the experimental **Stop** command to silence a ringing timer on ESP profiles with
  local wake-word detection and timers. Active calls and Assist keep their
  normal behavior. [Setup and recognition results](docs/DEPLOYMENT_GUIDE.md#stop-a-ringing-timer-by-voice)
- Build coordinated Intercom recipes with ESPHome 2026.11.1 and the shared
  platform packages. Standalone components retain their declared minimums.
- Align the remaining wake-word, Voice Assistant and playback providers with
  one complete official ESPHome revision. Keep only the documented lifecycle
  corrections until their upstream replacements are qualified.
- Publish the focused HTTP completion proposal as
  [PR22787](https://github.com/esphome/esphome/pull/22787) and contribute the
  broader player error/replacement policy to
  [existing PR22118](https://github.com/esphome/esphome/pull/22118#issuecomment-6914576261).
  MWW [PR22781](https://github.com/esphome/esphome/pull/22781) and Voice Assistant
  [PR22782](https://github.com/esphome/esphome/pull/22782) remain separate proposals;
  publication does not mean integration or a qualified official replacement.
- Record the selected H.264 candidate fork at `176cda6`, on official `08a0b658`,
  with one default-off Kconfig DB-buffer preference and allocation diagnostic.
  On the qualified P4 it recovers about 240 KB of internal memory and restores
  audio-task creation and networking. Duplex H.264 data was verified; the
  optional vendor Unity case is compiled but not presented as hardware-executed.
  Propose the narrow allocation option in [Espressif PR28](https://github.com/espressif/esp-h264-component/pull/28).
- Select the official Espressif GMF provider while retaining ESP-SR 2.6.0.
  Record renderer and screenshot repositories in the shared qualification
  catalog and identify development ESPHome installations by their Git commit.
- Follow ESPHome's recommended P4 SDK without a source pin. Apply the official
  PPA and SDMMC fixes to checksummed build-local sources for the exact supported
  5.5.6 and 6.0.3 tags, preserving the installed SDK and original build targets.
  Keep the official CSI correction in the camera dependency.
- Apply Espressif's rotated DMA block fix to the P4 display driver. A small
  rotated redraw, such as the Hang Up button during a video call, can otherwise
  stall the display and trigger a watchdog reset. In one repeat on an ESP32-P4,
  the same button ended a minute-long two-way JPEG call and returned to idle.
- Declare P4 PSRAM execution through the official framework option so the
  display and camera drivers share the correct interrupt memory policy.
- Capture P4's composed UI/video through the display owner's public readback,
  selected automatically from `lvgl_id` without a forced redraw. Preserve S3
  LVGL capture, legacy selectors, native actions and one additional output rotation.
- Move P4 rendering into the independent renderer repository and create the
  VoIP adapter from the ordinary sink reference. The renderer no longer owns
  telephone formats, negotiation or transport lifecycle.
- Retain a minimal upstream-aligned MIPI display adaptation as the single
  owner of RGB/YUV transforms, framebuffer writes and UI/video serialization.
  P4 uses its public pixel transaction; S3 retains LVGL image presentation.
  Propose the generic display API in [PR22789](https://github.com/esphome/esphome/pull/22789)
  with its [developer documentation](https://github.com/esphome/developers.esphome.io/pull/348).
- Record default-SDK receive-video windows of 9.696 and 9.941 FPS. Preserve the
  repeat's strict browser failure with 24 startup audio-playout drops. A matching
  true-SDK 6.0.3 call measured 9.824 FPS, with strict browser audio passing and
  no RTP loss. Restore the recommended-SDK candidate after that forward check;
  physical white flashes and acoustic quality remain unverified.

### Home Assistant configuration and lifecycle

- Wait for the actual browser audio device clock before starting a call or
  answering, and retain the prepared microphone graph through media setup.
  The original Casa-to-WS3 path now has zero startup playout drops, with the
  transmitted tone and received PCM verified independently. No buffer, jitter
  target, DSP setting or ESP firmware change is required for this correction.
- Follow only the relevant ESPHome entity changes through HA's indexed state
  listeners. Preserve device and entity identity during registry changes.
- Remove entry-owned persistent Stores only when the integration is deleted;
  ordinary reloads preserve their data and pending saves cannot recreate
  deleted storage.
- Use shared native HA form controls in the card editors. Persist VoIP section
  strategy account selections so configured cards remain callable with every
  browser closed.
- Keep native physical-phone forms readable: named model choices and account
  name/extension summaries replace raw configuration references. Existing
  canonical associations are unchanged. Refresh actual native form screenshots.
- Retain an explicit December stable-release checkpoint for the newer Repair
  ownership and Assist processing APIs. Qualify development Core separately;
  do not require a household Core development installation.


### Camera sources and documentation

- Distinguish stable and preview setup instructions using their actual account
  and card labels. Document physical-phone provisioning as an available
  feature, and align BOX V2 profile headers with the existing ESPHome 2026.12
  minimum.
- Include the real Chromium decoder-recovery regression in the browser CI
  catalog, so the browser job executes it alongside the other media checks.
- Build Dev P4 camera profiles and coordinated CI from the project camera fork,
  including shared admission before hardware JPEG processing. Camera
  [upstream PR9](https://github.com/Psix-anp/esphome-esp-video-camera/pull/9) is
  ready for review with 99 local software checks; those checks do not establish
  a physical frame-rate gain. Main/stable keep
  the upstream camera source. The C++ already used by the qualified private P4
  firmware is now selected by public Dev profiles as well.
- Keep queue operator controls available in a standalone ESP mirror card, using
  the existing shared phone-state subscription. Changing to a passive phonebook
  or removing the card releases its observer without adding another runtime.
- Add a portrait VoIP Dashboard capture from the official Companion app with
  illustrative call states. Refresh account/queue documentation and current
  option screenshots, while retaining labelled historical captures.

### Consistent transfer targets and administrative updates

- Transfer an enabled offline SIP account through the PBX, allowing its normal
  always/unavailable forwarding policy to run. Disabled and ambiguous targets
  remain rejected. Resolve built-in parking destinations through the configured
  parking parser before constructing REFER, including custom access codes.
- Settle an already-dispatched phone update when only its administrator
  credentials change. The existing worker tracks its active application task;
  an orphaned requesting state can be recovered by an explicit administrator
  retry without automatically repeating a command with an uncertain result.
- Enforce current account read/control permission on audio and video attachment,
  including reconnects. Access changes retire only the affected media owners,
  using the existing lease cleanup and keeping other participants connected.
- Report rejected ESPHome renames with the existing device Repair. Preserve the
  issue across unrelated directory refreshes and clear it after a successful
  correction or device removal.
- Reuse the display-control descriptors for refresh actions as well as widgets
  and callbacks. Expanded configuration and generated runtime code are unchanged.

### Call and provisioning lifecycle

- Route transfers to queues, ring groups and paging through the PBX listener,
  using the same destination resolution as ordinary calls. Preserve restrictions
  on delegated transfers and share the reduction of failed call attempts.
- Revoke existing account-state subscriptions when their user loses read access.
  Cards and popups retract the private call data, while unrelated subscriptions
  and calls keep running. Control-only changes preserve authorized observation.
- Resume deferred phone updates from the HA event loop. A single cancellable
  60-second check exists only while an unsent update waits for an idle phone,
  including calls on a line that this PBX does not manage.
- Track a provisioning command once it may have reached the phone. A call or
  configuration change after dispatch cannot silently replay that revision;
  an uncertain response is reported for an explicit administrator retry.
- Request Fanvil updates through its documented, authenticated `AutoP` command.
  Keep native identity and idle checks, and avoid relying on a GUI login session
  for configuration writes. Suppress automatic HTTP retries for this command,
  including the client's normal retry of a GET after a connection failure.
- Isolate conflicting ESPHome phone names and report the affected device through
  HA Repairs, allowing other phones and directory updates to continue.
- Surface supported diagnostic codes, including incompatible LDAP transport,
  on the provisioning sensor without exposing arbitrary exception details.
- End the camera fallback reader when its selected video track ends, releasing
  pending reads and browser resources through the existing sender cleanup.
- Require the native MasterVolume integration tests against a pinned Audio Stack
  checkout in CI. Share compatible on-device Switch controls at configuration
  generation time while retaining their existing owners and behavior.

### Browser camera frame sources

- Supply camera frames through a muted video element when the current browser
  context has no `MediaStreamTrackProcessor`. Preserve the existing encoder and
  media ownership paths. Thanks to [Cybul3000](https://github.com/n-IA-hane/esphome-intercom/pull/163)
  for the contribution and Safari, iOS and Firefox checks.
- Detect camera encoders that greatly exceed their requested bitrate and try
  the supported software configuration without changing the negotiated codec.
  Thanks to [Matt Sullivan](https://github.com/n-IA-hane/esphome-intercom/pull/158)
  for the contribution and Android tablet measurements.
- Keep fallback camera timestamps monotonic, preserve image proportions during
  rotation, and cancel pending playback when its sender is retired. Capture
  callbacks run only while the encoder is waiting for a frame.

### Account controls

- Update existing 11.x browser phones to shared SIP accounts in place, preserving their
  extensions, dashboards, devices, entity names, preferences and credentials.
  New records use native HA subentry identities; migration validates the full
  namespace and reports conflicting saved identities through Repairs.
- Validate account edits before saving and persist only the requested fields.
  Concurrent preference changes no longer restore stale extensions or groups.
  An account name retained by a terminating call cannot be recreated until its
  aliases are released, without leaving an unusable saved account behind.
- Preserve the account's no-answer policy and ringing deadline when SIP phones
  and HA clients share it, including forwarding and late browser answers.
  A busy SIP terminal no longer ends the whole queue offer while HA can answer;
  queue outcomes, missed responses and automatic pause follow the account result.
- Keep the preferred HA account out of unrelated trunk calls, so an outgoing
  call does not make another extension appear busy.
- Keep DND feature subscriptions synchronized when a phone addresses its
  account by extension instead of its SIP username.
- Accept opaque CSTA device references, including the terminal MAC sent by
  Fanvil DND controls. Keep authorization on the authenticated SIP account and
  addressed endpoint, with explicit foreign SIP references still rejected.
- Finish resolving the latest popup account after an older pending lookup,
  without requiring a page reload or a second selection.
- Share the initial account snapshot through the existing page subscription,
  removing duplicate startup requests. Read-only cards receive their control
  capability and do not probe microphones or automatically answer calls.
- Keep an unrelated trunk's last SIP failure out of another account's status.
  Reuse native device/entity lookup and removal, and update configured HA
  associations from configuration changes rather than rescanning on call events.

### Managed desk phones

- Adopt a discovered or manually entered physical phone in one native HA form,
  with an optional existing SIP account. Advanced properties, line assignments
  and key ordering have separate controls; account and physical-phone entries
  are labelled distinctly.
- Choose associated phone lines from the selected model's real capabilities.
  Reorder keys through their explicit physical positions, preserving unmanaged
  slots. Share the key-function contract between resolution and rendering,
  including the action that parks the current call without a BLF subscription.
- Prepare and request configuration application through the existing worker
  for qualified profiles with administrator credentials and an idle phone.
  Preparation, file delivery and an accepted application request remain
  separate observations. Unqualified models retain their manual application
  path. Idle systems do not poll phone configuration; the pending-only busy
  check is described above.
- Qualify automatic configuration application for Fanvil X3U Pro firmware
  2.12.20, including physical BLF key reordering without a manual provisioning
  command or reboot. Existing phones need the updated pinned catalog profile.
- Expose the application request status and safe error codes on the existing
  provisioning sensor, without treating an accepted request as device adoption.
- Label native HA configuration rows explicitly and show readable phone and
  PBX models while preserving customized account and device names.
- Preserve LDAP transport mode in provisioning and reject modes the selected
  model cannot configure. Reuse verified cached profiles without rewriting
  them and publish new cache files through unique atomic temporary files.
- Keep provisioning optional: editing an account while it is disabled does
  not download phone profiles. Redact administrative credentials and private
  provisioning tokens from diagnostic exports.

### On-device settings

- Show the microphone, AEC-reference and call-transmission gain controls that
  the selected profile actually provides. The display and Home Assistant use
  the same controls, including their fractional steps and hardware limits.
- Share supported audio controls and camera JPEG quality with the P4
  VoIP-only Options screen. Profiles without a JPEG camera do not present a
  camera encoding control.
- Keep display updates event-driven and avoid rewriting unchanged control
  values. On-device changes require rebuilding the corresponding firmware.

### Coordinated ESP firmware

- Correct DC-filter overflow, idle master-volume alias updates and packed
  PCM sample alignment in the coordinated Audio and VoIP components.
- Compact queued Runtime Controller updates and use fixed circular queues
  while preserving event order, reentrancy limits and feature gates.
  These device changes require rebuilding and uploading ESP firmware;
  updating the HA integration alone does not install them.

### Generic I2S microphone wiring

- Expose `audio_mic_channel: left/right` consistently in the generic single-bus,
  dual-bus and native-I2S microphone profiles. Preserve each profile's existing
  default and select the same input for Voice Assistant, wake word and VoIP.
  Thanks to [apaneiro](https://github.com/n-IA-hane/esphome-intercom/issues/162)
  for the report.

This release builds on stable `2026.11.0`.
Existing PBX functions, including parking, pickup, voicemail,
BLF and MWI, retain their normal owners and interfaces.

- Add optional global incoming-call popups for an existing HA browser phone,
  configured per browser or Companion app. X, Esc and Back minimize the same
  call; the small caller/timer bar reopens it. Restore that bar when an audio
  call resumes after parking or pickup. Companion uses its existing WebView.
- Integrate the VoIP Dashboard with shared extension status, contacts and the
  selected HA or ESP phone's controls. Keep actions visible in portrait layouts
  and when a video view hides its embedded toolbar. The compact card retains
  its SIP account, ESP mirror and phonebook modes.
- Keep a SIP account callable with an enabled popup association while the app
  or dashboard is closed, and retain browser media through dashboard changes.
  A native HA automation sends one Answer link, `/?voip_answer=1`; the frontend
  prepares media before answering. The call-ended trigger clears the same
  notification tag. Dismissing the notice does not send a call command.
- Restore the canonical shared directory and standard LDAP delivery from
  existing phone owners. Preserve SIP presence composition, authenticated
  subscription lifecycles and owned TCP notification retries. Recover managed
  ESP accounts through the existing private ESPHome API.
- Preserve negotiated directional audio, receive-packet capacity, per-Contact
  capabilities and bound RTP socket ownership through routing and media
  changes. Keep optional browser camera intent separate from receiving video,
  and recover decoding when a video client reconnects.
- Include the standard mono 16 kHz PCM, 20 ms alternative in both directions
  of WS3 Audio FULL, preserving its preferred HA formats. Qualify this offer
  against the resolved device profile, separately from calls translated by HA.
- Integrate the maintained S3 JPEG receive profile, preserve source aspect and
  receiver geometry, and align P4 camera frame rate with the selected profile.
  P4 display rotation is composed by the declared display owner. Add optional
  LVGL coordinate-tap diagnostics through the existing device action path.
- Keep coordinated preview component references and the browser, HA and media
  regression witnesses in CI. Document the explicit
  [preview firmware overrides](docs/DEPLOYMENT_GUIDE.md#development-preview-firmware).

Physical checks cover the exercised S3 and P4 profiles and call routes,
including P4 popup video and S3 audio parking/pickup. They do not establish
universal hardware, codec or acoustic qualification. Active-video endpoint
retargeting on ESP is outside this preview's added contract. See the
[qualification rules](docs/voip_test_matrix.md#incremental-recovery-from-2026110).

## 2026.11.0

> **VoIP Stack for Home Assistant does not require ESPHome or ESP devices.** You can use the integration with browser clients and standard SIP phones.
>
> **For ESP firmware builds only: ESPHome 2026.10.0 or newer is required.**
>
> Audio Stack, ESP VoIP Stack, Runtime Controller and the maintained device YAMLs now follow ESPHome 2026.10's audio interfaces. Upgrade your ESPHome builder before compiling this firmware; older builder versions are no longer supported.
>
> ESPHome 2026.10 includes substantial audio improvements and several of our accepted contributions. Thank you to the ESPHome team for your work, reviews and accepted PRs! <3

> **Recommended: update your ESP firmware too.** Rebuild and upload the current
> board YAML with the coordinated components for all device-side
> features and fixes. Updating the HA integration through HACS does not update
> the firmware running on an ESP.


Changes since stable 2026.10.1.

### ESP32-S3 camera video calls

- ESP32-S3 devices can transmit native ESPHome JPEG camera video during SIP
  calls, including devices without a display. Rendering the remote video on
  an S3 screen is not yet supported.
- ESP32-P4 retains bidirectional video, sending its camera stream and displaying
  the remote caller. Devices with a microphone and speaker retain bidirectional
  audio on both S3 and P4.
- Add generic FULL and standalone VoIP-only camera entrypoints, with board
  memory, microphone/amplifier pins and camera settings exposed at the top.
  The standalone profile uses VoIP Stack callbacks without Runtime Controller.
  Thanks to [jayfan0](https://github.com/n-IA-hane/esphome-voip-stack/pull/6) for
  the native camera contribution and S3 hardware checks.

### Round display settings and package startup

- Share a scrollable Options page with audio controls and an optional VoIP
  section. Spotpear and BOX V2 FULL displays navigate through Assist, Contacts,
  Keypad and Options vertically, stopping at each end and omitting unavailable pages.
- Update visible controls from entity notifications instead of periodic
  settings refreshes, and consume navigation gestures before they can become
  clicks on the previous screen. Ordinary button taps remain available.
- Preserve all startup automations when packages merge, restoring device
  initialization and Options-page registration.
- Allow a board-specific full-charge voltage reference for the BOX V2 battery
  percentage. Document the new package migration and separate FULL and
  standalone phone entrypoints in the breaking changes.
- Keep audio and video packet counters separate in the host diagnostic reader.

### SIP registration compatibility

- Accept ordinary Linphone registrations carrying `+sip.instance` without
  `reg-id`, including when the client advertises Outbound support. Preserve
  GRUU identity through the existing registration path. Thanks to
  [Charlyo](https://github.com/n-IA-hane/esphome-intercom/issues/141) for the
  report and proposed correction.

### Official ESPHome audio providers

- Maintained profiles use the official ESPHome audio, mixer, resampler,
  `speaker_source`, Voice Assistant, Micro Wake Word, microphone, speaker and
  OTA providers. Retire their local copies and the MIME, Sendspin-source and
  DSP-placement adapters; keep Audio Stack/AEC/AFE, VoIP and Runtime Controller
  in their existing owners. The P4 display adaptation and GMF vendor pin remain
  separate.
- Preserve board wiring, dual-microphone BSS/downmix choices, gain/reference
  calibration, PCM formats, UI, media sources and cleanup composition. Custom
  configurations must remove the retired external-provider names and their
  private scheduling/timeout options. Start from the current board YAML.
- Tie Audio Stack playback completion to the emitted DMA descriptor and
  generation. Advance software reference through partial frames and silence,
  preserve valid explicit DMA geometry, and separate AFE acquisition epochs.

### Maintenance and native component cleanup

- Restore camera startup on pre-v3 ESP32-P4 boards with the default ESPHome
  2026.10 SDK. A video-only build adaptation corrects esp_video's CSI/ISP
  format boundary for IDF 5.5.6 without changing the external camera source.
  Synchronize DMA-written pixels before optional framebuffer diagnostics.
  See [P4 hardware and media](docs/P4_HARDWARE_AND_MEDIA.md#esphome-202610-physical-check).

- Return the mixer runtime to upstream playback counters and stop/start handling,
  removing the extra contribution queue, output-callback mutex and metadata
  backpressure. Use the native ESPHome 2026.10 automation bindings.

- Stop playback resampler and mixer inputs before closing shared audio hardware
  during maintenance. Source completion and Stop now follow the official
  player. The shared maintenance script restores readiness after an interrupted
  update without a second media owner.

- Returning from Options through Contacts/Keypad now reveals the selected view
  on browser phones, ESP mirror cards and the transfer view. The call controls
  and layout remain the same.
- Remove the local speaker fork and its legacy player. Maintained profiles use
  the native ESPHome speaker base; the Spotpear phone-only ringtone now uses
  `speaker_source` too. Custom configurations need the
  [speaker migration](docs/BREAKING_CHANGES.md#development-firmware-retired-speaker-fork).
- Browser startup, media-device selection and FFmpeg regressions have explicit
  CI ownership. Test results are retained per suite, and missing/skipped
  mandatory checks cannot silently produce a successful validation gate.

### Firmware configuration migration

The maintained firmware now requires **ESPHome 2026.10.0 or newer**. Upgrade the
builder before rebuilding. The 2026.9 core compatibility branches are removed.
Sendspin moves to the native 0.9.3 protocol client; upgrade Music Assistant to
**2.10.7 or newer**, then open the speaker's **Setup** in Music Assistant.
Choose PIN pairing, press **Sendspin Confirm Pairing** in the device's HA
controls, and enter its temporary **Sendspin Pairing Code**. Existing server
pairings survive a normal reboot. See the [pairing guide](packages/README.md#pair-sendspin-with-music-assistant).


**When adopting the reorganized firmware packages, start from the updated YAML
for your exact board and bring over your settings.** Each profile now includes
one device package and a `firmware_features` list. Selecting voice, calls, music,
Sendspin, timers or supported presentation also selects their matching controls
and callbacks, so removing a feature no longer requires chasing its fragments
across several files.

Keep your device name, secrets, network/authentication settings, custom pins and
wanted behavior. Do not paste the old FULL preset or whole player/mixer blocks
over the new device package. Legacy leaf includes remain for custom builds, but
mixing both complete compositions can duplicate components and callbacks.
Follow the [migration checklist](docs/BREAKING_CHANGES.md#development-firmware-new-device-packages)
and the [simple-to-advanced examples](packages/README.md#work-through-a-full-profile).

This applies when rebuilding ESP firmware with the coordinated package update;
a HACS update alone does not replace a device's firmware. Use the matching `dev` package and component sources for this preview. Generic
Full Lite keeps Sendspin out of its default 4 MB selection. Choose the hardware
and AFE/AEC/native profile separately from its application features.

### Coordinated audio and runtime refresh

- Integrate the validated GMF AI Audio 1.1.1 source, with ESP-SR 2.6.0 explicitly
  selected by Audio Stack. Retain immediate processed-PCM delivery and use the
  upstream feed/fetch stack placement and suspend/abort shutdown ordering.
- Use the libraries selected by official ESPHome 2026.10.0: esp-audio-libs
  4.0.1, micro-FLAC 0.3.0 and Sendspin 0.9.3 with its native pairing controls.
  Include the certificate bundle for HTTPS playback.
- Use native player Stop and EOF draining. Audio Stack rejects writes during
  its pending reset and honors the caller's wait budget while cleanup completes,
  preserving producer ownership of unaccepted PCM.
- Use one shared OTA entry/recovery script for the selected sources and display.
  Stop the speaker adapter before its hardware, cancel pending idle waits on
  recovery, and restore readiness after an interrupted update.
- Explain Runtime Controller decisions with progressive examples and optional
  debug reports of the activity that selected each policy. Preserve existing
  audio/SIP owners and the common resolver.
- Keep the 4 MB Full Lite default free of Sendspin. Validate its composed default
  while preserving voice, wake word, calls, music and announcement playback.

### PBX applications available by default

- Remove global parking and voicemail enable switches. Keep resource settings in
  separate reconfiguration panels; initial setup does not require a TTS provider.
- Preserve configured mailboxes and media through migration. Message deposits can
  use their greeting/tone without TTS; spoken menus require a configured voice.
- Protect existing routes from default feature-code collisions and report them in
  HA Repairs. Update parking settings without restarting SIP or ending calls.
- Release the shared card activity subscription when no cards or owned calls use
  it. Idle availability does not open an unused media archive or run hold audio.

### Call card presentation corrections

- Preserve the existing translucent bottom call bar and keypad layout. Show
  Park call as an icon alongside the existing controls, and reserve their
  measured width so they do not overlap the call duration.
- Close the dialing keypad when starting or answering a call without clearing
  the entered number. Opening it explicitly during a call still enables DTMF.
- Let the video-call keypad scroll within the available space above the bar,
  including mouse-wheel and touch scrolling, while the bar remains fixed.
  Observe keypad/control size changes as well as the card itself so opening
  the keypad recalculates its available height even when the card size is fixed.
- Disable Park during an active browser video call and report the audio-only
  parking limitation before checking audio handoff readiness. Audio-call parking
  remains available.
- Resolve the owner of an existing call explicitly when forwarding. A parked
  external caller no longer inherits the preferred browser phone as its owner,
  allowing that same phone to retrieve its parked call without a false
  self-forward error. The self-forward guard remains enabled.
- Tie video visibility to a frame rendered by the current receiver on the
  current canvas and to the current call identity. Previous-call frames and
  cumulative counters cannot expose an empty canvas after renegotiation or
  remounting the card. Negotiation alone does not display video.
- Add Chromium layout checks and real H.264 WebSocket decoding tests to CI.
  These validate browser presentation, not a particular remote PBX's media.

### Waveshare 1.85C-BOX V2 FULL AEC candidate

- Add a separate experimental FULL AEC profile after reports of poor wake-word
  recognition during playback on the FULL AFE profile. Standalone AEC processes
  one microphone and the hardware reference; MWW runs on core 0 and Audio Stack
  on core 1. Dual-microphone AFE speech enhancement is not part of this candidate.
- Retain the eight native-resolution animation poses and the existing UI,
  Assist, VoIP, HTTP playback and Sendspin configuration. ESPHome 2026.9.1 with
  ESP-IDF 5.5.5 compiled successfully: OTA image 7,527,328 bytes, 599,136 bytes
  of slot headroom, static DIRAM 170,383 bytes. Runtime responsiveness and
  barge-in remain untested; the maintained AFE profile is unchanged.

### ESP camera interoperability coverage

- Document the difference between a Home Assistant camera preview and SIP/RTP
  video. Extend JPEG receive-only offer tests with a UDP peer, hangup and redial.
  Community S3-originated video is confirmed; the reverse hardware direction
  still needs a retest with the HA integration version recorded.

### Home Assistant entity renaming

- Keep phone lookups and permission checks correct after an entity ID changes,
  using the Core 2026.11 rename callback while retaining compatibility with
  earlier supported versions. Remove the old ID from the endpoint index.
- Resolve the shared phonebook and call-event entities by registry identity,
  so renaming them does not break routing, automatic card discovery or access
  checks. ESPHome entities retain their existing device ownership.
- Addresses [#145](https://github.com/n-IA-hane/esphome-intercom/issues/145),
  reported with a detailed lifecycle analysis by Erik Montnemery.

### 🔧 Storage and configuration corrections

- Keep edited ringing-timeout fields visible until the updated phonebook state
  confirms the save. Label the outcome and destination separately as
  **After timeout**, **Mailbox** or **Forward to**.

- Keep the voicemail language default inside the supported menu languages,
  including providers whose own default language is outside that set.
- Release completed recording resources even when the final disk-usage scan
  fails. Keep saved messages accessible and reconcile the storage quota before
  accepting a new recording.
- Make **Enable mailbox** control the existence of one phone's mailbox.
  Disabling it deletes its messages, files, PIN and mailbox settings; enabling
  it again creates an empty mailbox. Other mailboxes and call recordings remain.
- Transfer RTP port-release ownership inside the existing relay splice and
  restore the original relays if reservation preparation fails.
- Bind outgoing Automation RTP before sending INVITE and hand the same socket
  to the media application after answer. This prevents another socket from
  taking the advertised port while the call is being established.
- Correct outdated single-trunk, PCM-only and REGISTER requirements in current
  guides. Add Python lint checks to CI and clarify fixture imports.

### Czech localization

- Add Czech integration strings and Assist commands contributed by
  [hruba202 in #140](https://github.com/n-IA-hane/esphome-intercom/pull/140).
  Adapt the strings to the named-trunk and PBX configuration, and use the shared
  localized response templates so Czech commands receive Czech responses.

### Configuration migration: named SIP trunks

Trunks are now added through the integration menu with **Add SIP trunk**, then
edited individually. The former enabled single-trunk configuration migrates
automatically. See [migration instructions](docs/BREAKING_CHANGES.md#pbx-development-branch-separate-sip-trunk-entries).

### ☎️ Phone defaults and multiple SIP lines

- Configure optional forwarding, busy/unavailable destinations and ringing
  timeouts per phone. Native HA automation actions can override a default for
  their own call; a notification-only automation does not interrupt routing.
- Retain the original caller when another destination is tried, including SIP
  phones, browser phones and no-answer routes to voicemail. Final SIP answers
  win over no-answer timers while audio is being prepared.
- Add independent named trunks. Choose a line per call or phone, with a global
  default. ESP action overrides use a correlated native API request rather than
  changing the phone's preference or affecting its next unrelated call.

### 📬 Voicemail

- Enable a mailbox per phone, choose a HA TTS voice for its telephone menus, and
  access it using the same SIP call and DTMF commands from a handset or browser client.
- Publish standard message-waiting notifications. The card shows messages and
  uses the shared voicemail menu for listening and deletion.
- Expose the original recordings through HA Media and native actions. Optional
  transcription and delivery belong in HA automations. Removing a phone also
  removes its mailbox and associated recordings.

### 🔀 Transfer, parking and pickup

- Support SIP consultation and attended transfer with REFER/Replaces while
  retaining ownership of each participating call and cleaning up losing legs.
- Park an audio call in a numbered slot, retrieve it from another phone, or
  return it after a configured timeout. Optional hold audio uses HA Media.
- Pick up an individual ringing phone with `pickup.<phone>` or `*8<extension>`.
  The caller keeps its original call, and a simultaneous accepted answer wins.
- Publish dialog subscriptions for SIP busy-lamp indications on phones and slots.

### 🎙️ Optional conversation recording

- Start and stop recording through HA actions or an optional card control.
  Capture follows the existing media owner and stores one mixed WAV in Media.
- Bound disk queues and storage use. A recording failure stops recording while
  the ordinary conversation continues; transfers finish the previous recording.

### 📚 Guides and qualification

- Add phone routing, voicemail, parking/pickup and recording guides, keeping
  Home Assistant calling first and ESP hardware optional in the overview.
- Generate a searchable documentation site from the same maintained Markdown.
- Exercise real SIP/RTP and decoded audio with baresip, and browser calls with
  Chromium. CI builds the pinned peer and required modules independently.


### Android audio and call-state corrections

- Prepare capture before playback so Android chooses communication output and
  does not mute the initial IVR greeting during its route change. Reuse prepared
  audio resources and load processors before dialing.
- Retain the negotiated audio contract during video changes and wake video NAT
  maintenance when a new media description is committed.
- Preserve the backend's complete call identity when the Call action returns its
  acknowledgement. Report duplicate numeric extensions through HA Repairs.
- Close shared TCP dialog owners and their transports in the correct order.

### ESP firmware with a conventional PBX

- Document static ESP extensions without REGISTER for Asterisk and FreeSWITCH,
  calls from normal SIP phones, a reproducible baresip example and Asterisk
  16 kHz microphone / 48 kHz receive settings. The ESP component's standard SDP
  receive mapping and PCM handling were validated with Asterisk and Spotpear.
  FreeSWITCH configuration is source-checked, not hardware-qualified.

### Voice PE call controls

- The experimental Voice PE center button now ends an active call or cancels
  an outgoing call, while retaining answer-on-press and idle Assist gestures.
  Call-control press/release events do not reach the stock Assist click handler.
- Calls pause wake word and stop an active Assist interaction. At idle, wake word
  resumes only if it was previously running and HA is connected. Gain and the
  official audio pipeline are unchanged. Ringtone ownership and low-volume
  hardware diagnosis remain open in #97.


### Simpler outgoing announcements

- Call, Speak to the caller, Play audio and Hang up can now run sequentially
  without `response_variable`, `call_id` or `expected_generation`. Actions select
  the outgoing Automation call belonging to their own HA execution. Concurrent
  executions stay separate; several live calls in one execution require an
  explicit selection. A selectorless Hang up no longer falls back to a preferred
  phone when the execution has no call.

### Recorded audio in Automation calls

- Add `voip_stack.play_media` for [#138](https://github.com/n-IA-hane/esphome-intercom/issues/138).
  Select a file with Home Assistant's Media picker or provide an HTTP(S) audio
  URL. HA sends the recording through the existing VoIP call, without a browser.
  Combine Call, Play audio and Hang up for recorded reminders, notifications or
  sound effects. Playback waits for transmission to complete before the next
  action and shares the TTS call ownership, timeout and cancellation handling.


Changes since stable **2026.10.1**.

- Add opt-in native HA response templates for VoIP voice commands, preserving
  existing custom sentences. English, Italian and German examples include
  resolved contact names and localized errors. Based on
  [#137](https://github.com/n-IA-hane/esphome-intercom/pull/137).
- Reconcile every mixer source when forced shared-output stop discards accepted
  audio, and wait for the mixer writer to exit before stopping that output.
  Together with the Audio Stack pending-reset admission fix, this addresses two
  reproduced playback-stall paths from the investigation of
  [#129](https://github.com/n-IA-hane/esphome-intercom/issues/129). Three targeted
  Spotpear cycles passed; long-uptime validation remains open.


- Add an explicit Dahua symmetric-audio mode: after validated incoming audio,
  transmit with the same codec only when negotiated in that direction. Keep
  browser/application PCM stable, use the answer's TX payload mapping and
  preserve DTMF across changes. RTP clock changes use a new source identity.
  This provides a targeted hardware test for the remaining one-way audio in
  [#115](https://github.com/n-IA-hane/esphome-intercom/issues/115), without
  changing the default policy for other devices.

- Expose Dahua compatibility and audio-offer choices in contact creation,
  editing and `add_contact`. Static Dahua contacts use common 20 ms audio and
  the existing receive-only H.264 profile without pretending to be registered.
  An explicitly profiled destination retains that behavior through a trunk;
  ordinary trunk destinations remain unchanged. Includes a controlled PCM-offer
  comparison for the remaining transmit-audio report in
  [#115](https://github.com/n-IA-hane/esphome-intercom/issues/115). Physical
  confirmation remains pending; no blanket transmit-audio fix is claimed.

- Let ordinary HA automations originate backend audio calls from an Automation
  contact, wait for answer, speak through the existing TTS action and hang up
  using an execution-bound call reference. No browser or physical source phone
  is required. Includes a weekday wake-up example for
  [#136](https://github.com/n-IA-hane/esphome-intercom/issues/136).
- Resolve SIP transfers to local Automation contacts through HA's reachable
  listener and the contact's extension, rather than the remote phone's host.
  Explicit SIP/SIPS targets retain their existing behavior.

- Fix negotiated receive audio being restricted to the preferred transmit codec
  when a SIP answer accepts multiple codecs. Keep the receive payload mappings
  from the local offer, decode accepted alternatives into the existing PCM
  contract, and preserve compatible RTP passthrough. Covers Dahua PCM/16000
  received while HA transmits PCMU, reported in
  [#115](https://github.com/n-IA-hane/esphome-intercom/issues/115). Re-INVITE
  updates preserve a bounded transition window and reject conflicting payload
  reassignment before committing media. No ESP firmware update is required.

- Add **Set external call access** (`voip_stack.set_external_call_access`) to
  persistently allow or block new trunk calls per phone. All phones are allowed
  by default. Restrictions follow stable identity and apply to HA routing,
  forwards and transfers. Incoming/internal and established calls continue.
  Requested in [#119](https://github.com/n-IA-hane/esphome-intercom/issues/119).

- Add **Wait without answering** (`voip_stack.wait_unanswered`) for Automation
  contacts. Keep SIP ringing without accepting the call or starting media,
  then continue the automation or end unanswered at its completion. Caller
  cancellation stops the wait. Includes a provider no-answer routing recipe
  for [#117](https://github.com/n-IA-hane/esphome-intercom/issues/117).

- Add an experimental ESP32-S3-BOX-3 Full AFE profile using both ES7210
  microphones through standard I2S and a software echo reference. Reuses the
  existing dual-mic backend and includes per-slot level diagnostics. Firmware
  compilation passed; physical qualification is pending in
  [#116](https://github.com/n-IA-hane/esphome-intercom/issues/116).

- Fix outgoing browser calls to recognized Dahua SIP peers with the local
  camera off: offer receive-only H.264 mode 0 when SIP video is enabled, so a
  VTO response with video and no H.264 format parameters can establish audio
  and incoming video. Camera capture, other peer offers and strict SDP media
  ordering remain unchanged. Covers the reported negotiation in
  [#115](https://github.com/n-IA-hane/esphome-intercom/issues/115); physical
  device confirmation is still pending.
- Archive the experimental native Companion calling and dashboard-menu
  composer. Remove their runtime/API/UI code and migrate away their virtual
  phone subentries. Official mobile_app registrations and ordinary browser,
  SIP and ESPHome phones are preserved. Historical source and design notes
  remain on the dedicated archive branch.

## 2026.10.1

Changes since stable **2026.10.0**.

### Home Assistant backend and dashboard card

- Fix phonebook delivery to remote ESPHome devices. A remote test exposed an
  unnecessary lookup using the ESP's advertised IP address, which could differ
  from the address configured in HA. Delivery now uses the resolved ESPHome
  service identity and the existing API connection. This requires an integration
  update and HA restart, with no ESP firmware update.
- Keep audio calls established when a SIP peer answers a one-way video offer
  with the same one-way direction. The effective video direction is bounded by
  both peers, becoming inactive when neither can supply the requested stream;
  a later video change can restore it on the same call.
- Retry the original UDP route when a size-triggered TCP connection attempt is
  explicitly rejected before sending the INVITE. This allows large offers to
  reach UDP-only peers without overriding explicit TCP/TLS configuration.
- Add Call-ID, transport, destination, elapsed time and OS error details to
  outbound connection diagnostics, including failures absent from SIP captures.
- Fix direct inbound trunk routing: resolve the called phonebook destination
  before using the fallback, and preserve the original called number for routing
  automations. An Assist/group fallback no longer bypasses the automation window.
- Add a **Register the trunk** choice. Static trunks can place and receive calls
  without REGISTER, using an explicit list of permitted incoming SIP source IPs
  or CIDR networks. Credentials are optional in this mode; INVITE digest remains
  available when required by the peer.
- Show source-IP settings only for static trunks and registration expiry only
  for registered trunks. Diagnostics distinguish registration from route availability.
- Let circular call buttons grow to fit longer translated labels while preserving
  their shape and placement.

Static-trunk qualification covers real baresip calls over UDP and TCP, measured
bidirectional audio, termination from both sides, repeated calls, SIP captures
without REGISTER, and rejection of an untrusted source attempting external routing.
Tests against the requesting user's gateway and carrier-specific deployments are
still requested. Setup: [SIP trunk guide](docs/SIP_TRUNK.md#static-trunk-without-register).

### ESPHome configuration

#### Experimental FULL support: Waveshare 1.85C-BOX V2

Add a FULL profile for **Waveshare ESP32-S3-Touch-LCD-1.85C-BOX V2
(SKU 30684)**, combining dual-microphone AFE/AEC, micro wake word, Home Assistant
Voice Assistant, bidirectional VoIP, HTTP media, Sendspin and the circular
360x360 touch interface with animated avatar, contacts and dialpad.

It was a tough one, but the S3 BOX FULL is finally in testing!

Getting the complete workload running together required a temporary micro wake
word fork with explicit CPU core affinity. We plan to propose that option to
ESPHome; no upstream PR for it has been submitted yet. The profile separates
wake word inference from dual-microphone AFE processing and places audio tasks
deliberately across the two cores.

Audio work also uncovered processed samples waiting inside GMF for another input
iteration. The updated Audio Stack receives them directly from the existing AFE
fetch task. This path adds no task or audio buffer. Profiling then guided placement
of selected FFT and dot-product functions in internal instruction RAM, at a measured
cost of 1,556 internal bytes. QIO flash access and cache settings complete this
board's configuration. CPU scheduling and memory placement were measured with the
full workload rather than dropping microphones or other features to make it fit.

**Display performance:** animations can look uneven and show tearing, as also
observed with the supplied factory firmware. This is a rendering performance
limitation of this board with the FULL profile, rather than an outstanding bug
scheduled for correction. The complete profile remains experimental.

Hardware testing covered calls in both directions with the WS3 Audio, music
playing during calls, AEC switching during a call, and Assist/call transitions.
Support starts as experimental while broader everyday-use feedback is collected.
This profile targets the Waveshare V2 hardware specifically; the V1 and
Espressif ESP32-S3-BOX-3 require different configurations.

[FULL YAML](yamls/full-experience/single-bus/waveshare-s3-touch-lcd-1.85c-box-v2-full-afe.yaml)

| Avatar and status display | Touch dialpad |
| --- | --- |
| ![Animated-avatar screen on the Waveshare 1.85C-BOX V2](docs/images/waveshare-185c-box-v2/avatar.jpg) | ![VoIP touch dialpad on the Waveshare 1.85C-BOX V2](docs/images/waveshare-185c-box-v2/dialpad.jpg) |

![V2 model label identifying the supported Waveshare hardware](docs/images/waveshare-185c-box-v2/model-label.jpg)

#### Other ESPHome changes

- Backport [ESPHome's mixer restart fix](https://github.com/esphome/esphome/pull/19368): a start request received while
  the previous worker is stopping survives cleanup. No new worker or buffer is added.
- Playback queue-full errors now include queue and source/speaker state snapshots
  to help investigate persistent audio stalls. Long-uptime validation for #129
  remains in progress; updating HACS alone does not update an ESP firmware.

Use existing Audio Stack actions and conditions without fixed IDs. Headless
profiles also use automatic VoIP and runtime-observer binding. Replace simple
VoIP state lambdas with component conditions, preserving active-versus-idle
semantics. Display rendering keeps explicit IDs where it reads phone data.

## 2026.10.0: build call flows with Home Assistant automations

Changes since stable **2026.9.2**.

### Home Assistant backend and dashboard card

- **Greetings in the browser phone:** the card now signals when audio playback
  is ready, allowing an automation greeting to wait for the browser before starting.
- **Audio recovery in the card:** after a brief shortage of incoming audio, playback
  can resume with the samples needed for recovery instead of waiting for the full
  initial buffering target again. This reduces unnecessarily long recovery pauses.
- **External calls from registered SIP phones:** phones registered to HA and
  calls forwarded by automations now reuse the trunk's established signaling
  connection, extending the behavior previously used by the dashboard phone.
- **Duplicate contact names:** conflicting phonebook names now produce an error
  and a persistent HA notification. The message makes the naming problem visible
  instead of leaving users to diagnose an ambiguous call destination.
- **Calling Assist:** the advanced call-details option now controls whether an
  opening message containing caller information is sent to the assistant.
  Disable it to start listening without that introduction. The HA configuration
  also accepts longer extensions.
- **Adding or changing video during a call:** fixes address frozen or missing
  P4 video when a SIP peer enables video after answering, switches its source
  or changes camera direction. Turning off **Send video** stops the local camera
  transmission while allowing incoming video to continue.

### Automations as dialplan

You can now decide what happens to a call using Home Assistant's automation
editor: play a greeting, ask the caller to press a key, ring a selected phone,
forward to Assist or choose another destination when nobody answers.

Create an **Automation contact**, such as `Welcome`, with an optional extension.
Calling that contact starts your automation without creating another phone device.

- Choose VoIP call triggers, conditions and actions directly in the editor.
  Filter a trigger by destination, caller or call origin, instead of writing a
  generic event trigger followed by extra filtering conditions.
- Use **Speak to the caller** to choose a TTS provider and enter a message.
  Playback completes before the next action runs, so you can forward immediately
  after the greeting without adding an arbitrary delay.
- Forward by contact name or extension. Actions started by a native call trigger
  keep their association with that call across delays and scripts the automation
  waits for;
  you do not need to copy a changing Call-ID into the automation.
- Build an IVR, a spoken menu where the caller presses a DTMF key to choose a
  destination. Configure the choices, waiting time and what happens when no
  valid key is entered.
- Handle unanswered calls with another destination, a greeting or Assist.

These rules override phonebook routing for the calls they handle. The
[illustrated automation cookbook](https://github.com/n-IA-hane/esphome-intercom/blob/main/docs/AUTOMATION_DIALPLAN.md)
walks through the editor and provides examples for greetings, opening hours,
keypad menus, transfers and door controls.

![Filter incoming calls by destination in the Home Assistant automation editor](https://raw.githubusercontent.com/n-IA-hane/esphome-intercom/main/docs/images/automation-call-filter.png)

### Update Home Assistant

Requires **Home Assistant 2026.7.0 or newer**.

HA and ESP firmware do not need matching version numbers for this release.
Updating the HACS integration does not itself require reflashing your ESPs.

Update VoIP Stack through HACS, restart Home Assistant, then reload the dashboard
or clear the Companion app's frontend cache so the updated card is loaded.

When replacing an old event-based automation with a native VoIP trigger,
disable the old rule to avoid handling the same call twice. Follow the
[cookbook migration steps](https://github.com/n-IA-hane/esphome-intercom/blob/main/docs/AUTOMATION_DIALPLAN.md#move-existing-automations-gradually).

### ESP firmware: Generic validation and device improvements

- **Simpler YAML examples:** redundant `esp_audio_stack_id` and `voip_stack_id`
  references are omitted. Each component supports one instance per ESP, and its
  child platforms already resolve that instance automatically.
- **Simpler phone setup:** HA discovery, phonebook reception and call controls
  are built into the ESP VoIP component. Separate VoIP HA packages are retired;
  see the migration steps below.
- **P4 display:** received JPEG video uses more of the screen. The call screen
  shows **Direct** or **HA transcoding** below the call heading, and a subsequent
  audio-only call no longer inherits the video screen.
- **Generic S3 audio:** testing exposed CPU contention between microphone/AEC
  processing and VoIP work. Generic VoIP-only and single-bus Full/Full Lite
  profiles put capture and echo cancellation on core 1, separate from VoIP
  tasks on core 0. VoIP-only profiles also reduce the AEC filter length from 8 to 4. This addresses microphone
  audio falling behind and being discarded during bidirectional calls.
- **New Generic Full Lite for ESP32-S3 boards with 4 MB of flash:** leaving
  Sendspin out makes room for a voice and intercom profile that includes Voice
  Assistant, wake word, AEC, VoIP, TTS, HTTP music and timers. The single-bus Lite
  YAML disables Sendspin and uses compiler size optimization to fit the standard
  4 MB OTA layout. **PSRAM is still required.** The profile is experimental, with
  limited room for extra features; the full 8 MB profile includes Sendspin.
- **Voice and playback:** replies can finish correctly while music remains
  paused. Interrupted announcements report completion, and playback shutdown
  handles unrelated task notifications correctly.
- **Modular runtime packages:** voice controls, call buttons, media, Sendspin,
  timers and presentation can be selected separately. The updated controller
  excludes unused observer, LED and VoIP support, including their optional
  stored state.
- **Easier troubleshooting:** shared controls add Audio and VoIP diagnostic
  buttons for collecting the current device state without enabling packet tracing.
- **Upstream components:** maintained YAMLs now use ESPHome's SPI and HTTP audio
  components, and P4 profiles obtain the camera component from Psix-anp's repository.
- **Experimental Voice PE profile:** updated VoIP packet timing and center-button
  handling for answering incoming calls.

The Generic single-bus reference board was retested with VoIP-only, Full AEC
and Full Lite configurations. The checks included real calls, calls with music
playing, announcements over paused music, HA card audio capture and calls between
the Generic Lite and Waveshare S3 in both directions. The assistant's announcement
completion was also checked through HA, including its return to idle.

The Generic single-bus Full and Lite examples now set Wi-Fi transmit power to
15 dB and document how to adjust it or restore the ESP-IDF default. See the
[deployment guide](https://github.com/n-IA-hane/esphome-intercom/blob/main/docs/DEPLOYMENT_GUIDE.md#generic-s3-full-and-full-lite).

### Update ESP firmware

**We recommend rebuilding your ESP firmware from an updated maintained YAML,**
especially on Generic S3 devices, to receive the scheduling fixes and revised
package setup. This recommendation is separate from updating HA.

Use **ESPHome 2026.9.0 or newer**. The updated firmware packages use ESP VoIP
Stack **2026.10.0**, Runtime Controller **2026.10.0** and Audio Stack **2026.10.1**.
When adopting these packages, update their component sources together.

Start from an updated
[maintained YAML](https://github.com/n-IA-hane/esphome-intercom/tree/main/yamls)
and reapply your board settings and customizations.

**Alternatively, update your existing YAML:**

- Comment out or remove package entries for `voip/ha_phone.yaml`,
  `voip/ha_integration.yaml`, `voip/ha_actions.yaml`, `voip/ha_api.yaml` and
  `voip/phonebook_subscribe.yaml`. Leaving them enabled fails validation.
- In full profiles, replace `voip/ha_api_runtime.yaml` with
  `runtime/ha_connectivity.yaml`. Add `diagnostics/runtime.yaml` separately if
  you want its diagnostic API actions.
- Add `custom_services: true` to the existing `api:` block. Keep `voip_stack:`
  and your hardware, audio, display and ringtone packages.
- Remove `spi` and `audio_http` from external-component lists that point to
  this repository. Read the migration instructions for the replacement settings.

[Complete breaking changes](https://github.com/n-IA-hane/esphome-intercom/blob/main/docs/BREAKING_CHANGES.md)
| [ESP phone migration](https://github.com/n-IA-hane/esphome-intercom/blob/main/docs/ESP_ENTITY_SURFACE.md)
| [Modular package guide](https://github.com/n-IA-hane/esphome-intercom/blob/main/packages/README.md)

### Diagnostics and useful bug reports

Collect the information for the part of the system that is failing. **If you
use only VoIP Stack on HA, a browser card or SIP equipment without an ESP, skip
the ESP instructions below.** No ESP firmware or Audio Stack is required to
report an HA problem.

For HA issues, attach the integration diagnostics and HA logs. For a card issue,
also include the browser or Companion app version and any relevant console
errors. Use the built-in SIP capture when the failing call's SIP signaling
passes through HA.

1. Describe how to reproduce the fault, what you expected and what happened.
   Include HA and integration versions, caller, destination and SIP transport.
   For ESP-related faults, also include ESPHome/component versions, the exact
   board and relevant firmware YAML with credentials removed.
2. Download the VoIP Stack integration diagnostics from HA and include the HA
   logs around the failure. For an ESP, include its boot log and complete
   **VoIP Diagnostics** output during the fault and after hangup. Include
   **Audio Diagnostics** too if the device uses Audio Stack.
3. For call setup, hangup or video negotiation problems handled by HA, start
   this capture in **Developer Tools > Actions** before reproducing the issue:

```yaml
action: voip_stack.capture_sip
data:
  operation: start
  duration: 120
```

After the test, run the action with `operation: stop`. Download the PCAP using
`download_url` from the response and attach the file, not the temporary link.
This captures SIP signaling handled by HA, not RTP audio/video or direct
ESP-to-ESP signaling. The
[diagnostic guide](https://github.com/n-IA-hane/esphome-intercom/blob/main/docs/troubleshooting.md)
explains the limits and additional information to collect.

**Only if the problem involves an ESP device, run its diagnostic dumps:**

Open the device's ESPHome logs with `logger` at INFO or a more verbose level.
While the problem is present, press **VoIP Diagnostics** and, if the firmware
uses Audio Stack, **Audio Diagnostics**. Repeat after hangup and attach the
complete output from `BEGIN v=1` through `END v=1` for each component, plus the
boot log.

In Home Assistant, these are device buttons. You can press them on the device
page, or open **Developer Tools > Actions**, select **Button: Press**
(`button.press`) and choose the diagnostic button entities for that ESP.
The output appears in the **ESPHome device logs**, not in the HA action response.

Updated maintained profiles already include the applicable buttons. If they are
missing from a custom YAML, add the relevant definitions below, then rebuild and
upload with the updated components:

```yaml
button:
  - platform: template
    name: VoIP Diagnostics
    entity_category: diagnostic
    on_press:
      - voip_stack.dump_diagnostics:
          id: phone

  - platform: template
    name: Audio Diagnostics
    entity_category: diagnostic
    on_press:
      - esp_audio_stack.dump_diagnostics:
          id: audio_stack
```

Replace `phone` and `audio_stack` with your actual component IDs. Omit the Audio
Diagnostics button if the device does not use Audio Stack. Do not add duplicate
buttons when your packages already provide them. The two `dump_diagnostics`
entries are **ESPHome firmware actions**, not HA services to paste directly into
HA's Actions editor. These dumps do not require verbose audio tracing.

**Example report, replace the details with your own:**

```text
Title: ESP receives audio but the browser caller hears silence

Versions: [HA], [VoIP Stack HA], [ESPHome], [ESP VoIP Stack], [Audio Stack if used]
Hardware: [exact ESP board, microphone, speaker and codec]
Call path: HA browser card -> Generic S3, through HA, SIP UDP
Steps: call the ESP, answer, speak into each microphone, then hang up from HA
Expected: audio in both directions; both endpoints return to idle after hangup
Actual: the ESP plays browser audio, but the browser hears silence; hangup works
Frequency: reproduced in 3 consecutive calls after reboot
Test time and timezone: [when the call was made]
Attachments: sanitized YAML, HA diagnostics, HA/ESP logs,
             complete VoIP/Audio diagnostic blocks, SIP capture
```

Review attachments for passwords, tokens, authentication data and other private
information before sharing them.

If you ignore these instructions and open an "it does not work" issue without
reproduction details or supporting logs, I'll get pissed off like there's no
tomorrow and close it as incomplete.

Thanks to everyone who donated to support the project.

---

## 2026.9.2: more reliable calls, audio fixes and built-in SIP capture

This stable release brings together call reliability fixes, improved ESP audio support, P4 display improvements and built-in SIP troubleshooting. Existing working configurations remain supported.

### Home Assistant calls

- **Forwarding and connecting calls:** improved cleanup when a call ends or fails while its audio/video connection is being prepared. This helps prevent an interrupted call from leaving resources occupied for the next one.
- **Hangup compatibility:** added support for providers that request authentication when ending an established call. The Swisscom capture confirmed this missing authentication retry; final confirmation on the affected account is still pending.
- **Repeated controls:** pressing Hangup or Decline again after a call has ended no longer produces an incorrect ownership error.
- **Phone menus:** the in-call keypad lets you interact with an IVR, for example to enter an extension or choose a department. It does not create a spoken IVR inside Home Assistant.

### Capture SIP directly from HA, including HA OS

The new **VoIP Stack: Capture SIP signaling** action helps diagnose calls without installing tcpdump or using SSH.

In **Developer Tools > Actions**, start a capture before the test call:

```yaml
action: voip_stack.capture_sip
data:
  operation: start
  duration: 120
```

After reproducing the problem, run the same action with `operation: stop`. Its response contains a complete `download_url`: copy it into your browser to download `voip-stack-sip.pcap` for Wireshark or a support report. If the link expires, `operation: status` provides a fresh one while the capture is retained.

The capture records this integration's SIP signaling, not conversation audio or all network traffic. Authentication header values are hidden, but phone numbers and network addresses can remain. Review the file before sharing it publicly. Recording stops automatically at the time or size limit; data is held in RAM and deleted 15 minutes after stopping, or immediately with `operation: clear`.

### ESP audio, firmware and P4 display

**ESP-side changes require rebuilding and uploading firmware. A HACS update alone does not update an ESP.**

- **P4 volume:** full landscape and VoIP-only profiles no longer force Master Volume to 1% on every boot. The saved setting can now be restored normally.
- **P4 date and time:** the full landscape display abbreviates the date when space is limited, keeping the complete clock on one line.
- **Announcements:** HTTP playback profiles include MP3 and WAV alongside FLAC. WAV announcements served without a filename extension are recognized, including the `audio/vnd.wave` content type.
- **Early microphone startup:** capture requested before component setup no longer depends on a semaphore that has not yet been created.
- **Microphone-only calls:** calls no longer time out simply because the device transmits audio without receiving it. Microphone gain controls also work without requiring a dummy speaker configuration.
- **Speaker playback:** incoming call audio can restart a speaker that has become idle.
- **Firmware updates:** shared OTA handling supports the larger Full images. The I2S interrupt fix addresses a P4 failure during flash writes that could cause an update to roll back.
- **Audio negotiation:** two-way calls select a compatible format. Explicit directional negotiation retains separate transmit and receive rates; no automatic PCM/Opus fallback has been added.

### Optional dual-microphone features

Standard I2S can feed two microphone slots into the existing dual-microphone processing path. Optional I2S left/right slot-level sensors can support sound-direction automations. The microphone output presented to applications remains mono.

Dual-microphone AFE configurations honor the requested VAD setting and can use optional output gain normalization when the underlying pipeline does not apply AGC. These features are optional and do not enable themselves in existing profiles. Changing AGC can rebuild the processing pipeline and briefly interrupt audio.

### Retesting and updating

Provider and board-specific reports, including Swisscom and some experimental ESP configurations, remain under investigation. These remaining reports are not declared resolved by this release. Original ESP32/A1S support and native locked-screen mobile calling have not been added.

1. Open VoIP Stack in HACS, choose **Redownload**, and select **2026.9.2**.
2. Restart Home Assistant.
3. Reload the browser or Companion app to load the matching card.
4. For ESP fixes, rebuild and upload the current `main` profile/components for your device.

When reporting a retest, include the integration version, board/profile and call direction. Check audio in both directions, hangup from both ends and a second call. Remove passwords and keys from shared configuration or logs.

### Thanks to the community

Thanks to @jharris4 for the P4 I2S interrupt fix ([Audio Stack PR #12](https://github.com/n-IA-hane/esphome-audio-stack/pull/12)), @benklop for standard I2S dual-microphone support ([PR #11](https://github.com/n-IA-hane/esphome-audio-stack/pull/11)), and @jyoushiki for the VAD/AGC contribution ([PR #8](https://github.com/n-IA-hane/esphome-audio-stack/pull/8)). Their authorship is retained in the incorporated changes.

Thanks also to @rvdv01, @MakaronaiVLN, @TheEris, @catthetech, @Frohnert59, @DunklerPhoenix and everyone providing configurations, captures and retest results.


---

## 2026.9.1: use automated phone menus, clearer controls and smoother calls

This release adds a keypad you can use during calls, improves audio playback,
and makes the phone controls easier to use.

### Use automated menus and extensions during a call

You can now interact with **IVRs, the automated phone menus that ask you to
"press 1 for support" or "enter an extension"**, directly from the Home Assistant
phone card.

Call the service or switchboard, open the keypad, and press the requested
numbers. The card sends the keypad signals, also called DTMF tones, to the
other phone system. This lets you choose a department or enter an extension
without leaving the call, when the receiving system supports those signals.

Before a call, the keypad still lets you enter the number you want to dial.
During a call, it controls the menu at the other end. The Hangup button remains
available while the keypad is open.

<p align="center">
  <img src="https://raw.githubusercontent.com/n-IA-hane/esphome-intercom/v2026.9.1/docs/images/ha-softphone-in-call-keypad-2026-9-1.jpg" width="420" alt="Home Assistant phone keypad used during a call to select options in an automated phone menu"/>
</p>

### Easier controls on the Home Assistant card

- **Video calls:** open the keypad using the small icon beside Options. The two
  icons sit close together and no longer cover the call timer.
- **Incoming calls:** Answer and Decline appear even if you left the keypad or
  Options open during the previous call.
- **Send Camera:** the checkbox now reflects your selection correctly.
- **Turning video on later:** in calls between browser phones, you can enable
  the camera after starting with audio only, and the other person receives it.
- **Calling Assist:** fixed an issue that could stop the call while its audio
  was being set up.

### The same dialer on Spotpear Full and VoIP-only

Spotpear VoIP-only now has the same dialer layout as the Full profile, fitted
to its round screen. The delete key shows the correct icon. The clock and
status icons hide while the dialer is open, so they do not overlap the call
button, and return when you leave it.

This is the device's dialer for entering a destination. The in-call keypad for
interacting with automated menus described above is on the Home Assistant card.

### Smoother audio and more reliable call endings

Browser audio playback handles uneven delivery more smoothly, reducing
crackling and short gaps. Audio processing on ESP devices also preserves
samples that could previously be dropped, and stopping or restarting audio
is more reliable, including during firmware updates.

Cancelling a call before the other person answers now fully releases the
resources it was using. This prevents repeated unanswered calls from gradually
leaving fewer resources available for new calls.

Call controls also handle interrupted connections to Home Assistant more
reliably. Ending one call should not leave its screen or background work
interfering with the next call.

### Better compatibility with other SIP phones and switchboards

ESPHome phones now tell Home Assistant which audio formats they actually
support. Compatible devices can call each other directly. When two phones need
different audio formats, Home Assistant can convert the audio between them;
this conversion is called transcoding.

Connection and sign-in fixes improve compatibility with some door stations,
SIP phones and switchboards. Calls, forwarding and groups also handle SIP
addresses without an explicitly specified port correctly. These changes improve
interoperability, but do not mean every phone or provider has been tested.

### Opus on supported VoIP-only devices; PCM on Full profiles and P4

Opus and PCM are the two supported audio formats:

- **Spotpear and WS3 VoIP-only profiles use Opus by default.** These profiles
  focus on phone calls and have more resources available for audio compression.
- **Full profiles and P4 keep PCM.** This leaves resources available for features
  such as the voice assistant, wake word detection, music playback and video.

Each firmware uses the format selected in its configuration. If the other phone
cannot use that format, the call needs Home Assistant to convert the audio;
the ESP does not silently switch between Opus and PCM.

Use the maintained YAML for your device and profile so its component versions
and audio settings stay together. No manual change to a different speaker
component is required for these profiles.

### Starfleet: optional assistant theme

Give your assistant a Starfleet-inspired look, with an animated home screen
and matching listening, thinking, error and other assistant screens.

Choose it in your own configuration with `ai_avatar: starfleet`. It is entirely
optional: the maintained YAMLs keep their current default theme. A matching
ringtone is also available separately; choosing the avatar does not change
your ringtone automatically.

<p align="center">
  <img src="https://raw.githubusercontent.com/n-IA-hane/esphome-intercom/v2026.9.1/assets/images/assistant/starfleet/idle_00.png" width="240" alt="Optional Starfleet assistant theme"/>
</p>

See the [theme preview and instructions](https://github.com/n-IA-hane/esphome-intercom/blob/v2026.9.1/assets/images/assistant/starfleet/README.md).

### Other improvements

- Improved discovery of devices with larger audio/video configurations,
  including P4 profiles.
- Reduced blocking work during Home Assistant setup.
- Updated ESP component integration and memory use for the maintained profiles.
- A clearer warning when the Home Assistant integration and ESP component
  versions do not match.

### Compatibility notes

Compatibility can vary between Android phones and external switchboards.
Not every device or combination of simultaneous features has been tested.

JPEG and H.264 remain separate video profiles. Camera speed depends on the
resolution, device and other features running at the same time; a configured
frame rate is a maximum, not a guaranteed result.

On the **OnePlus Nord 5**, the current workaround is to use the display's
**60 Hz mode**. Higher refresh rates can still affect calls in the Companion
app and are not yet fully validated.

### Community credits

Thank you to **[@rvdv01](https://github.com/rvdv01)** for creating and sharing
the Starfleet assistant artwork and optional ringtone in
[discussion #110](https://github.com/n-IA-hane/esphome-intercom/discussions/110).
It is great to see the shared avatar format used for a community contribution!

### Updating

1. In HACS, open VoIP Stack and install the **2026.9.1** update.
2. Restart Home Assistant, then reload the browser or Companion app so it loads
   the updated card. Clear its cache if the old controls still appear.
3. For ESP firmware updates, use the maintained stable YAML for your
   device. The YAMLs reference the matching `@main` components.

Updating the Home Assistant integration does not flash your ESP devices.

If something goes wrong, include the device models, who called whom, whether
video was enabled, and what you expected to happen. If you attach logs, remove
passwords and other private information first.

For setup instructions and technical details, see the
[user guide](https://github.com/n-IA-hane/esphome-intercom/blob/v2026.9.1/docs/USER_GUIDE.md)
and [P4 configuration guide](https://github.com/n-IA-hane/esphome-intercom/blob/v2026.9.1/docs/P4_HARDWARE_AND_MEDIA.md).
