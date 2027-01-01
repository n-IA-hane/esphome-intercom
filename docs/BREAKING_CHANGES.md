# Breaking changes

Published actions, triggers, conditions, their fields and choices, events and
call end reasons keep their names. `tests/public_names.txt` lists the names of
the last stable release, and CI fails if one disappears. New names can be
added. A removed or renamed one needs an entry on this page.

Updating from 2026.12.2? Read the next section. If you build ESP firmware, read
the one after it too. From an older version, continue down to the one you have
installed. For a fresh installation, use the [deployment guide](DEPLOYMENT_GUIDE.md).

## Checks before updating to 2027.1.0

- **Doorbell automations.** Two matching rules with the same rank and
  different destinations still reject the call. Check **Settings > System >
  Repairs** and give one rule a higher priority. An offline fallback is used
  only after a route has been selected.
- **Names of linked contacts.** A contact linked to a SIP account and that
  account are now one person. Its name calls the account, while earlier versions
  could dial the first outside number. To keep calling the mobile by name, mark
  it as **Preferred** in the contact or use `mobile+Alex`. An account rule that
  names its own contact must choose one of its numbers instead.
- **Contacts with several numbers.** VoIP Stack no longer marks the first number
  as preferred on its own. Without an account and without a **Preferred** number,
  the name alone is refused by phones and automations. Existing marks stay. A
  speed dial key saved for such a contact is refused too: mark a number as
  **Preferred** or choose one of its numbers for the key.
  [See what a name calls](DIALING_CONTACTS.md#what-a-name-calls).
- **Favorites.** The phone card, the Dashboard and ESP phones now list the
  favorites of their SIP account. Phones, services and contacts you typed by
  hand are already there. Contacts from a synced address book or an imported
  file are not. Find them under **Phonebook**, or open **Contacts** and give a
  star to the ones you want on the card and on ESP phones.
  [Choose who gets a favorite](CONTACT_SOURCES.md#keep-favorites-short).
- **Queue keys.** Newly generated keys use `queuelogin+1002` and
  `queuepause+1002`. Existing keys with a hyphen continue to work.
- **Automation contacts.** When every matching **Call received** automation ends
  without handling the call, **Destination if not handled** now starts at once.
  Earlier versions waited for the time in **Wait for an automation**. If an
  automation only sends a notification and you still want that pause, add a
  **Delay** at the end of it.
- **Missed calls.** A call that rings until its time limit with no answer now
  ends with the outcome **Missed**. Earlier versions reported **Ended**. Check
  automations that filter **Call outcome** or the `missed` and `ended` events.
- **Voicemail.** Keep the mailbox enabled if you need its messages. As in
  previous versions, switching it off removes the recordings, PIN and settings.
- **Media.** Home Assistant's local media now has one `VoIP_Stack` folder.
  [Existing files move on startup](VOICEMAIL.md#moving-an-existing-media-folder).
  Update fixed paths in your own automations after the move. The separate
  `media-source://voip_stack` source has been removed. Read transcripts on
  the phone card and use the [private message history](SERVICES.md#send-a-sip-text-message)
  for SIP texts.
- **Voicemail files.** New messages are always Ogg Opus, and the `audio_format`
  setting no longer has an effect. A `message_id` is now the mailbox folder and
  file name, such as `Test/Casa-2026-12-27_12-05-38`. Automations that take it
  from the trigger or event need no changes. Replace any `message_id` or file
  path you wrote by hand or saved in a helper.
- **ESP phones.** Install the updated firmware for touchscreen control and
  the new keypad shortcut on Spotpear FULL. Check your saved microphone gain
  and test incoming and outgoing calls after updating.
- **Assist tool names.** If the prompt of an AI agent names a phone tool, add
  the `voip_stack__` prefix. `VoipCall` is now `voip_stack__VoipCall`. Spoken
  sentences, intents and actions keep their names.
- **Native Assist.** If you installed custom sentences, [update the language
  file and reload the sentences](ASSIST_INTENTS.md#install-or-update-your-sentences)
  to use area calls.

<a id="development-firmware-for-esphome-202612"></a>

<a id="firmware-requirements-for-2026121"></a>

## Firmware requirements for 2026.12.2

Use ESPHome 2026.12.0 or newer. The S3 and P4 packages explicitly select ESP-IDF 6.1.1.
Remove copied framework source overrides and old audio HTTP and wake-word
component pins. Update the device package and external components together.
The Home Assistant integration keeps its separate Core requirement.

If you maintain a custom standalone `esp_aec` configuration in SR or FD mode,
use `filter_length` **2**, **4** or **8**. The default of **4** still works.
The VoIP echo cancellation mode accepts values from 1 to 8.

Keep the ESPHome name, encryption key, Wi-Fi and OTA credentials. Record
volume, gain and other restored settings before switching firmware.
ESPHome can migrate small preferences to native NVS integers on write.
Older firmware may no longer read those entries after a downgrade.
Restoring a previous firmware image does not guarantee restoration of
preferences. Check available OTA space and keep a working recovery path.

## 2026.11 to 2026.12: SIP accounts and browser clients

A SIP account owns the calling identity, extension and account policy. A browser
client uses that account from a card or popup; it is not another phone identity.
The visual editor saves new or edited cards with `mode: sip_account`. Existing
11.x `mode: ha_softphone` values are read automatically and normalized to the new
mode. No manual YAML change or account recreation is required.

Custom clients should update their account-state interface names:

| Earlier name | Current interface or upgrade meaning |
| --- | --- |
| `voip_stack/ha_softphone_state` | `voip_stack/account_state` |
| `voip_stack/subscribe_ha_softphone_state` | `voip_stack/subscribe_account_state` |
| `voip_stack.ha_softphone_state` event | `voip_stack.account_state` event |
| `ha_softphone` in `voip_stack/list_devices` | `account_state`, with the same state payload |
| `voip_stack_ha_softphone_call_state` | Historical sensor registry unique ID used by migration, not an event name |
| `__voip_stack_ha_softphone__` | Older synthetic selector; select the account's native Device instead |
| `voip_stack/subscribe_ha_softphone` | Already retired subscription; use the current scoped account-state interface |
| `voip_stack/ha_softphone_start` | Already retired command; use the public `voip_stack.call` action |

The bundled frontend handles its saved card configuration. These interface
changes do not introduce a second call owner or change the public call actions.

## Calls started by automations

`voip_stack.call` with a calling account does not require enabling global
**Auto answer**. The calling client receives an automatic-answer request for
that call only. Browser microphone permission and an open associated client
are still required. An earlier 2026.12.1 preview introduced a manual-answer
callback; that regression is corrected rather than made a new requirement.
Existing action YAML remains valid. Ordinary incoming calls retain their
configured answer policy. See [Call](SERVICES.md#voip_stackcall).

## Administrative account settings use the account editor

VoIP Stack no longer creates the account Text entities **Extension**, **Ring
groups**, **Queues** and **Conference groups**, or the **Ring for conference
calls** switch. Their saved values and existing groups are kept. Edit them in
the SIP account settings or the card's account options instead.

The account's **Do not disturb** and **Auto answer** switches keep their
existing identities. Queue agent state controls, sensors and phone
provisioning remain available.

Update automations, scripts and dashboards that reference the retired entity
IDs. For writes, use **Configure account settings** (`voip_stack.set_account_settings`)
for the extension or conference-ringing preference, and **Set phone group membership**
(`voip_stack.set_phone_memberships`) for existing groups. Choose the same saved
account in the action's picker. **Get phone state** provides current account
values for automations that previously read the Text entities.
`set_phone_settings`, `set_phone_memberships` and all other public actions keep
their existing payloads.

The upgrade removes only the retired VoIP Stack account entities after stored
configuration has been imported. It does not delete ESPHome hardware entities
needed to import older firmware settings. Do not remove the account or hardware
device to clear old references.

## Camera controls belong to each client

VoIP Stack has retired the SIP account's **Send video** switch. Use
**Send Camera** on the card or popup for that browser's camera. Control a
physical phone's camera on the phone itself. Other clients sharing the
account keep their own choices. Incoming video still appears automatically.

Update automations referencing the retired account switch. The upgrade removes
only that VoIP Stack entity and its links; native ESPHome camera controls and
saved account data are kept. Public action fields remain accepted.
`set_account_settings` hides its old `send_video` field in the action editor;
existing YAML can still use it for the admitted client on an established call.
Use `set_send_video` for new camera actions. Both reject requests without an
active client instead of saving an account default; a rejected legacy camera
request also leaves the other account fields unchanged.

## Group membership selects existing groups

Create ring groups, queues and conference groups through **Add ring group or queue** on the
VoIP Stack integration. Account forms, card pickers
and membership actions no longer create groups from new names. Create the group
first, then select its members. Existing groups and conference memberships are
preserved; conference groups gain a native configuration and device.
Upgrade HA first and verify the imported groups before rebuilding ESP firmware.
Remove firmware `ring_groups`, `queues`, `conference_groups` and
`conference_ring` declarations, including their corresponding `ha_integration`
entity flags. The old group text entities and conference-ringing switch no
longer configure membership. Use the existing SIP account in HA, including its
**Ring for conference calls** preference. Older firmware may still expose those
entities until it is updated; HA does not follow their later values.

## Account settings action

When upgrading saved 11.x automations, replace `voip_stack.set_ha_softphone_settings` with
`voip_stack.set_account_settings` in saved automations and scripts.
The new action accepts the same payload and selectors and requires an administrator.




## Collected IVR destinations require permission for an outgoing trunk

`voip_stack.forward` with `use_collected_digits: true` now permits local
destinations by default. A caller-selected external number, provider service
code or alias that resolves directly to a configured outgoing trunk is
rejected before changing the current destination. Existing menus deliberately
offering external dial-out must add `allow_external_numbers: true` to that
same Forward action. The source phone's outgoing-call restrictions still apply.

Extension menus need no change: an empty terminator, completion after an
inter-digit pause, exact menu choices and multi-digit extensions continue to
work. Explicit Forward destinations and saved forwarding/fallback policies on
local destinations keep their existing behavior. DTMF sent to an external IVR
during an established trunk call is unaffected.
See [Forward call](SERVICES.md#voip_stackforward) for the action's scope.

## Incoming SIP calls require an authorized source

HA now accepts new SIP calls from authenticated SIP accounts and explicitly
configured trunks. Unknown callers cannot start a call or enter a PBX service.
If a door station or other SIP device previously called HA just because
its address appeared in the directory, configure its incoming access before
updating. Use a VoIP Stack SIP account on that device, or add a static SIP
trunk restricted to its source IP and transport and choose its incoming
destination. A saved contact still works for calls from HA to that device.

Handsets and managed ESPs with configured VoIP Stack SIP credentials answer
the normal 401 challenge on new calls. Their account IDs, logins and passwords
are preserved. Existing provider trunks retain their incoming routing.
See [incoming SIP access](SIP_TRUNK.md#who-can-call-home-assistant).

## Retired trunk extension menu

Incoming trunks no longer have a universal DTMF extension-selection mode.
DID and called-address routing, the configured inbound destination and
applicable automation overrides determine where a call goes. Ordinary incoming
calls do not answer or wait for keypad input unless the selected destination
explicitly does so.

Migration preserves each named trunk, credentials, configured inbound target
and unrelated settings. It removes the old trunk-menu configuration and raises
a persistent Home Assistant Repair for a previously enabled menu. It does not
create contacts or automations automatically. A blank target remains blank;
check the trunk's intended destination before relying on incoming calls.

To retain a spoken extension menu, create an Automation contact named `Welcome`,
select it as the appropriate incoming destination and add the [complete keypad-menu automation](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu).
It speaks a greeting, waits for up to 32 digits with a 30-second total limit,
a three-second inter-digit gap, then forwards the complete selection. No end
key is required: `1` followed by a pause selects a menu option, while `111`
followed by a pause dials that full extension. You can optionally configure an
end key. An inter-digit timeout with a non-empty selection still forwards it.
Configure a working TTS entity and real receiving extensions before testing.

The older trunk-routing migration sections below describe their original
release behavior. For this release, use this explicit Automation menu.

<a id="updating-from-2026110-to-the-202612-preview"></a>

## Updating from 2026.11.0 to 2026.12.0

1. **Home Assistant only.** On HA 2026.11.1 or newer, make a Home Assistant
   backup while the previous integration is installed. Finish active calls,
   download the release from HACS, restart HA and reload the dashboard. The
   integration converts existing browser phones to SIP accounts on their
   original devices. Your cards, extensions and automations keep their
   references. Registering a handset is optional.
2. **ESP firmware.** Rebuild only the devices for which you want the new
   firmware. Choose the maintained recipe for your exact board and the
   [matching ESPHome builder](STABILIZATION.md#build-the-maintained-recipes).
   Transfer your device name, credentials, wiring and options into that recipe.
   HACS updates the integration and cards independently of firmware.
3. **Returning to the previous version.** Restore the pre-upgrade backup,
   including the integration files and HA configuration. Selecting an older
   download in HACS alone leaves the migrated configuration in place.

The older firmware migration sections below describe earlier transitions.
For current component choices, use the maintained board recipe.

Account migration preserves the original account records and their HA subentry,
device and entity IDs, SIP logins and passwords, extensions, mailbox references, cards,
popup associations and routing preferences. It accepts empty legacy parent
settings. Pending retired-trunk-menu notices are retained until their native
Repair is saved, so an interrupted save does not lose that guidance. An account
conflict remains a Home Assistant Repair with a retry action; successful completion
clears a stale retry notice. Repair descriptions omit credential values and
raw exception text. Resolve a reported conflict and retry without recreating
your phones.

If a historical call-state sensor and its replacement both belong to the same
phone, the Repair shows which old sensor to retire and which current sensor to
keep. Update any automations, scripts or dashboards that use the old sensor,
then confirm its retirement. Only that old sensor is removed; the current
sensor keeps its entity ID, and the phone device, account and SIP credentials
are retained. Closing the Repair without confirmation leaves both sensors
unchanged. The Repair retries the upgrade after retirement; any other conflict
still needs correction through its own Repair.

If a Repair asks for a value, open **Settings for this item**, correct the field
it names and keep the other values already filled in.

These migration corrections do not themselves establish a
successful upgrade of your installation.

Legacy provider migration keeps that line's credentials, routing and enabled
state. A disabled line remains disabled. A separate configured provider remains
separate; migration does not overwrite it with the legacy line. An explicit
default selection, including an explicit no-default choice, is retained.
Review the named trunks and outgoing default after upgrading, especially when
several providers coexist.

VoIP Stack also accepts explicit `0` for four duration settings: parking
residence, a queue's `max_wait`, conversation recording `max_seconds` and
voicemail message `max_seconds`. Zero removes only that duration deadline.
The finite initial values and existing positive values are preserved. Input,
TTS/media preparation, no-agent waits, retry delays and SIP transaction limits
retain their own finite constraints. Storage quotas and hangup still apply.

The current packages select HTTP and Micro Wake Word directly from the official
ESPHome commits containing their merged lifecycle fixes. Their local runtime
copies have been removed. A custom YAML still sourcing `audio_http` or
`micro_wake_word` from this repository must use the selections in
`packages/media_player/playback_compat.yaml` and
`packages/runtime/wake_word_events.yaml`, respectively. Existing component IDs,
model settings and automations stay unchanged. `esphome_legacy_audio_providers`
now controls only the remaining local Voice Assistant and speaker-player
adaptations; an old `audio_http` entry no longer selects a local copy. The
official pins remain until the minimum supported builder includes their fixes.

VoIP Stack uses one media negotiation engine. Remove the retired
`VOIP_STACK_MEDIA_ENGINE` override from service environments. Default initial
offers use the available Opus, G.722, PCMA and PCMU codecs. Fresh evidence for
the selected Contact or a supported compatibility profile can add or narrow
formats. Phones negotiate automatically, without global or per-account codec
preference lists or inheritance switches. A trunk's saved allowed-codec
selection remains a filter, never a preference order. Packet duration follows
the selected mapping's receive preference and actual limits, independently in
each direction. Fixed device capabilities retain their own constraints. See the
[media contract](MEDIA_NEGOTIATION_CONTRACT.md) for the packet-time rules.

## 2026.11.1-dev: optional browser call popups

Reload the HA frontend or reset the Companion frontend cache after updating.
To receive call popups over other HA views, opt in on each receiving browser
or Companion app through the SIP account Device's **Visit** link or the phone
card's **Options > Call popups**. Select an existing HA browser phone and save.
There is no new phone type, Lovelace popup card or HA user mapping to migrate.

X, Esc and Back minimize a call. Use Decline or Hang up to terminate it. The
popup shares the phone's existing call and media. Live media requires a running
frontend with permissions. An enabled popup association can wait while the app
is closed; the notification opens Companion's existing WebView to answer.
See the [popup guide](USER_GUIDE.md#receive-calls-over-other-home-assistant-views).

Update copied actionable-notification automations to the
[two-trigger recipe](AUTOMATION_DIALPLAN.md#actionable-doorbell-notification):
**VoIP call received** sends the notice and an unfiltered **VoIP call ended**
clears it using the same Call-ID tag, including after forwarding. Its primary
Answer URL needs only `/?voip_answer=1`. An incoming popup account has priority;
otherwise the opened page must have one unique ringing account. For an explicit
account/view, use `voip_account` with its name or extension. `voip_call_id` is
optional and enforces an exact original-call match when supplied. Existing
`voip_endpoint` links remain compatible; new recipes need no internal endpoint
identifier. Dismissing a notice sends no Decline or Hang up action.

## Development browser: media identity and view changes

Finish active browser calls before installing this frontend update. Existing
media identities migrate once to a new identity belonging to that browser
window. Calls started with the previous identity cannot reclaim their media
after that migration.

After migration, a normal page reload recovers the same window's call. A new
window or duplicated tab receives its own identity, even when the browser copies
session storage. Switching dashboards or removing the call card keeps the
page-owned call running, including when the remote phone answers afterward.
An enabled browser phone also remains logically available without an open card;
its ringing, automation and no-answer rules continue to apply.

> **ESP firmware migration: start from the current YAML for your exact board.**
> Device packages, feature composition and display/runtime bindings have changed
> substantially. Bring your device settings into the new profile instead of
> stacking the new packages onto an old assembled YAML. Rebuild and upload the
> firmware to install ESP-side changes; updating HACS only updates Home Assistant.
> Follow the [device-package migration](#development-firmware-new-device-packages)
> below.

## Development adoption: managed accounts, directory and S3 JPEG

Choose the upgrade path for the parts you use:

- **HA/HACS only:** update the integration, restart HA and reload the frontend
  as required above. Existing ESP firmware stays on its installed contract;
  an HA update alone does not install account, LDAP or video support on it.
- **Adopting current ESP profiles:** start from the maintained YAML for the
  exact board, preserve identity, secrets, wiring and wanted features, then
  validate, rebuild and upload that firmware. Compatible managed profiles can
  receive a named HA SIP account and directory configuration through their
  native API. Keep manual PBX accounts and the selected default line explicit;
  neither all-device registration nor automatic line migration is required.
  See [ESP accounts](ESP_REGISTRATION.md) and the
  [entity/provisioning surface](ESP_ENTITY_SURFACE.md).
- **Shared contacts:** compatible managed ESPs use the
  [LDAP directory](PHONEBOOK_PROTOCOL.md#standard-ldap-directory), with an
  actual successful refresh replacing the shared snapshot and preserving
  manual entries. Check listener/account settings and matching release
  firmware. Current ESP firmware uses LDAP as its sole dynamic provider. Rebuild
  and upload the ESP when migrating from the removed JSON roster delivery.
- **S3 displays:** a maintained LCD profile may include the optional
  [JPEG receiver](../packages/voip/s3_video_jpeg.yaml), defaulting to
  320x240 at 2 FPS. It needs the profile's LVGL surface and a compatible video
  offer. Display-less S3 Audio and camera-only TX profiles have different
  contracts; this adds neither universal S3 H.264 RX nor a new physical-board
  qualification. See [video components](reference.md#esp-video-components).

Direct/manual SIP configurations remain valid choices. The release-specific
migrations below retain their historical context; older HA package or NoReg
instructions describe those releases and are superseded for current firmware
by the current device, registration and entity guides.

## Development firmware: native audio providers

Historical ESPHome 2026.10 instructions follow. For 2026.12 use
the provider selections in the maintained recipe and the current instructions
[at the top of this page](#updating-from-2026110-to-the-202612-preview).

**Start from the updated YAML for your exact board when rebuilding this
firmware.** Keep your device identity, credentials, wiring and wanted features.
The maintained device packages now use official ESPHome 2026.10 audio, mixer,
resampler, `speaker_source`, Voice Assistant, Micro Wake Word and OTA providers.
Audio Stack/AEC/AFE and VoIP Stack remain project-owned. FULL profiles also use
Runtime Controller; standalone VoIP-only profiles use VoIP Stack callbacks.

For a custom configuration:

1. Remove `audio`, `micro_wake_word`, `mixer`, `ota`, `resampler`,
   `speaker_source` and `voice_assistant` from Git external-component lists
   pointing to this project or Audio Stack. Keep the actual component blocks;
   ESPHome supplies those providers. Remove an empty external-source entry.
2. Remove the retired `audio_http_compat`, `sendspin_compat` and
   `audio_dsp_iram` component declarations and their external-source entries.
   Keep native `audio_http`, WAV/MP3/FLAC codecs, Sendspin, microphone and
   speaker configuration selected by the maintained packages.
3. Remove `tts_playback_start_timeout`, MWW `task_core`/`ring_buffer_duration`
   and `task_core`/`task_priority` on `platform: resampler` speakers. These
   were local options and are absent from the supported official schemas.
   Task settings on our AFE/Audio Stack components are separate and remain
   supported. Native scheduling and playback timeout behavior now apply.
4. Keep package and component revisions coordinated, validate with ESPHome
   2026.10.0 or newer, compile and upload. Updating HACS does not update the ESP.

Audio processing, microphone downmix/BSS, gain/reference settings, media and
announcement inputs, call ownership and the shared maintenance scripts remain
in their existing owners. The AFE GMF vendor pin and P4 display adaptation are
separate from this audio-provider retirement.

The Box FULL AFE baseline has been exercised with calls, overlapping HTTP
media/announcements, real HA announcements, ordinary Stop/restart, native
Sendspin and completed/interrupted OTA. This is bounded functional evidence,
not a long-uptime result for every supported board. The outstanding Spotpear
announcement report remains open; preserve its complete logs and exact firmware
revision if it recurs.

## Development firmware: processing modes and microphone gain

Maintained FULL AEC/AFE profiles now start in `sr_high_perf` and offer
`sr_low_cost` as the alternative. The separate VoIP-only profiles retain their
FD/VoIP choices. If a copied FULL YAML overrides the initial mode or selector
options with FD values, remove that override or replace it with the intended
SR mode when adopting the current preset. The DSP and selector use the same
initial setting, including a restored SR choice where restoration is enabled.

Audio Stack's positive **Mic Gain** is now a constant post-processor gain
instead of an automatic ALC. Existing saved values are retained, but weak
speech following quiet input can arrive at a higher level than in older
firmware. Check restored positive gains with speech and playback, and reduce
the value if the output clips. A 0-dB setting adds no software boost.
Hardware PGA and echo-reference calibration remain separate controls; keep the
values supplied for your board instead of copying another device's tuning.

See [Audio Stack tuning](https://github.com/n-IA-hane/esphome-audio-stack/blob/main/docs/AUDIO_TUNING.md)
and the [Box V2 calibration](WAVESHARE_V2_PROCESSING.md#one-physical-calibration-for-this-board).

## Development firmware: ESPHome 2026.10 and music pairing

The 2026.10 firmware transition raised the builder minimum from ESPHome
2026.9 to 2026.10. Maintained recipes use the builder specified above.

Sendspin now uses the protocol library selected by ESPHome 2026.10 (0.9.3).
Update Music Assistant to **2.10.7 or newer** first. After the firmware upgrade,
complete **Setup** for each speaker in Music Assistant and use its native PIN
pairing flow. The device exposes **Sendspin Confirm Pairing**, **Sendspin Cancel
Pairing** and **Sendspin Pairing Code** through HA. The default native unpaired
access policy is unchanged; pairing does not require disabling encryption or
using a shared hardcoded PIN. For paired-server-only access add
`sendspin: {unpaired_access: false}` to your configuration.

See [the pairing steps](../packages/README.md#pair-sendspin-with-music-assistant).
A normal reboot retains the native device identity and pairing. Flash erasure
or a factory reset can require a new pairing; updating HACS alone does not
replace ESP firmware.

## Development firmware: retired speaker fork

The local `speaker` provider, including its legacy media player, has been
removed. Maintained profiles use ESPHome's native speaker interface and the
source-based `speaker_source` player. The Spotpear phone-only ringtone also
uses the local-file source now, keeping its existing sound, volume and call
state controls.

For custom YAMLs:

1. Remove `speaker` from any `external_components` entry pointing to this
   repository. Keep other components in that entry, or remove the entry if
   its component list becomes empty. Keep the actual `speaker:` hardware,
   mixer and resampler configuration.
2. Remove the fork-only `pause_releases_pipeline` option. ESPHome's native
   `platform: speaker` media player remains available, but its normal pause
   behavior keeps the playback pipeline. The removed pause-release behavior
   is not silently reproduced by the native player.
3. To adopt the maintained source-based path, start from the current board
   profile and its player/source packages. Do not only rename the platform:
   local files are `audio_file` assets played through `audio-file://` URLs,
   and sources belong to the corresponding player pipeline.

This removes a copied ESPHome component, not ESP Audio Stack or echo
cancellation. Updating HA alone does not change installed ESP firmware.

## Development firmware: new device packages

**For this firmware update, start again from the current YAML for your exact
board and carry over your settings.** The shared packages have been reorganized:
maintained profiles now select one `packages/devices/` entrypoint and one
`firmware_features` list. Updating a handful of includes in an old FULL YAML can
leave duplicate players, controls or callbacks alongside the new composition.

This is a firmware configuration migration, separate from updating VoIP Stack
through HACS. It does not require deleting the HA integration, its phones or
your working device. The 2026.11.0 firmware uses coordinated packages and
component sources from `main`. Use the source references published with your
selected release.

### Choose FULL or standalone VoIP-only

Start from `yamls/full-experience/` for Assist, wake word, music and telephone
features coordinated by Runtime Controller. For a standalone telephone, use the
matching entrypoint under `yamls/voip-only/`. Those profiles use VoIP Stack's
native callbacks for phone state, optional ringtone, LEDs and display controls.
They do not include Runtime Controller.

Changing a FULL profile to `firmware_features: [voip]` changes its selected
features while retaining the FULL architecture. Choose a VoIP-only entrypoint
when you want the standalone phone architecture.

For generic ESP32-S3 devices with a native DVP JPEG camera:

| Profile | Entrypoint | Application lifecycle |
| --- | --- | --- |
| FULL Audio + Video | [`generic-s3-full-aec-camera.yaml`](../yamls/full-experience/single-bus/generic-s3-full-aec-camera.yaml) | Runtime Controller with the selected Assist, media and phone features |
| VoIP-only + camera | [`generic-s3-voip-camera.yaml`](../yamls/voip-only/single-bus/generic-s3-voip-camera.yaml) | VoIP Stack callbacks, without Runtime Controller |

Both examples expose board memory, microphone/amplifier wiring and camera GPIOs
through substitutions. The reference wiring is for Freenove FNK0085 N8R8; select
values for your actual board. S3 supports camera video transmission, without
rendering the remote video on an S3 display. Supported P4 video profiles retain
camera transmission and remote-video rendering. Audio is bidirectional when
the device includes both a microphone and a speaker.

### Migrate a copied device YAML

1. Keep your old YAML and secrets for comparison. Select the current equivalent
   from the [device catalog](../packages/DEVICE_CATALOG.md), including the correct
   board revision, AEC/AFE/native backend and, for P4 video, JPEG or H.264 profile.
2. Transfer your existing device `name`, friendly name, Wi-Fi/network settings,
   API encryption, OTA authentication and secret references. Keep credentials in
   your private `secrets.yaml`. Preserve custom GPIOs only where they match your
   actual wiring; do not copy a different board's pin map.
3. Edit the new YAML's **existing** `firmware_features` list. Preserve your intended
   choices, such as no Sendspin or no display. Do not add another list in an
   overlay: ESPHome concatenates package lists. Feature selection does not
   change the chosen AFE/AEC/native backend.
4. Transfer custom settings and automations individually, using substitutions
   or extensions of the existing IDs. Keep wanted call settings, static contacts,
   wake-word models, gain/volume preferences and UI customizations. Compare each
   with the new package before adding it; its equivalent may already be supplied.
5. Keep **one device package**. Do not copy the old FULL preset, entire player,
   mixer or repeated voice/call callbacks on top of it. Leaf includes remain for
   legacy/custom builds with their documented prerequisites, not as additional
   full presets for a migrated device.
6. Keep package, component and asset references coordinated. Validate and compile
   the result with ESPHome, check image size against the actual OTA slot, then
   install it. A changed partition layout needs an appropriate full serial flash;
   an ordinary OTA application update does not migrate partitions.
7. Check the device's selected functions: call in and out, hang up and redial,
   invoke Assist, play and stop media, and check the display/LED after each action.
   Test only functions your profile includes, then their intended combinations.

Use only the selectors exposed by the chosen example. If it provides
`audio_processor`, `mic_mix` or `voip_transport`, edit those substitutions rather
than adding another audio backend or transport package. Fixed-backend profiles
retain their stated backend. Spotpear FULL now opens the keypad from the
icon above Contacts. Vertical swipes move through Assist, Contacts and
Options. BOX V2 FULL keeps Keypad between Contacts and Options. Both skip
unavailable pages and stop at the ends. The Options body scrolls independently
of page navigation. The experimental first-generation round layout retains its own
navigation adapter.

To inspect the resolved configuration with its packages expanded, run:

```sh
esphome config your-device.yaml
```

This recommendation does not mean that every existing leaf include was removed.
It gives a clean starting point for the new composition while preserving your
device identity and preferences. The [progressive examples](../packages/README.md#work-through-a-full-profile)
show small feature changes before custom board or runtime work. The Generic
4 MB Full Lite default still excludes Sendspin; historical build sizes are not
guarantees for the new libraries.

## 2026.10.3-dev: PBX functions available by default

Global parking and voicemail enable switches have been removed. Reconfigure
now offers General settings, Call parking and Voicemail voice separately. Basic
installation needs no TTS provider. Existing custom numbers, timers, media,
voices, mailbox settings and recordings are preserved. No mailbox is created
and no forwarding rule is added by the migration. Per-phone mailbox removal
remains an explicit destructive operation.

This deliberately changes a previous global `enabled: false`: those application
switches are removed rather than preserved as hidden disable flags. Application
availability does not create mailboxes or start call recording. Review feature
codes and each phone's resource/routing settings when migrating an installation
that previously disabled parking or voicemail globally.

Parking defaults to access 700 and slots 701-720. Previously disabled feature
codes become available where they do not conflict with existing destinations.
Conflicting routes are preserved and reported in Repairs; correct the feature
configuration or the conflicting destination before using those codes. Existing
automation service names and entity identities are unchanged.

## 2026.10.3-dev: disabling a phone's mailbox deletes it

**Enable mailbox** now controls whether that phone has a mailbox. Explicitly
turning it off from the card, phone configuration or `set_voicemail_settings`
action permanently deletes its messages, files, PIN and mailbox settings.
Turning it on again creates an empty mailbox. Omitted action fields keep their
current values. Updating, restarting or taking a phone offline does not delete
mailboxes, including mailboxes disabled by an older build. Separate conversation
recordings and other phones' mailboxes are preserved.

## PBX development branch: separate SIP trunk entries

The updated `v2026.11.0` preview changes where trunks are configured.
Older builds with the same version label used the former single-trunk flow.

Previously, a single trunk was configured in the main VoIP Stack setup or
reconfiguration flow. Now open **Settings > Devices & services > VoIP Stack**,
then the integration's **three-dot menu > Add SIP trunk**. Each line has a named
subentry, a device and a readiness entity. Edit an existing line using the
configuration control beside that trunk. Do not create a template entity.

- An enabled legacy trunk is migrated automatically to a **SIP trunk** entry,
  retaining its connection settings, credentials, incoming routing and outgoing
  default. A disabled, unused legacy trunk is not turned into a new active line.
- Do not delete the integration or recreate the working trunk to migrate it.
- Check the migrated line's readiness entity and receiving destination. If your
  dashboards or automations refer to the former trunk status entity, select the
  current entity on the named trunk device; do not assume its entity ID.
- The first newly added line becomes the outgoing default. With several lines,
  a call's explicit choice takes precedence over the phone preference and then
  the integration default.
- Deleting the default leaves no default selected. HA Repairs asks you to choose
  one; the integration does not silently switch to another provider.
- Reload dashboard pages or reopen Companion after updating to load the matching
  card code. Updating HA does not update ESP firmware.

The [illustrated walkthrough](PBX_WORKFLOWS.md) explains voicemail, phone routing,
parking, pickup and recording alongside the new trunk setup.

## 2026.10.3-dev: implicit automation call selection

Outgoing Automation sequences no longer require response variables or call IDs.
Speak, Play audio and Hang up select the unique outgoing call owned by that HA
execution. Explicit call references remain supported.

For safety, Hang up without a phone or call now requires either a native VoIP
trigger or that execution's unique outgoing Automation call. It does not fall
back to the preferred phone. If an existing manual or unrelated automation
relied on that fallback, select its intended phone in the action.

## 2026.10.3-dev: native Companion prototype archived

The experimental dashboard-menu composer and native Companion phone endpoints
are no longer included. Existing experimental Companion phone subentries are
removed during migration. Official mobile_app registrations and notifications,
normal dashboard phones, SIP accounts and ESPHome devices are preserved.
Update any automations that explicitly targeted a retired native-app phone.

The prototype is preserved on the
[`archive/companion-native-calls-prototype-20261004` branch](https://github.com/n-IA-hane/esphome-intercom/tree/archive/companion-native-calls-prototype-20261004).
It is historical design material, not a supported installation. Future work
will depend on the official Core, Companion and frontend APIs. Reload the
dashboard or restart the Companion app after updating to discard the old menu.

## 2026.10.1: coordinated firmware sources

The HA update does not require an ESP firmware update. When adopting the new
maintained firmware YAMLs, update their component sources together: ESP VoIP
Stack 2026.10.1, Runtime Controller 2026.10.1 and Audio Stack 2026.10.2.
They are available from the corresponding `main` branches.

Shared packages use the new `voip_stack.is_active` condition, so combining them
with an older ESP VoIP component fails validation. The Waveshare 1.85C-BOX V2
FULL profile also requires the included experimental MWW core-affinity component
and the new AFE output path. Start from its maintained V2 YAML.

ESPHome 2026.9.0 remains the minimum; newer releases are not excluded.

## 2026.10.0: coordinated update and call automations

HA and ESP firmware do not need matching version numbers for this release.
Installing the HACS update does not by itself require reflashing working ESPs.
We recommend rebuilding from an updated maintained YAML, particularly for
Generic S3 devices, to receive the scheduling and package improvements.

When rebuilding the updated profiles, use ESP VoIP Stack 2026.10.0, Runtime
Controller 2026.10.0 and Audio Stack 2026.10.1. The new Audio Diagnostics button
requires the latter; Audio Stack 2026.10.0 does not expose that action. Update
component sources together when adopting new shared firmware packages.

Home Assistant 2026.7.0 or newer is required for the native automation interface.
ESPHome 2026.9.0 is the firmware minimum, not an exact-version pin.

Phonebook as dialplan remains the default. Automations as dialplan adds overrides;
users do not need automations to make ordinary calls. Existing event/state rules
remain available. When migrating a rule to a native VoIP trigger, disable its old
equivalent to avoid handling the same call twice. Use the
[cookbook migration instructions](AUTOMATION_DIALPLAN.md#move-existing-automations-gradually).

Integration setup migrates supported stored settings and contacts. It cannot
rewrite copied firmware YAMLs or user-authored automations. Back up those files
and your HA configuration before updating. A previous HACS archive alone does not
undo a config-entry migration; restore the matching HA backup if rolling back.

## 2026.10.0: modular runtime controller packages

Requires ESPHome 2026.9.0 or newer. Update the firmware packages from the Intercom
repository together with the Runtime Controller component, and review the
[package guide](../packages/README.md). This does not require matching HA and ESP
firmware version numbers.

- VA controls no longer include telephone buttons. Add `voip/call_buttons.yaml`
  when desired; the full preset includes them.
- MWW callbacks and controls are separate from VA. Full presets select both.
- Native media/Wi-Fi/mute listeners replace redundant state-forwarding callbacks.
  Unsupported `observe.voice_assistant` and `observe.micro_wake_word` keys must be
  removed; shared official callbacks provide those integrations.
- `runtime/ha_connectivity.yaml` no longer exposes diagnostic API actions. Add
  `diagnostics/runtime.yaml` explicitly when needed.
- Sendspin now uses the official ESPHome provider. Custom inline Sendspin
  configurations need no compatibility adapter; use `media_player/sendspin.yaml`
  for the shared configuration. The legacy `media_player/sendspin_compat.yaml`
  include remains harmless but can be removed.
- HTTP playback, local-file announcements and Sendspin can be selected separately.
  Existing full media presets still compose the complete feature set.
- Shared LVGL projection owns the voice phase and restores the mode preceding a
  call. Do not duplicate phase assignments in TTS content callbacks.

The reducer updates all bound state values before output callbacks run.
An event sent from inside a callback is processed after that callback returns;
custom code must not expect the second event's result immediately.

For a device without VoIP, LED or display, use the base runtime package and
only the adapters it needs. The full preset deliberately includes all its
bindings. See the [runtime package selection guide](https://github.com/n-IA-hane/esphome-runtime-controller/blob/main/MIGRATION.md#choose-packages).


Read every section newer than the stable version currently installed before
upgrading. VoIP Stack is maintained by one person and may deliberately replace
an earlier development contract instead of carrying two parallel APIs. The
config-entry migration preserves supported persisted settings, but copied card
YAML and automations cannot be migrated by Home Assistant automatically.

## 2026.10.0: Audio Stack dependency and TDM layout

Audio Stack now uses Espressif `esp_codec_dev` **2.0.0-beta5**. This is an
upstream prerelease selected by the component. If your custom build overrides
the codec library with a 1.x version, remove that override before rebuilding;
the backend now uses the 2.x API. Maintained YAMLs require no manual dependency
changes. Rebuild and upload firmware to receive the update.

The TDM memory optimization does **not** require renumbering YAML slots:
`tdm_mic_slots`, `tdm_ref_slot`, `tdm_tx_slot` and diagnostic slot-level sensors
still refer to physical bus positions. Keep `tdm_total_slots` matched to the
hardware frame, even when only some slots are selected for capture or playback.

An explicit AFE `input_format: MMNR` remains valid. Its `N` is processor
padding, not an extra microphone or a requirement to capture an unused bus
slot. Omitting the override selects `MR` for one microphone and `MMR` for two.
The public ESPHome microphone and speaker interfaces are unchanged.

See the [Audio Stack upgrade notes](https://github.com/n-IA-hane/esphome-audio-stack/blob/main/README.md#upgrading-to-2026100)
for details. These audio changes do not require adding VoIP or declaring an
unused speaker or microphone.

## 2026.10.0: native ESP phone integration

VoIP discovery, call actions and phonebook delivery are now built into the ESP
component. Start from an updated [maintained YAML](../yamls), or comment out
or remove the old VoIP HA package entries before compiling, and enable
`custom_services: true` in the existing `api:` block. Old package paths fail
configuration validation with an explanatory message.

Do not remove hardware, audio, display or ringtone packages. Full profiles
retain their runtime connectivity package. The [migration guide](ESP_ENTITY_SURFACE.md)
lists the retired packages, replacement configuration and how to preserve your
routing preference. Existing entity and action names are retained.

## 2026.10.0: ESPHome 2026.9.0 for maintained firmware profiles

Update ESPHome to at least **2026.9.0** before compiling the current project
YAMLs. Updating only the Home Assistant integration does not require an
immediate firmware rebuild.

For copied custom YAMLs, remove `spi` and `audio_http` from external-component
lists that point to this repository. Both now come from ESPHome. Keep
`persistent_ring_buffer` settings unchanged. Where the old SPI fork was used
for the Spotpear display, set `psram_dma: true` on the `mipi_spi` display itself.

Include `packages/audio/http_media_codecs.yaml` for HTTP playback. It selects
MP3/WAV codecs. Maintained packages use the official HTTP source
and decoder behavior; the former `audio_http_compat` adapter is retired.
The retired `audio_http` directory is no longer an external component source.

## 2026.9.0: upgrade checklist

If you use only the standard HACS integration and its visual card editor, the
upgrade is mostly automatic. The manual steps below apply when you copied an
ESPHome YAML, wrote card YAML by hand, created VoIP Stack automations or built a
custom frontend against the development API.

1. Update VoIP Stack through HACS and restart Home Assistant.
2. Open Reconfigure once and review trunk, incoming-routing and video options.
3. Open every browser client card and confirm its selected Home Assistant phone
   Device. Clear the browser or Companion app cache after the update.
4. Rebuild ESPHome phones from the current YAMLs. The maintained YAMLs now use
   the stable `main` branches of every coordinated component repository.
5. Apply the relevant migration sections below if upgrading directly from
   `2026.8.0`.

Home Assistant migrates supported integration settings automatically. It cannot
rewrite files and configuration that live outside the integration, including a
copied P4 YAML, hand-written dashboard YAML, automations and custom frontend
code. Those are the items described below.

## 2026.9.0: P4 full profile renamed for SIP video

The P4 full landscape profile now includes bidirectional SIP video over JPEG,
in addition to AFE, micro wake word, Voice Assistant, media playback and its
native Home Assistant camera entity. The filename now identifies it as a
videophone.

Replace:

```text
yamls/full-experience/single-bus/waveshare-p4-touch-full-afe-landscape.yaml
```

with:

```text
yamls/full-experience/single-bus/waveshare-p4-touch-full-afe-landscape-videophone-jpeg.yaml
```

The ESPHome node name and entity identities are unchanged. Only the example
YAML filename and references to it must be updated. If your own YAML imports
the old file, change that import to the new filename. You do not need to delete
the ESPHome device or recreate its Home Assistant entities.

## 2026.9.0: phone actions and cards use device identifiers only

This section matters only if you wrote card YAML, automations or custom frontend
code by hand. The visual card editor writes the new format for you.

Each Home Assistant phone is now selected by its real Home Assistant Device ID.
The old synthetic browser selector (listed in the upgrade map) and the old card field
`endpoint_id` are no longer accepted as configuration.

For every browser client card, open the card editor and select the Home
Assistant phone that the card represents. Saving the editor replaces the old
selector with `device_id`. If no phone is selected, VoIP Stack uses the
preferred Home Assistant phone configured in the integration, or the only
compatible phone when there is no ambiguity.

Update copied automations so `device_id` contains the real Home Assistant
Device Registry ID of the local phone. `endpoint_id` remains visible in call
state and WebSocket snapshots for internal session and media correlation, but
it is not accepted as user configuration.

If an automation only starts a call and does not read the action response, no
response change is required. If it reads that response, use schema version 2:

- read the selected phone from `phone.device_id`, `phone.kind` and
  `phone.name`;
- read the call from `call.call_id`, `call.state` and `call.destination`.

The duplicate top-level response fields `device_id`, `endpoint_id`, `call_id`
and `destination` were removed.

ESPHome phones controlled from Home Assistant must expose the explicit
`start_call`, `answer_call`, `decline_call` and `hangup_call` native API
actions provided by the current `packages/voip/ha_phone.yaml`. VoIP Stack no
longer treats call/decline buttons as remote-control actions and no longer
uses `decline_call` as a substitute for hangup. Rebuild and flash custom
firmware that included only the older entity package.

The remaining changes in this section apply only to custom frontends, not to
the bundled card. Custom frontends must use the current scoped
`voip_stack/subscribe_account_state` WebSocket request. The card no longer
retries the older unscoped subscription when the server rejects that request.

Video WebSocket negotiation now exposes codec parameters only inside the
directional `send` and `receive` objects. Custom clients must stop reading the
former flat `codec`, `encoding`, `clock_rate`, `payload_type` and `fmtp`
aliases from the negotiation root.

Account state events must include `endpoint_id` or `device_id`. The frontend
no longer guesses a phone for an endpoint-less event from the subscription
that delivered it.

The historical Home Assistant phone now uses the same translated, Device-owned
call-state entity as every other browser phone. Existing installations retain
their Entity Registry ID, which may still be
`sensor.voip_stack_call_state`; new installations receive an ID from Home
Assistant. Select the `Call state` entity from the phone Device instead of
constructing or hardcoding its entity ID.

## 2026.8.0: upgrade checklist

1. Read the `2026.8.0` sections below and the
   [`2026.8.0` release notes](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.8.0).
2. Update VoIP Stack, restart Home Assistant and open **Reconfigure** once.
   Confirm the incoming-routing, Assist and SIP-video choices.
3. Open every additional phone under **VoIP Stack > Add phone** and verify its
   extension, groups, DND and video options.
4. Update copied automations to the service and routing contracts below.
5. Hard-refresh every browser or Companion WebView that loads the Lovelace
   card. An old JavaScript module cannot safely drive the new backend.

Do not delete and recreate the integration merely to perform this upgrade.
Config entry version 3 migrated the historical Home Assistant phone and its
persisted DND, extension and group settings into a phone subentry. Version 5
removes its special default behavior. A new installation creates one ordinary
browser phone named from the Home Assistant location, and that phone can be
renamed or removed like any other. Existing local SIP registrar accounts are
also converted into phone subentries.

## 2026.8.0: every logical phone is a separate Home Assistant device

The former single SIP account model is now a collection of native config
subentries and Devices. Browser phones and standard SIP accounts are created with
**Settings > Devices & services > VoIP Stack > Add phone**.

Each phone owns its call state, DND, extension, groups and video settings.
Standard SIP accounts additionally own their unregistered-endpoint policy.
Consequently:

- bind each browser client card to the intended phone Device;
- trigger room-specific automations from that phone's own call-state Sensor or
  call Event Entity;
- do not assume that the aggregate `event.voip_stack_call` identifies one
  particular room phone;
- do not use browser-card presence as the definition of whether a logical
  phone exists. An offline browser phone may still ring logically so that
  timeout and forwarding automations can run.

Every phone receives its Device-owned entity IDs from Home Assistant. Select
entities from the Device instead of constructing an ID from the phone name.

Card YAML contains only `device_id`. The backend supplies the internal
`endpoint_id` in runtime snapshots when the frontend needs to correlate media
with a call.

## 2026.8.0: one Home Assistant call-action vocabulary

Home Assistant actions now use `destination` as the only call destination
field. Replace `target:` or `call:` inside `voip_stack.call`,
`voip_stack.forward` and `voip_stack.route` action data with `destination:`.
Phone actions now use `device_id` as their only optional phone selector;
remove `endpoint_id`, `entity_id`, `source`, `source_device_id`, `source_name`,
`name` and `friendly_name` from action data. Internal endpoint/entity IDs
remain available in state and events for correlation.

Before:

```yaml
- action: voip_stack.call
  data:
    target: Kitchen
```

After:

```yaml
- action: voip_stack.call
  data:
    destination: Kitchen
```

`destination` is resolved by the central phonebook; no Device ID is needed to
identify Kitchen. The optional `device_id` selects the **local calling phone**,
not the remote destination. For example, add the Device ID of a Reception
browser phone when Reception must place the call:

```yaml
- action: voip_stack.call
  data:
    destination: Kitchen
    device_id: <reception_phone_device_id>
```

Omit `device_id` only when a preferred phone is configured or exactly one
compatible phone exists. An ambiguous request fails explicitly. This same
local-phone selector rule applies to `answer`, `decline`, `hangup`, `forward`,
`set_dnd` and `set_account_settings`. `call_id` remains an optional flat
action field when one of several concurrent calls must be selected;
**Advanced options** is only how the automation editor groups that field
visually.

The duplicate `voip_stack.export_accounts` action was removed; use the
identical `voip_stack.list_accounts` response action. These development-only
aliases were removed before the stable release so the automation editor and
API expose one predictable path. The retired browser-start WebSocket command
listed in the upgrade map was also removed: cards and
clients must use the standard Home Assistant `call_service` command with the
`voip_stack.call` action.

## 2026.8.0: incoming trunk routing is explicit

Reconfigure the integration and choose one incoming-routing mode:

- **Route immediately** sends the call to the configured fallback destination
  without pre-answering it for digit collection.
- **Collect extension with DTMF** pre-answers the trunk leg and collects
  negotiated RFC 4733 `telephone-event` or compatible SIP INFO digits. An
  explicit valid extension is authoritative. An unknown explicit extension
  fails instead of silently ringing the fallback.

Existing entries migrate without changing their effective mode: an enabled,
non-zero legacy DTMF timeout becomes DTMF mode; every other configuration
becomes Direct mode. Experimental automation overrides are always disabled by
the migration and must be enabled deliberately.

When automation routing is enabled, `route_requested` is a bounded initial
decision point. Use:

```yaml
- action: voip_stack.select_inbound_destination
  data:
    destination: Home ring group
```

Do not use `voip_stack.forward` for that initial decision. `forward` moves an
already delivered ringing or connected HA-owned call. `voip_stack.route` is
the advanced low-level decision action and is not the ordinary phonebook
route.

In Direct mode the decision occurs before the fallback. In DTMF mode it occurs
only when no digits were entered. If no automation acts within the window, the
configured fallback remains authoritative.

Routing a group now re-enters the canonical PBX dispatcher: eligible members
ring in parallel, the first answer wins, losing legs are cancelled and the
originating endpoint is excluded when it belongs to the destination group.
Automations that previously expanded a group themselves should select the
group name instead.

## 2026.8.0: use phone-scoped state for phone-scoped automations

`event.voip_stack_call` is the aggregate PBX-wide Event Entity and is the
correct trigger for `route_requested`. Each integration-owned phone also has a
scoped call Event Entity and durable call-state Sensor. Use the scoped Sensor
for rules such as "Casa has been ringing for 30 seconds": the selected entity,
not the word `ringing`, determines which phone owns the automation.

Call state and event attributes now expose:

- `direction`: `incoming` or `outgoing` from the selected phone's perspective;
- `ingress` and `origin`: `trunk` for a provider/PBX call or `extension` for a
  call originating from a local ESP, browser phone or registered SIP endpoint;
- `scope`: internal state ownership, not the transport source.

A phone in `ringing` is already receiving a call, so an additional
`direction: incoming` condition is redundant. Use an `ingress: trunk`
condition when a no-answer rule must apply only to external PBX/provider
calls. Replace route-source filters based on `scope` or internal owner IDs with
`ingress`.

## 2026.8.0: SIP account secrets are returned, not broadcast

Local-account and phonebook export actions are administrator-only when invoked
by an authenticated user. Internal Home Assistant automations remain allowed
where documented.

`voip_stack.create_account` no longer publishes a generated password in a
persistent notification or call event. When Home Assistant generates the
password, it is returned once in that administrator action response. A
user-supplied password is preserved but never echoed. Likewise,
`voip_stack.rotate_account_password` returns the replacement once, and
`voip_stack.list_accounts` returns account metadata without passwords.

If an old script waited for `sip_account_created`,
`sip_account_password_rotated`, `list_accounts` or `export_accounts` call
events, replace that flow with an action response. Save a generated or rotated
password immediately; it cannot be recovered later and must instead be
rotated again.

## 2026.8.0: optional ESPHome entities are explicit platforms

The ESPHome `voip_stack` core no longer accepts `auto_entities`. ESPHome's
upstream contribution rules prohibit using `AUTO_LOAD` for primary entity
platforms such as `switch`, `number`, `button`, `text` and `text_sensor`.
Declare the required `platform: voip_stack` entities explicitly, or include
`packages/voip/auto_entities.yaml` in maintained full-duplex configurations.
Configurations that do not need those entities now compile without declaring
empty platform sections.

## 2026.7.1: contract updates

The stable `2026.7.0` migration below remains the main breaking change.
`2026.7.1` additionally makes several previously implicit
contracts explicit. Review them before upgrading an older custom YAML,
automation, SIP client or card fork.

- **ESP contact schema.** Structured ESP `static_contacts` and
  `voip_stack.add_contact` entries use `name`, optional `ip`, `port`,
  `rtp_port` and `transport`. `address`, `sip_uri`, `extension`, `number`,
  groups and media metadata are HA central-phonebook fields.
- **No inbound phonebook allowlist.** An unknown or unregistered SIP peer with
  network reachability can call HA or an ESP. Normal destination, busy/DND and
  SDP checks still apply. Enforce caller admission at a firewall, VLAN, VPN or
  SBC boundary when required.
- **Constrained in-dialog renegotiation.** ESP endpoints still return `488 Not
  Acceptable Here` for media-changing re-INVITEs. Direct HA browser dialogs
  accept compatible peer-initiated UPDATE/re-INVITE changes, including
  hold/resume, RTP endpoint changes and video add/remove. An audio-only
  SIP-to-SIP bridge may add video through a paired destination re-INVITE and a
  direct or transcoded relay. HA does not initiate an unsolicited media change.
  A rejected offer leaves the previous media/dialog active.
- **DTMF route input.** The trunk digit router accepts RTP `telephone-event`
  and compatible legacy SIP INFO DTMF. It does not decode acoustic in-band tones from
  the call audio.
- **Processor bypass semantics.** When the configured audio processor is
  enabled, unavailable processed output fails closed to silence. Disabling the
  parent AEC switch explicitly publishes converted raw microphone audio on the
  same public microphone surface.
- **Software-AEC reference lifecycle.** Maintained generic single- and dual-bus
  profiles now default to `aec_reference: previous_frame`. The optional
  `ring_buffer` mode remains supported, but its reference is session-scoped: it
  is cleared when the first microphone consumer starts and when the last one
  stops, and it is not filled while no microphone consumer exists. Custom code
  must not treat old speaker samples as a reference for a later call.
- **Bounded reentrant runtime events.** Runtime-controller events/actions
  created during a drain stay queued for the next main-loop turn. Custom
  automations must not depend on an unbounded synchronous self-trigger chain.
- **Plaintext local media boundary.** ESP SIP is UDP/TCP without TLS and RTP is
  UDP without SRTP. Do not expose an ESP listener directly to an untrusted
  network.

The full change and validation summary is in the
[`2026.7.1` release](https://github.com/n-IA-hane/esphome-intercom/releases/tag/v2026.7.1).

## 2026.7.0: ESPHome devices are SIP phones now

This release is the SIP/VoIP migration. It is not a small protocol tweak and it
is intentionally not backward compatible with the retired project-specific
call-control path.

The practical change:

- ESP `voip_stack` devices are now SIP phones.
- Home Assistant `voip_stack` provides SIP accounts, dial-plan authority,
  SIP router/B2BUA, RTP bridge/resampler and optional SIP trunk client.
- The Home Assistant integration domain and services are `voip_stack.*`.
  Existing automations that used older development names must be updated.
- Older development installs used the Home Assistant domains `intercom_native`
  or `homeassistant_voip_stack`. The HACS repository now exposes only
  `custom_components/voip_stack`; remove old test config entries and stale
  old-domain folders before adding the current VoIP Stack integration.
- Home Assistant no longer exposes local SIP transport toggles. Configure ports
  and optional features, not listener modes.
- VoIP Stack supports Home Assistant's native Reconfigure action. You no longer
  need to remove and re-add the integration to change ports, debug mode,
  local SIP registrar support, Assist intents or optional trunk settings.
- Standard softphones can register to Home Assistant as local SIP accounts and
  become phonebook contacts.
- Local SIP account services now describe generic SIP endpoint accounts, not
  only "softphones". Real VoIP phones, ATAs, baresip, pjsua, Zoiper and Linphone
  all use the same account model.
- Home Assistant can register one provider/PBX trunk, so ESPs and the HA
  softphone can make and receive external calls without requiring Asterisk next
  to the integration.
- The shared phonebook is now a SIP dial plan: explicit `sip:name@host` /
  `name@host` routes go direct, known local endpoints can be bridged by HA, and
  external numbers can use the trunk when configured.
- Phonebook `extension` values are the internal dial-plan aliases. Static DTMF
  route maps are not a second routing table; inbound DTMF and numeric local
  calls resolve against roster extensions.
- SIP call reasons are surfaced to ESP displays, HA state and cards: busy, DND,
  declined, cancelled, timeout, media-incompatible, transport-unreachable and
  route errors are no longer hidden behind the old intercom FSM.
- The reusable ESP audio backend has moved out of this repository. If you are
  looking for `esp_audio_stack`, `esp_aec` or `esp_afe`, use the dedicated
  [`esphome-audio-stack`](https://github.com/n-IA-hane/esphome-audio-stack)
  repository. This repository now consumes it as the audio engine for full
  voice/VoIP products.

Migration impact:

- Rebuild ESP firmware from the maintained 2026.7.0 YAMLs or update custom
  YAMLs to the SIP `voip_stack` contract.
- Update custom `external_components` entries that previously pointed at this
  repository for `esp_audio_stack`, `esp_aec` or `esp_afe`; those components now
  resolve from `github://n-IA-hane/esphome-audio-stack@main`.
- `transport: udp|tcp` still exists in ESP YAML, but it means SIP signaling
  transport only. RTP media is UDP.
- ESP devices do not REGISTER to a provider/PBX and do not require SIP auth.
  Provider/PBX registration belongs to Home Assistant's optional trunk client.
- The old ESP-only network scanning/discovery path is gone. Use explicit SIP
  URIs, ESP `static_contacts` entries or the HA-managed roster.
- The old project-specific VoIP call-control protocol is not a fallback.
- ESP group membership is not packed into the endpoint sensor anymore. The
  endpoint sensor stays short and stable; group membership is read from optional
  sibling ESPHome entities (`voip_ring_groups`, `voip_conference_groups` and
  `voip_conference_ring`) when those entities are exposed by the HA integration
  package.
- `voip_stack:` alone is only the ESP SIP/RTP engine. HA discovery, mirror-card
  state, group membership and phonebook synchronization require the maintained
  `packages/voip/ha_integration.yaml` entity surface or equivalent manual
  `platform: voip_stack` entities.

## 2026.7.0: SIP behavior

Version 2026.7.0 introduced the SIP architecture and these migration requirements:

- ESP `voip_stack` is a SIP phone. `transport: udp|tcp` means SIP signaling
  transport only.
- HA `voip_stack` provides SIP accounts, dial-plan authority, SIP/RTP
  bridge and optional SIP trunk endpoint. Only trunk/provider transport remains
  configurable.
- The retired proprietary intercom protocol is not a compatibility layer.
- ESP discovery/scanning between standalone peers is not a functional
  primitive. Use explicit SIP URIs, ESP `static_contacts` entries or the HA
  roster.
- Cards mirror their owner. HA cards mirror SIP account state. ESP cards mirror
  ESPHome entities and controls.
- Optional HA trunk support is disabled by default. If disabled, no provider
  registration, external route or DTMF routing path starts.
- Inbound trunk routing uses standard SIP plus RFC2833/telephone-event DTMF to
  select local phonebook targets.

## 2026.7.0: source-based full media path and native 48 kHz VoIP presets

`2026.7.0` introduces the new full-experience audio/media path and
Sendspin/Music Assistant integration.

Maintained full-experience YAMLs now use ESPHome's `speaker_source` media
player path. Media, announcements, timer sounds, local audio files and optional
Sendspin streams enter one media player and then flow through the existing
mixer. VoIP call audio still has its own mixer source and keeps priority through the
existing call-state logic. Custom YAMLs copied from older full-experience files
should migrate away from `platform: speaker` media-player blocks and local
`files:` entries toward `media_source` plus `media_player.play_media` with
`audio-file://...` URLs.

Maintained non-native full-experience YAMLs now use the generic `runtime_controller`
component for runtime state arbitration. Custom full-experience YAMLs copied
from older releases should migrate away from `update_status`,
`timer_ringing`, local VA pending flags and callback-local LED/display/ducking
decisions. The new pattern is: callbacks send `runtime_controller.event`, the reducer
sets activities, and policies drive LED/display/audio/timer outputs from one
committed snapshot.

Voice Assistant response state is now tied to TTS/media-player announcement
lifecycle callbacks through `runtime_controller`. Slow local TTS backends can
exceed ESPHome's historical 2-second playback-start watchdog, especially XTTS
running locally. Older development snapshots supplied a configurable local
watchdog. Current profiles use the official Voice Assistant provider and
its native behavior; remove the obsolete `tts_playback_start_timeout` option
when following the native-provider migration above.

Sendspin is included in maintained full-experience profiles as a Music Assistant
media source. It is not required for normal HA media, TTS, timer sounds,
ringtones, Voice Assistant or VoIP calls. WS3, Spotpear and P4 grouped
playback were validated with the shared `speaker_source` path and the
hardware-clocked ESP audio stack timing model.

Native ESPHome voip-only presets now use 48 kHz PCM where the actual
native I2S microphone or speaker path supports it. SIP/TCP profiles may use
larger packet times; SIP/UDP profiles use short packet times such as 10 ms so
48 kHz/s16/mono remains below the default 1200-byte UDP datagram limit.
AFE/AEC-backed profiles keep 16 kHz TX because that is the Espressif AFE/AEC
output format; this is a local branch constraint, not a global SIP media limit.

UDP custom formats are validated against `udp_max_payload` at build time and by
Home Assistant when publishing the phonebook. The default is intentionally
conservative at 1200 bytes per audio frame. If you deliberately run larger LAN
datagrams, set the same larger `udp_max_payload` in the ESPHome YAML and the
VoIP Stack integration options; otherwise use TCP for high-rate, stereo or
32-bit PCM.

ESP endpoint publication now waits for a valid IPv4 address from ESPHome's
network API and republishes on Wi-Fi or Ethernet IP events. Endpoint sensors
should no longer publish incomplete rows before the board has a usable address.

Inbound SIP calls are now treated consistently across SIP/TCP and SIP/UDP: the
callee does not require the caller to be present in its local phonebook. The
phonebook is the outbound dial plan; inbound INVITE already carries caller and
destination identity. This matters for HA SIP bridges, routed subnets, VPN
callers and direct SIP clients. If a custom automation previously assumed that
an unknown inbound caller would be rejected by missing phonebook state, replace
that policy with DND, routing rules or an explicit bridge/service check.

Call-ended UI now preserves the real incoming caller through the terminal
callback before clearing the caller sensor. Device displays and the HA card
should show the peer from the active call, not whichever phonebook contact is
currently selected for the next outbound call.

The SIP account card exposes Auto Answer, DND, Send Camera and browser ringtone
behind an idle-only Options panel. Auto Answer and DND are account settings.
Send Camera and browser ringtone belong to each browser client; camera
permission is also local to that client.

ESP mirror and SIP account Lovelace modes have intentionally separate
semantics. `esp_mirror` mirrors one ESP endpoint and exposes controls from that
ESP's perspective. `sip_account` uses the browser client's microphone, speaker
and camera for the selected SIP account. Both clients can share one account.
Add two cards when you need both client views.

ESP mirror cards now have a keypad/manual target view. This still calls the
mirrored ESP's own `start_call` action; it is not a separate HA-side contact or
number path. The ESP uses its local synced phonebook first and sends unresolved
targets to HA for central dial-plan/trunk/group routing.

Browser audio setup now waits for the browser call-control response and
uses the negotiated TX/RX formats from that response before creating the AudioWorklets.
Custom frontend code that starts microphone/playback worklets before the
control reply should be updated; otherwise ESP -> HA answered calls can use the
wrong frame size when one direction negotiates 48 kHz.

ESP caller playback now applies the negotiated RX speaker format before the
call is activated and re-applies it when the SIP answer confirms the effective
direction formats. Custom ESP integrations that bypass the maintained
`voip_stack` speaker setup must do the same before feeding high-rate PCM to
the local speaker path.

The Lovelace frontend derives ringtone/worklet cache keys from the loaded card
module version instead of a manually bumped audio asset constant. During custom
frontend testing, clear the browser cache or change the card resource URL when
serving files outside the packaged release flow.

Older upgrade notes are kept in their original GitHub release pages. The
sections above track the supported upgrade contracts through `2026.8.0`.


## Account media diagnostics

The native account **Media processing** sensor replaces the private ESP API
`set_pbx_media_diagnostics` and `voip_stack` text sensor type `media_diagnostics`.
The firmware's default diagnostic labels and font are removed. Custom firmware
that wants this information can import the standard Home Assistant sensor and
choose its own presentation; see [Account media processing](MEDIA_PROCESSING.md).
This change does not require a new account or entity migration for existing
call-state, connectivity or control entities.


## Initial phone contact

Replace `use_ha_as_first_contact` with `initial_contact` in custom `voip_stack`
configuration. Shipped packages expose the optional substitution
`voip_initial_contact`; leave it empty for alphabetical selection. Use a public
SIP username, extension/number or URI, not an HA device ID or a display label.
The setting selects a target and does not originate a call. Explicit SIP dialing
does not depend on LDAP completing first.
