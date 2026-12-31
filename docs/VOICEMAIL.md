# Voicemail

Each new SIP account starts with **Voicemail** enabled. Its phones and
dashboard cards share one mailbox. You can use it in an automation right
away. Choose when unanswered or busy calls go there under **Incoming calls**.
The account folder appears when VoIP Stack starts recording the first message.
Existing accounts keep their settings.

If you have already chosen a **Voicemail voice**, a new account starts with
"Please leave your message after the tone." in that voice's language.
Edit it under **Voicemail greeting and access** or choose **Tone only**.
Changing the voice later leaves saved greetings and tone-only choices intact.

Dial `mailbox` to start with the latest message. To open one message, add its
date and time as digits only: `mailbox*20261208162704`. These are the digits that
end its [media file name](#saved-files-and-format). They always mean the same message,
even when others arrive or are deleted. The phone card and phone menus call it
for you. An address without a message plays nothing.

## Give each department its own inbox

The front desk can send callers to Sales without ringing a phone. Create a
dedicated **SIP account** named `SalesMail` with extension `3000`. Keep the
account enabled and leave its phones unassigned. Under **Account options**,
leave **Voicemail** enabled. Open **Voicemail greeting and access** to choose a greeting
and optionally set a PIN. Repeat for `OfficeMail` on `3001`. Each has its own
messages, greeting, unread count and delivery settings.

<table>
  <tr>
    <td width="50%" align="center"><img src="images/voicemail-greeting.png" width="380" alt="Voicemail greeting and access section with the greeting typed as text"/><br/><b>Type the greeting callers hear</b></td>
    <td width="50%" align="center"><img src="images/phone-cards/card-voicemail.png" width="380" alt="Two voicemail messages with caller, time, transcript and play button"/><br/><b>Listen from the phone card</b></td>
  </tr>
</table>

| What the caller needs | Destination |
| --- | --- |
| Leave a Sales message immediately | `voicemail.SalesMail` or `*603000` |
| Leave an Office message immediately | `voicemail.OfficeMail` or `*603001` |
| Reach the mailbox by dialing just `3000` | On SalesMail set **Incoming calls > Always** to **Voicemail** |
| Listen from a different registered extension | Dial `*98`, enter the mailbox extension and its PIN |

Use the direct deposit address under **Fallback without operators** on a queue. Only callers
leaving for that reason go there. The queue's members keep their personal
settings. For a live menu, select **Send call to voicemail** and choose the
account under **Destination mailbox**. This passes the existing call to the
recorder. If the menu has already played the greeting, select **Skip the
mailbox greeting**. The caller still hears the recording tone.

An ordinary address book entry with a short number does not create a SIP
account. In [Contacts](CONTACT_SOURCES.md), use a linked account when you
need a mailbox. A department account can also exist without a personal contact.

## Receive voicemail by email

You can send the recording and transcript to a team inbox without writing an
automation. Add [SMTP](https://www.home-assistant.io/integrations/smtp/) in
**Settings > Devices & services** and configure the outgoing email account.
Home Assistant asks for a first recipient during setup. You can use the team
address here, or add it from Contacts later.

1. Open **Contacts** in the Home Assistant sidebar as an administrator.
   Find **SalesMail** (extension **3000**), select **Contact details** and
   enter `sales@example.org` in **Email address** under the name.
2. Enable **Voicemail** and **Send recordings by email**. If you have more
   than one SMTP account, choose which one sends the email.
3. Choose **Save**. The next voicemail arrives as an audio attachment.
   For text as well, [set up speech recognition](#save-transcripts-on-new-messages)
   and enable **Transcribe new messages**.

<img src="images/contacts-voicemail-email.png" width="390" alt="SalesMail 3000 with one email address and separate switches for delivery and transcription">

**Change the inbox** by editing **Email address** in Contacts and saving.
All linked accounts with email delivery on follow the new address. Accounts
with delivery off stay off. Clearing the address stops delivery. Imports and
unrelated edits leave existing delivery alone. If a mailbox already sends
to a different address, the editor shows its current destination until you
change the email or switch delivery off and back on.

The SIP account shows the same settings under **Account options**. Choose
**Edit email in Contacts** to change the address. VoIP Stack reuses the
recipient in Home Assistant or creates it when you enable delivery.

<img src="images/voicemail-email.png" width="390" alt="Account options showing the delivery address and the link to edit it in Contacts">

**To stop email and keep recordings**, turn off **Send recordings by email**.
Leave **Voicemail** enabled. Disabling **Voicemail** deletes recordings,
transcripts, the PIN and mailbox settings.

SMTP recipients stay in Home Assistant by default. When the last mailbox
stops using a recipient created by VoIP Stack, **Also remove … from SMTP**
lets you delete it. You can also review **Contacts > Sources > SMTP recipients
no longer used by voicemail** later. Check your automations first. Other
automations may still need that recipient. VoIP Stack leaves existing
recipients created outside the PBX alone.

If you delete the **3000 SIP account**, its mailbox and recordings are
deleted. The contact keeps its email address and the SMTP recipient stays
in Home Assistant. You can decide whether to reuse or remove that recipient
from **Sources**.

For each new recording, VoIP Stack uses `smtp.send_message` to attach the
original audio. If **Transcribe new messages** is enabled, it waits for that
job and includes the saved text. A speech recognition failure still sends the
audio. The message includes the caller label, original number when available,
local date, time and duration. Test with your own mailbox before enabling
delivery of private messages to a shared address.

The recording stays in Home Assistant and remains unread. Delivery is attempted
once per saved message. If the recipient disappears, the server rejects the
message or HA restarts during delivery, check the mailbox and the SMTP logs.
VoIP Stack never sends a second copy automatically. No earlier messages are
mailed when you enable delivery.

## Configure the mailbox and menu voice

Voicemail is available without a global enable switch. Create only the phone
mailboxes you need. The recording tone and a prerecorded greeting work without
a speech provider. A microphone-only caller can start recording directly.

Play on a specific message in your own browser mailbox works even if the
speech provider is unavailable. The card still calls your mailbox and
selects the recording. Your line stays busy until playback ends. Configure
the busy rule to let other callers leave a message or ring another phone.

For spoken mailbox navigation, open **VoIP Stack > Reconfigure > Voicemail voice**
and choose an existing Home Assistant TTS entity and language. English, Italian,
German, Portuguese and Arabic are supported when offered by that provider. When several
voices are available, select one or keep **TTS default voice**. HA installation
and ordinary calls do not depend on configuring this voice. A missing or
unavailable provider produces a configuration error for spoken-menu operations.

Voicemail feature codes and named prefixes share the phone/contact namespace.
Existing conflicting destinations are preserved and reported in HA Repairs;
resolve the conflict before using the mailbox feature addresses. Numeric
extension `97` remains distinct from feature code `*97`.

A mailbox is the message inbox belonging to one phone. For an ESP, use its
mirror card or the native mailbox action; messages stay on HA. Calls must pass
through HA for its no-answer rules to apply.

Enable the phone's mailbox in its VoIP Stack phone configuration, or with
**Enable this phone's mailbox** in the card's Options. Open **Voicemail greeting
and access** on the SIP account and choose what callers hear.

- **Tone only** is the default when you create an account without a voicemail voice.
- **Play a recording** uses the audio you select in Home Assistant.
- **Read my text** sends up to 500 characters to the configured voicemail
  speech provider. For example, "Please leave a message after the tone."
  Choose a voicemail voice first. If speech fails, callers still hear the tone.

The recording limit defaults to 180 seconds. In the account editor, leave the
PIN blank to keep it. Select **Remove the mailbox PIN** to disable access
from another phone. Automations can use **VoIP Stack: Configure voicemail**
to change the same settings.

Set the message duration to `0` for no duration deadline. The caller's hangup
still finishes the message; storage quota, write failures and explicit call
termination still apply. This setting changes recording time, not the mailbox
menu's input or transcription waits. Existing positive limits are preserved.

![Configure a phone mailbox using named GUI fields](images/voicemail-settings-action.png)

In this action, select the phone in **Phone mailbox**, enable the optional
**Enable mailbox** field and turn its switch on. A checkbox beside an optional
field means "change this setting". Leave it unchecked to preserve the saved
value. In the current editor, expand **Greeting and access** for a text
greeting, recording or PIN, and **Transcription** for speech recognition.
The earlier layout shown above displays these fields together. **Compatibility**
keeps the old format choice for existing automations. New recordings use Ogg Opus.

Turning **Enable mailbox** off permanently removes that phone's mailbox,
messages, files, PIN and mailbox settings. Turning it on again creates an empty
mailbox. This also applies when changing the setting through an HA automation.
It does not remove other phones' messages or separate conversation recordings.

Enabling a mailbox does not enable forwarding. In the phone card's
**Options > Call routing** section,
enable a ringing timeout and select the voicemail destination if unanswered
calls should go there. Leave the destination empty for this phone's own mailbox,
or choose another phone with an enabled mailbox. An unset ringing duration
inherits the PBX limit, initially 120 seconds; an explicit zero is unlimited.
See [ringing policy](RINGING_POLICY.md). An accepted call-control action from an
automation takes precedence over the phone's configured fallback.

## Access from a telephone

What do you want the phone to do? Suppose Alex has extension **401**.

| Action | Destination | From a numeric keypad |
| --- | --- | --- |
| Listen to your own messages | `mailbox` | `*97` |
| Listen to Alex's messages from another extension | `mailbox+401`, then Alex's PIN and `#` | `*98`, enter `401#`, then Alex's PIN and `#` |
| Leave Alex a message without ringing the phone | `voicemail+401` | `*60401` |

VoIP Stack uses the names on its cards and provisioned phones. The keypad
codes are aliases for the same functions, so a key or automation that already
uses `*97` keeps working. See [all function addresses](FEATURE_ADDRESSES.md).

An authenticated phone can open its own mailbox without entering a PIN.
To listen from a different phone the mailbox must have a PIN. Without a PIN,
access from other phones is disabled. The named destinations also accept
the account name. Existing `mailbox.<phone>` and `voicemail.<phone>` addresses
continue to work.

### Change the keypad codes

In **Settings > Devices & services > VoIP Stack**, open **Reconfigure >
Function codes**. Change one or more of these values, then submit.

- **Code to listen to your voicemail** opens your own messages.
- **Code to check voicemail with a PIN** asks for the mailbox extension.
- **Prefix to leave a message** goes before the extension. For example, with
  `*73` as the prefix, dial `*73401` to leave Alex a message.

The two queue prefixes on the same page are optional. See
[function addresses](FEATURE_ADDRESSES.md).

Start each code with `*` followed by one to eight digits. Keep the codes
distinct and avoid using one as the start of another. The `*8` range is
reserved for call pickup. If Home Assistant reports an existing destination,
choose another code or move the conflicting destination first.

Update any manually programmed handset keys or automations that use the old
digits. Phone cards and provisioned phones use `mailbox`, which stays the
same when you change the codes.

For the message light, use the line's SIP username. Phones that subscribe
to a voicemail number instead can use `mailbox` or the current personal code,
`*97` by default. The light reports only messages in the authenticated line's enabled
mailbox. If the phone uses one field for the key and the light, `mailbox`
keeps both working when you change the personal code.

### Listen and manage messages

| Key | Operation |
| --- | --- |
| `1` | Next message |
| `2` | Delete the selected message |
| `3` | Repeat the selected message |
| `0`, message number, `#` | Select a message, for example `01#` |
| `*` | Message count and menu |
| `#` outside number entry | Hang up |

A key immediately interrupts the spoken prompt and remains available to the
menu. Numbers stay fixed for the duration of a call. If another call deletes
message 1, selecting 1 does not silently play or delete the next message.
Caller numbers are announced digit by digit, including leading zeroes. A named
caller is announced by name; the stored caller identity remains unchanged.

The SIP account card, popup and Dashboard show **Voicemail** whenever the
account has saved messages, including messages already read. Open **Voicemail**
to replace the phone controls with the list. Each row shows the time, the
caller and a preview when a transcript is available. The **Listen** triangle
on the right calls that message and restores the call controls.

Tap a preview to read the full transcript. Opening it marks the message read.
For a voice-only message, tap the caller to open the message details.
**Delete** removes the selected message, its recording and any transcript.
Reading and deleting also work during another call.
**Return** takes you from the message to the list and from the list to
the phone. Deleting the last message closes the mailbox.

Registered SIP phones can subscribe to `message-summary`. RFC 3842 MWI reports
new and old message counts through the existing SIP SUBSCRIBE/NOTIFY dialogs.
MWI does not carry a message catalog, recordings or transcriptions.

## Send a call to voicemail

Call `voicemail+401` or use the configured deposit prefix followed by the extension.
Automation dialplans can use `voip_stack.send_to_voicemail`, selecting the
destination phone with the **Mailbox** picker. It uses the current call from
the native VoIP trigger or the preceding Automation `call` action.

For example, a call automation can speak with `tts_say`, then invoke
`send_to_voicemail` with `skip_greeting: true`. Do not append `hangup`: the
voicemail application now owns recording and termination. It saves the message
when the caller hangs up or the recording limit is reached. Empty recordings
do not create messages.

## Process a received message in an automation

The native **Voicemail received** trigger runs after the recording is saved.
Its optional **Mailbox** device picker limits it to one phone. With no filter,
it matches all mailboxes. `trigger.voicemail` contains the caller, mailbox ID,
message ID, duration and partial-recording indicator.

Actions in that execution select the received message automatically, including
when two callers leave messages at the same time. An action run independently
must supply both `mailbox` and `message_id`. These identify a saved message,
not an active call.

### Optional transcription

#### Save transcripts on new messages

Choose **Reconfigure > Voicemail transcription** on the VoIP Stack entry,
select a Home Assistant speech-to-text provider and a supported language,
and save. New SIP accounts start with **Transcribe new messages** enabled
when the configured provider is available and supports that language and
the required audio format. To change the choice for an individual account,
open **Account options**. Selecting a provider later leaves earlier choices
untouched. Email delivery is a separate option.

Transcription runs after the recording is saved and
preserves the unread count. Changing the defaults affects future messages
for accounts that use them. A provider and language previously set through
**Configure voicemail** still take priority. You can continue to use that
action to configure an individual mailbox. No automation is required.

A failed or timed-out job leaves the recording playable. At most two jobs use
STT simultaneously and up to sixteen jobs can be outstanding across the archive.
When all sixteen places are occupied, new recordings keep their audio and report
that transcription is unavailable. Restarting Home Assistant interrupts unfinished
jobs. The integration does not automatically send those recordings again.

A completed transcript emits `voip_stack_voicemail_transcribed` with only
`mailbox_id` and `message_id`. An event trigger can pass those two values to an
action that uses the saved message. The earlier voicemail-received event still
marks audio availability, which may precede the transcript. Reading from the
card requires permission to control the selected phone. A metadata-only reader
cannot request the transcript through the mailbox API.

Use **Get voicemail message** (`voip_stack.get_voicemail`) with
`include_transcription: true` to read `transcription_status`, `text` and
`language`. Only a completed transcript returns text. This performs no STT
request. Select `include_details: true` for `caller_name`, `caller_number`,
`caller_origin`, `created_at` and `duration` in seconds. Earlier recordings
keep their original `caller` label and have empty fields for information that
was never saved. Both options are off by default and use the same permission
check as reading the recording.

See [Send a SIP text message](SERVICES.md#send-a-sip-text-message) to
deliver a transcript automatically after it has been saved.

#### Transcribe one message in an automation

Choose an existing HA STT entity, such as a configured Wyoming Whisper entity,
and a language it supports. No STT provider is enabled automatically. This
example uses a normal HA notification so it needs no email or messaging account:

```yaml
alias: Transcribe incoming voicemail
mode: parallel
triggers:
  - trigger: voip_stack.voicemail_received
actions:
  - action: voip_stack.transcribe_voicemail
    data:
      stt_entity_id: stt.whisper
      language: en
    response_variable: transcript
  - action: persistent_notification.create
    data:
      title: "Voicemail from {{ transcript.caller }}"
      message: "{{ transcript.text }}"
```

Replace `stt.whisper` with your installed entity. The action streams 16 kHz mono
PCM through HA's STT API and returns `text`, `language`, `caller`, `mailbox_id`
and `message_id`. It leaves the original recording and unread status unchanged.
Its timeout defaults to 120 seconds. An unavailable provider, unsupported
language, provider error or timeout fails the action without deleting the
message. Cancelling the automation releases the reader and transcription.

### Use the recorded file in another action

The trigger already supplies `trigger.voicemail.file_path` and
`trigger.voicemail.media_source_id` for the saved recording in HA's media directory.
Pass these to an email, Telegram or notification action that accepts local files
or media-source items. No export or copy is necessary.

For an independently selected message, `voip_stack.get_voicemail` returns the
same references. In a voicemail-triggered automation it can omit both selectors:

```yaml
alias: New voicemail details
mode: parallel
triggers:
  - trigger: voip_stack.voicemail_received
actions:
  - action: voip_stack.get_voicemail
    response_variable: recording
  - action: persistent_notification.create
    data:
      title: "Voicemail from {{ recording.caller }}"
      message: "Recorded audio: {{ recording.media_source_id }}"
```

## Browse by account

Open **Media** in Home Assistant. Choose **My media** if Home Assistant
offers several sources, then open **VoIP_Stack** and the account folder.
For example, **VoIP_Stack > Casa** contains Casa's voicemail and any
[recorded calls](CALL_RECORDING.md). Playing audio here leaves the unread
count unchanged. Anyone with access to that media directory can listen.
A mailbox PIN protects access by phone only.

Read a transcript on the phone card or use `voip_stack.get_voicemail` with
`include_transcription: true`. The Media browser filters out text files,
so the `txt` folder can appear empty. [SIP text messages](SERVICES.md#send-a-sip-text-message)
remain in private Home Assistant storage.

## Saved files and format

Each message is one Ogg Opus file, written while the caller speaks. Listening
through `mailbox`, transcription and `get_voicemail` all use that file.

In HA's `local` media directory, or the first configured directory if `local`
is absent, a new voicemail for Test with a saved transcript looks like this.

```text
VoIP_Stack/Test/+391234567890-2026-12-08_16-27-04.opus
VoIP_Stack/Test/txt/+391234567890-2026-12-08_16-27-04.txt
```

The folder is the mailbox and the file name is the caller and server time.
Missing caller names use `Unknown`. Unsafe characters are replaced and a
numeric suffix distinguishes messages saved in the same second. The text file
uses UTF-8.

If an account folder already links to network storage, voicemail audio
and its `txt` files use that location. VoIP Stack keeps the account's
metadata and conversation recordings locally under
`VoIP_Stack/.archive/<account>/`. The local quota scan skips linked folders.

This name identifies the message everywhere. Without the extension it is the
`message_id` in events, triggers and actions, for example
`Test/+391234567890-2026-12-08_16-27-04`. The digits of
its ending are the address to dial, here `mailbox*20261208162704`.
Renaming an account keeps the names of its saved messages. Leave the files in
place and delete messages from the card, a phone or the voicemail menu.

Messages saved by earlier versions take their new name at the first start.
Their audio is unchanged, so WAV recordings remain WAV and still play.
Access to files through HA Media follows Home Assistant's media permissions.
Deleting a message removes its audio and saved text together.

## Moving an existing media folder

On startup, VoIP Stack moves the contents of the old `voip_stack` directory
into `VoIP_Stack` in the same HA media directory. Files you added yourself
keep their relative paths. For example, `voip_stack/Announcements/bell.wav`
becomes `VoIP_Stack/Announcements/bell.wav`.

If two different files have the same relative path, the migration stops
and preserves both files. Check the Home Assistant log, resolve the conflict
and restart Home Assistant to retry. Keep an account's recording files and
metadata together. Use the current media ID from the voicemail or recording
action in automations that play saved calls.

## Storage and deletion

The archive in HA media has a combined 1 GiB quota, including active recordings.
Disk writes use a bounded queue. A storage failure ends the deposit through the
existing call cleanup; interrupted recordings are recovered as partial messages
where possible. There is no automatic deletion of old messages.

Permanently removing a phone removes its mailbox, PIN, settings and messages,
including a recording in progress. Temporary loss of connectivity, registration
expiry, a reboot or integration reload does not delete its mailbox. Renaming a
phone preserves the mailbox's identity.

Permanently removing the VoIP Stack integration also deletes its voicemail
messages after its calls have stopped. Unrelated files in HA media and separate
conversation recordings are preserved.
