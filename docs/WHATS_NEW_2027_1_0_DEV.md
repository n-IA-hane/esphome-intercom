# VoIP Stack 2027.1.0-dev

<img src="images/voip-stack-office.png" width="100%" alt="The office doorbell rings while two callers ask for technical support">

## Contacts in the Home Assistant sidebar

VoIP Stack adds **Contacts** to the left sidebar for Home Assistant administrators.
On a phone, open the menu at the top left. The page is called **Contacts and extensions**.

Use **Add contact** for a person or business you call. Use **Import** for
an existing address book or **Sources** to keep a connected one in sync.
To give someone an extension, link their contact to a SIP account.
Choose **Set up a phone or service** to register a handset or configure a queue
in the VoIP Stack integration.

<img src="images/contacts-sidebar.png" width="100%" alt="Contacts selected in the Home Assistant sidebar, with people and numbers above extensions and services">

Look at **Courier**. The eye says **Everyone**, so anyone can find the
number in **Phonebook**. The star says **1 of 5** because only one of the
five accounts has it in **Favorites**. Select the star to see which one.

[Manage contacts and visibility](CONTACT_SOURCES.md) · [Organize Favorites](DIALING_CONTACTS.md#choose-which-contacts-get-shortcuts)

## Reach the ESP screen from your dashboard

This feature uses the ESPHome firmware and the VoIP Stack Card.
The phone on the other floor can stay there. In **ESP mirror**, enable
**Open in remote control mode** to see its screen and operate it from
Home Assistant. Drag to scroll, tap to open the phonebook or hold a
contact to choose which number to call.

<p align="center">
  <img src="images/phone-cards/esp-mirror-remote.gif" width="430" alt="A WS3 demo in ESP mirror with a swipe, a tap and a long press to choose between SIP and mobile">
</p>

*Recorded with the card in a test dashboard, WS3 captures and simulated
ESPHome screens with fictional contacts.*

**Live on** follows screen changes. **Live off** lets you refresh on
demand. A gesture requests an update either way. The card uses snapshots,
so expect a short delay. [Set up the display, touch actions and image helper](USER_GUIDE.md#control-the-esp-from-a-dashboard)
before enabling remote control.

Media players in the ESP contacts list now have a speaker icon.
Update both the integration and ESP firmware for the new icon.

## Raven is calling

The desk phone rings. You see Raven's photo and check who can take the call. Mina is free. Igor is already on the phone. The gate can wait.

<img src="images/phone-cards/raven-incoming-call.png" width="100%" alt="Incoming call from Raven on a SIP phone with four colleague status lights on the left and four shortcuts on the right, including Open gate (of hell)">

*AI-generated illustration of a SIP desk phone. Caller photos, key labels and live status indicators depend on the handset and its configuration.*

Choose a photo in [Contacts](LDAP_PHONES.md#contact-photos). On a supported desk phone, [follow the account's Favorites](PHONE_PROVISIONING.md#follow-an-accounts-favorites) to keep the keys in the same order as the card.

## One extension at the office and on the road

I can leave my desk, switch off Wi-Fi and take a call on the same extension. A colleague working from home can use a SIP desk phone, a SIP app or both. Answer on one phone and the others stop ringing.

<img src="images/lan-wan-pbx.svg" width="100%" alt="Remote SIP phones connect to VoIP Stack in Home Assistant. A local video door station can call a dashboard, an ESP32-P4 or an ESP32-S3 display.">

The video intercom stays on the LAN. An ESP32-P4 can receive H.264 or JPEG with the matching firmware. A compatible ESP32-S3 screen receives JPEG. If the intercom sends H.264 and the screen needs JPEG, enable [video transcoding](SIP_VIDEO.md#direct-media-and-conversion).

For private connections between sites, use a VPN. To register SIP phones directly over the internet, enable **SIP phones over the Internet** and [configure the public address and firewall](ACCOUNTS_AND_CLIENTS.md#sip-phones-over-the-internet). Direct SIP and RTP on this path are unencrypted. The Home Assistant dashboard has its own authenticated connection.

### When a phone keeps trying the wrong password

<img src="images/sip-authentication-source-blocked.png" width="430" alt="The Home Assistant Notifications panel shows an example six-hour block for 203.0.113.42">

This example uses a six-hour block. The default is five minutes and you can change it with **Authentication block duration (seconds)**. A normal login never counts as an error. Every new attempt with a wrong password does. A block stops new sign-ins from that public IP, while the phones already registered from it keep working. If the same address goes back to guessing passwords, the next block lasts twice as long, up to 24 hours.

Check the source first. If it is your phone, correct its password. Under **VoIP Stack > Banned IPs**, an administrator can check the expiry time or choose **Unban**. Dismissing the notification leaves the block in place. Restarting Home Assistant preserves the deadline.

### Calls we tried at the office

| What happened | What we checked |
| --- | --- |
| Someone called the main number. | The call reached a queue and an operator answered on a desk phone. |
| A caller asked for a colleague. | We transferred the call directly. On a second call we spoke to the colleague before completing the transfer. |
| Nobody answered the queue. | An automation sent the call to voicemail. We checked that the message was recorded. |
| A desk phone dialed a mobile number. | The supported handset showed the name and photo from the shared directory while the mobile rang. |

## Hear what is happening before someone answers

When your call reaches a ringing phone, you hear ringback. If the provider
plays a message, the local tone stops so you can hear it. Busy and service
unavailable have separate short signals. A call being forwarded or queued
no longer makes the destination appear to ring.

The card and Dashboard use the country configured in Home Assistant.
[Choose a tone plan](USER_GUIDE.md#what-you-hear-when-you-call) for ESP phones
when rebuilding the firmware. Your incoming ringtone stays the same.

## Find a customer without filling the screen

Import your address book in **Contacts**. Leave **List the new contacts in everyone's phonebook** on to look people up on your phones. Turn it off for a list
that only administrators can browse. Both settings support caller ID.

<img src="images/contact-import-visibility.png" width="390" alt="The preview counts 888 new contacts that stay out of the favorites">

## One person with several numbers

Open **Phonebook** on the account card or Dashboard. If Alex has a desk
line and a mobile, tap Alex to choose between them. If you can only see the
desk line, one tap calls it. Each favorite still calls one specific number.

In **Contacts**, the picture and **Home Assistant person** now appear at the
top. Linked accounts share the same person. **Automatic** uses the person's
local photo, then the photo folder, then initials. Choose **Custom** to upload
a different directory photo.

Want your desk line to go offline when you leave while your mobile account
still rings? Enable **Make this account unavailable when away** under
**Account options** on the desk line. It uses the linked person's Home zone.
New calls follow the offline rule and current calls continue. The option
starts off. Each [receptionist](ASSIST_INTENTS.md#set-up-a-telephone-only-receptionist)
has separate controls for phone availability and physical presence.

## ESP phonebook and screen timeout

Take a contact with one SIP line and a mobile. Other accounts start with one
favorite with a busy lamp. Tap to call the line or hold to pick the mobile on
an ESP display or the VoIP Dashboard Card. Star the mobile to give it a button
of its own. [See how the phonebook handles several numbers](DIALING_CONTACTS.md#on-an-esp-phone).

The clock and status icons use a softer gray. Set how much to dim after
inactivity and when to turn the screen off. Both delays start at zero.
[Set the two screen timers](../packages/README.md#screen-dimming-and-timeout)
after updating your ESP firmware.

## Someone is at the door and you are scrolling

The Dashboard lists the whole house, so you are halfway down the page when the
front door rings. **Answer** and **Decline** follow you. Once you are talking,
Mute, Hold, Park and Transfer wait at the bottom of the screen.

<table>
  <tr>
    <td width="50%" valign="top"><img src="images/phone-cards/dashboard-incoming.jpg" width="100%" alt="An incoming call in the Dashboard on a phone, with Answer and Decline at the top"></td>
    <td width="50%" valign="top"><img src="images/phone-cards/dashboard-in-call.jpg" width="100%" alt="The same Dashboard during the call, with the call buttons at the bottom"></td>
  </tr>
</table>

The [call popup](../README.md#the-call-popup) shows the caller's photo over any
page. A video call fits a phone without covering its own buttons. Park a call
and the card tells you the slot.

Give Kitchen a stove and Open Gate a gate:
[choose an icon in Home Assistant](DIALING_CONTACTS.md#choose-an-icon) and every
card shows it.

## One list of favorites for every account

Each SIP account has one list. Its cards, ESP phones and desk phone keys show
it in the same order. A star adds a number, clearing it takes the number out.

You are adding an account for Reception. Open **Favorites** in the form: every
phone and service is already there. Drag Workshop to the top, remove what
Reception does not need and save once.

<img src="images/account-favorites.png" width="390" alt="The Favorites list of a new SIP account with handles to reorder, a pencil and a bin on every row">

Select a star in **Contacts** to see who has that number. **All accounts**
changes everyone at once. Contacts you import or sync wait for your star, so
900 customers never fill a screen.

<img src="images/contacts-overview.png" width="760" alt="Contacts with separate columns for who can find an entry and who has it in Favorites">

A desk phone follows the list too, on as many keys as it has. Want the gate on
that phone only? Add a key there. The account's favorites do not change.
Remove a favorite from the phone and it stays on your card.

<img src="images/phone-keys-favorites.png" width="390" alt="The keys of a desk phone list the favorites of Reception and one key marked This phone only">

Updating keeps the favorites and the order that every account had.
[Choose who starts with a star](CONTACT_SOURCES.md#who-starts-with-a-star) ·
[Set the keys of one phone](PHONE_PROVISIONING.md#change-the-keys-of-one-phone)

## A phone card the size of one row

In the SIP account card settings, turn on **Compact version**. While nobody is
calling, the card only shows your favorites. One tap calls.

<img src="images/phone-cards/compact-idle.png" width="390" alt="Compact card with four favorites, Raven with her photo, Kitchen, Workshop and Front door">

During a call, one row shows who it is and the buttons you can use.

<img src="images/phone-cards/compact-incoming.png" width="390" alt="Compact card with Raven calling, Answer and Decline">

[Show it only during a call, or start calls from your own buttons](USER_GUIDE.md#use-a-smaller-phone-card).

## Give your desk phone a voicemail key

`mailbox+201` plays messages for extension 201 after you enter its PIN from
another phone. `voicemail+201` lets you leave a new message without making
Alex's desk ring. Keep using `*97`, `*98` and `*60` or choose your own
keypad codes under **Reconfigure > Function codes**. The same page can add
star codes for queue login and pause. [See every function name](FEATURE_ADDRESSES.md)

<img src="images/feature-keypad-codes.png" width="400" alt="Function codes with the three voicemail codes and two optional queue prefixes">

Phone keys for a queue on 1002 now use `queuelogin+1002` and
`queuepause+1002`. Installed keys with a hyphen still work. See
[queue buttons and indicators](GROUPS_AND_QUEUES.md#sip-keys-and-blf).

## Choose where your calls go

Open **Options > Call routing** on the phone card and tap a rule. One
searchable list shows your SIP accounts, your own numbers, the phonebook and
voicemail. You can also type a number or a SIP address.

<img src="images/phone-cards/softphone-routing.png" width="340" alt="Four call rules on the phone card, each with its destination">

Each choice is saved at once. The cross removes the rule.
[Set up forwarding](PHONE_ROUTING.md)

### Say why a phone cannot call outside

The hallway phone can only call inside the house. Choose what it does with an
external number in **If an external call is not allowed**. An automation can
say so in words, or the call can go to a colleague.
[Set it up](AUTOMATION_DIALPLAN.md#explain-a-refused-external-call).

## Send missed calls to a mobile

Alex has one desk phone on **201**. In **Contacts**, add Alex or edit the
existing contact. Select **Use an existing SIP account** and choose **Office (201)**.

Starting from scratch? Choose **Create a new SIP account**, enter the number
people will dial and select **Review phone login**. Check the username and
password for the phone, then save. For an outside number with no phone
account, choose **Address book only**.

<img src="images/contacts-new-account.png" width="390" alt="Creating extension 201 from Alex's new contact">

### Forward a missed call

1. Under **Numbers**, enter the number and choose **Mobile**. Keep
   **Hide this number from Phonebook and exports** checked. VoIP Stack can
   still recognize Alex on incoming calls. Caller ID is unchanged.
2. Expand **SIP accounts**. Choose **Save and configure SIP account**
   beside Office, or **Configure SIP account** if nothing changed.
   Open **Incoming calls**.
   Choose Alex's **Mobile** under **If unavailable**. When the desk phone is
   offline, the caller goes straight to the mobile.
3. To try the desk first when it is online, set **If unanswered** to the
   same mobile. Turn off **Use system ringing time** and enter **20** seconds.
   Leave **Always** and **When busy or Do not disturb** at **No rule** for this example.

<img src="images/phone-mobile-routing.png" width="390" alt="Office sends unavailable and unanswered calls to the mobile with a 20 second ringing time">

Back in Contacts, the count beneath the mobile number tells you that two
rules use this number. Edit the existing number to keep those rules. If Alex also
has a Home extension, it can send missed calls to its own voicemail.

<img src="images/contacts-linked-accounts.png" width="390" alt="One hidden mobile number with two forwarding rules and two linked accounts">

Mobile forwarding uses an authorized outgoing line and may incur charges.
If the carrier's voicemail answers, the call stays there. Personal
forwarding applies to direct calls. Groups and queues choose their own
destinations when nobody answers.

A unique contact match takes priority over the name supplied by the
provider. The number remains available for redial. Anonymous calls stay
anonymous.

## Know which team the caller needs

If Alex selects Sales in a voice menu, a phone can show **Sales - Alex**.
If the call goes to Support, it can show **Support - Alex** instead. Choose
a sound for each team or a special ringtone for one caller. Follow the
[illustrated ringtone guide](DISTINCTIVE_RINGING.md) to set this up.

## Two lines from the same provider

When both lines use the same server and port, the provider may send
calls without a line identifier. For two registered UDP trunks, open
**Connection** on each. Keep the provider's **Remote SIP port**. Enter a
different **Local SIP port** on each line, for example 5070 and 5072.

<img src="images/trunk-local-sip-port.png" width="410" alt="The provider uses 5060. The Sales line receives calls on local port 5072.">

Leave the local port at **0** for automatic setup. [Test both lines](SIP_TRUNK.md#register-two-udp-lines-with-the-same-server)
to check that the provider and router deliver each call to the right port.

## One rule for a hundred incoming numbers

Suppose your provider sends numbers from `00990000` to `00990099`.
You want the last two digits to choose an extension, except that
`00990088` should always play your **Welcome** menu.

Open the receiving SIP trunk's **Incoming calls** settings. Under
**Direct dial number blocks**, select **Add**. Use public prefix
`009900`, **2** variable digits and extension prefix `4`. Save the row.

<img src="images/incoming-number-block.png" width="410" alt="Two public digits become the last two digits of an extension starting with 4">

Under **Exact incoming numbers**, add `00990088` and select **Welcome**.
Exact numbers take priority, even if extension 488 exists.

<img src="images/incoming-number-exact.png" width="410" alt="An exact number selects the Welcome menu">

Choose **Reception** for unassigned extensions, or leave the field empty
to reject those calls. Turn on **Review number rules** and submit.

<img src="images/incoming-number-rules.png" width="410" alt="Both rules and the destination for unassigned extensions on one SIP trunk">

In the preview, **03** reaches Sales at **403** and **18** reaches Support
at **418**. Nobody has to pick up a phone to check your arithmetic. Try a
number with **Preview again**, then select **Save rules** and submit.

<img src="images/incoming-number-preview.png" width="410" alt="The preview shows the exact exception and sample destinations before saving">

These rules apply to the selected line after prefix replacement. The
[incoming numbers guide](INBOUND_NUMBERS.md) explains how they interact
with existing Home Assistant automations.

## When the last operator goes home

I like hold music, especially if it's gore metal. Even I wouldn't make someone listen until Monday.

New SIP accounts start with **Voicemail** enabled. If the speech provider
and language configured in VoIP Stack are usable, **Transcribe new messages**
starts enabled too. Existing accounts keep their settings.

Create a SIP account called **SalesMail** on extension **3000**. Leave its
phones unassigned and choose a greeting and PIN. The mailbox folder appears
when the first recording starts. You can give each team its own extension.

New queues leave out operators who are signed out, paused, offline or on Do
Not Disturb. In the Sales queue, under **Fallback without operators**, choose
the Sales mailbox. A busy operator can finish a call while the next caller
waits. When the last operator signs out, the caller hears your greeting
after the configured **Wait without operators** interval.

- To leave a message immediately, dial `*603000`. To listen from another
  extension, dial `*98` and enter the mailbox extension and PIN.
- Add a backup team after a delay, announce the caller's position, or
  offer a key to leave the queue. Operators can hear a confirmation when
  they sign in, sign out, pause or resume.

### Tell callers where they stand

Expand **Hold audio** in the queue and add rows under **Caller messages and
operator confirmations**. Type a sentence for your text-to-speech voice or
choose a recording. `{position}` and `{queue}` fill in the details.

<img src="images/queue-caller-messages.png" width="390" alt="A welcome, the caller's position and a sign-in confirmation spoken by the selected voice">

[Configure queues](GROUPS_AND_QUEUES.md) · [Set up a department mailbox](VOICEMAIL.md)

## Let a calendar choose who is on call

Add one event per shift to a Home Assistant calendar and use the person's
phonebook name as the title. When nobody is signed in to the department
queue, an Automation contact reads the event and forwards the call to that
person. If their softphone is off, their own rule can send it to the mobile.

<img src="images/calendar-on-call.png" width="760" alt="One evening shift per day for Alex Green, Sam Rivera and Jordan Lee">

[Copy the complete example](AUTOMATION_DIALPLAN.md#send-department-calls-to-the-person-on-call)

## Let Home Assistant ask a question

Add **VoIP Stack: Ask a question** to an automation that handles a call.
Write the question and the possible answers. The person can speak or press
a key, and the next step of the automation knows which answer it was.

<img src="images/automation-ask-question.png" width="400" alt="Ask a question with two possible answers and a response variable">

It works on calls handled by an Automation contact and needs an Assist
pipeline with speech recognition and a voice.
[Follow the example](AUTOMATION_DIALPLAN.md#ask-for-a-spoken-or-keypad-confirmation)

## Send the message to a team inbox

Set up SMTP in Home Assistant once. In **Contacts**, open **Contact details**
for **SalesMail**. Enter the team address below the name, turn on **Send
recordings by email** and save. To include text, also enable **Transcribe
new messages**. The recording still arrives if transcription fails.

<img src="images/contacts-voicemail-email.png" width="390" alt="SalesMail sends a recording and transcript to the Sales inbox">

[How to change or remove a recipient](VOICEMAIL.md#receive-voicemail-by-email)

## One assistant for you and another for callers

You can now call your home assistant while a customer talks to Reception.
The two calls have separate audio and conversation histories.

Only need Reception? Create one voice assistant in Home Assistant. Already
have a home assistant? Keep it and add a second one. Both can share a voice
and AI model. Give Reception a separate conversation agent with telephone
controls only.

In **VoIP Stack > Add telephone assistant**, give each role its own number.
For example, dial **403** for your home assistant and **404** for Reception.
An internal number opens the selected Assist pipeline. Only receptionists
have a second page for call controls, approved destinations and call limits.
[Try a call to Sales before routing outside calls](ASSIST_INTENTS.md#do-i-need-two-voice-assistants).

With **Assist intents** enabled, you can say "Log me out of queue Sales",
ask whether Marco is free or leave him a voice message without ringing
his phone. "Enable fallback to my mobile" uses your linked mobile when
your extension is unavailable. You can still ask Assist to turn off the
lights in the same conversation. For native recognition,
[update your sentence file](ASSIST_INTENTS.md#install-or-update-your-sentences).

A receptionist can now transfer callers to a queue that uses an automation
when no one answers. [See how one queue handles customers and the doorbell](ASSIST_INTENTS.md#transfer-to-a-queue-with-an-automation).

## Set up a desk phone

Select **Open provisioning** after saving a desk phone or **Visit** on its
device page. When both links are available, you can copy either one without
editing the phone in Home Assistant. Set an HTTPS Internet URL in
**Settings > System > Network** for the private link. PnP and DHCP use the
shared phone address or Home Assistant's local address.

For a model that requests a MAC-based configuration file, the two links look like this.

| Setting | Provisioning URL |
| --- | --- |
| Local | `https://ha.lan/api/voip/001122334455.cfg` |
| Internet | `https://pbx.example.org/api/voip/<token>/001122334455.cfg` |

The private Internet URL also works on
the LAN if the phone can resolve the domain, validate its certificate and
reach the complete path. Check split DNS or NAT loopback if it only works
away from the office. A reverse proxy must preserve the path and forward
the original HTTPS scheme to Home Assistant as a trusted proxy. Exclude
these links from logs and caches. **Regenerate token** revokes the old
link immediately. Copy the new URL to the phone after rotating it.

Use the full address shown for your model. SIP registration and audio
need their own network connectivity. [Read the provisioning guide](PHONE_PROVISIONING.md#dhcp-and-manual-provisioning).

A separate integration can now add models to the existing provisioning
editor. The built-in catalog remains available. A profile describes what
to send to a phone. Check that the exact model and firmware apply it before
setting up the rest of the desks.

[Phone provisioning](PHONE_PROVISIONING.md)


## VoIP Stack now runs audio in a separate process

On a few servers I could hear tiny gaps in a conversation, even with the CPU almost idle. A spoken prompt would sometimes pause in the middle of a word. The phones were still sending audio on time. VoIP Stack shared Home Assistant's Python process, so a busy moment in Home Assistant could hold up the next packet.

**The audio engine now starts with VoIP Stack and keeps its own clock.** Home Assistant still decides who rings. The engine moves the voice between phones, plays announcements and mixes conferences. There's nothing extra to install.

I kept Home Assistant busy for about 630 ms on the same Home Assistant OS test machine before and after the change. Here's the longest gap between audio packets at the receiving phone in each test.

| What the phone received | Expected interval | Before | Separate process |
| --- | ---: | ---: | ---: |
| Voice between two SIP phones | 20 ms | 637 ms | 22 ms |
| Voice sent in 20 ms blocks to a phone requesting 10 ms | 10 ms | 626 ms | 12 ms |
| A recorded announcement | 20 ms | 647 ms | 21 ms |

The receiver got every sample in both runs. The difference was **when** it arrived. For example, a phone expecting a packet every 20 ms once waited more than half a second. With the new engine, its longest wait was 22 ms.

### Hear the start of an Assist reply

An early build of the new engine could still break up the first word, even when every packet arrived on time. If Home Assistant got busy after sending just the first syllable, the audio engine could run out of speech. It kept the call going by sending silence.

VoIP Stack now collects the first burst of speech for up to one audio interval (20 ms). In a controlled test, I paused Home Assistant for 700 ms just as the first audio went out. With Opus, G.722 and PCMA that early build inserted 440 to 620 ms of silence. The current one played the sentence without an extra pause in all nine repeats. A pause before the voice provider delivers anything can still delay the start of a reply.

If the engine runs out of speech during playback, the log says **Audio ran out during playback**. You need the `info` log level for `custom_components.voip_stack` to see it. It counts only the silent packets the engine had to insert. Pauses already present in the voice don't trigger this message.

### A small gap every ten seconds

An ESP phone converting its microphone from 16 kHz to 48 kHz could lose a complete packet when the sample position drifted by a fraction of a sample. On the same phone, a 39-second call dropped three packets before the fix and none afterwards. Rebuild the ESP firmware with the matching components to get this fix.

### Choose the audio codec on your dashboard

The dashboard can connect directly to the engine over WebRTC. Open **⚙️ > Media devices > Audio codec** to choose **PCM 48 kHz** (default) or **Opus 48 kHz** for lower data use. If WebRTC cannot connect, the card keeps working over Home Assistant's WebSocket. Audio on that route can still pause when Home Assistant is busy.

## Fixes

- The eye beside **SIP password** now shows the saved password to an
  administrator setting up a second phone. Clearing the field keeps it.
- Filtering Contacts by SIP account no longer flags a phone as a duplicate
  of its own linked contact. A separate matching contact still gets flagged.

- The incoming number preview distinguishes an offline phone from an
  extension that nobody has created.
- Editing a SIP account with voicemail off no longer reports a conflict
  when another phone connects. Changes to the recipient are still protected.
- Compatible audio formats can cross the PBX in different packet sizes
  without decoding and encoding the speech again. For example, two 30 ms
  G.723.1 frames now reach a phone that requested 60 ms in a single packet.
