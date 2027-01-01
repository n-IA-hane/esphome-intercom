# Reference

## Saved card associations

The administrative `voip_stack.reload_card_associations` action takes no fields.
It reloads saved storage and YAML dashboard declarations without reloading the
PBX or interrupting calls. See [accounts and clients](ACCOUNTS_AND_CLIENTS.md).

## Physical phone provisioning

Administrative actions `voip_stack.provision_phone`,
`voip_stack.get_phone_provisioning_state` and
`voip_stack.rotate_phone_provisioning_token` select a physical phone through
`device_id` or `phone_id`. The state action accepts optional `include_url`
(default `false`) to return its private download URL. The administrative
`voip_stack.refresh_phone_profiles` action takes no fields and refreshes the
catalog while preserving existing profile pins. Provisioning must be enabled.
See the [action reference](SERVICES.md#physical-phone-provisioning) and
[setup guide](PHONE_PROVISIONING.md). A downloaded file is not proof that the
phone applied its settings.

## Group and announcement actions

The membership actions are `voip_stack.set_phone_memberships` (`phone`, `field`,
`value`) and `voip_stack.set_phone_queues` (`phone`, `queues`). They edit the
phone's HA account configuration. Group choices must already exist, and edits
apply while an ESP is offline without writing firmware text entities.

Use `voip_stack.set_queue_agent_state` with `queue`, `phone` and `state` to log
in, pause or log out; optional `reason` records a pause reason until the next
state change. `voip_stack.get_queue_state` returns policy and member
availability. `voip_stack.configure_queue` changes the existing queue's waiting,
ringing, retry, wrap-up and fallback settings. Its additional policy fields are
`strategy` (`ring_all`, `round_robin`, `longest_idle`, `ordered`), `agent_order`
(preferred stable phone identities, without changing membership) and
`auto_pause_after` (`0` disables automatic pause; only consecutive offers that
actually rang and timed out count). Automatic pause records `reason: no_answer`.
The exit destinations `fallback_full`, `fallback_timeout`, `fallback_no_agents`,
`fallback_disabled` and `fallback_removed` inherit the common `fallback` when
empty. More fields decide who can join and wait, add backup operator levels, a
keypad exit and messages for callers. See
[queue examples](GROUPS_AND_QUEUES.md#decide-when-callers-can-enter-and-stay).
These actions do not register or unregister the phone.

`voip_stack.get_queue_activity` accepts `queue` and optional `since`, `until`,
`limit` and `cursor`; it returns Recorder events and `next_cursor` for the next
page with the same queue and window. `voip_stack.get_queue_metrics` accepts
`queue` and optional `since` and `until`; it returns admission-cohort counts,
completed waits and operator workload as of `until`. Both actions require
administrative access and Recorder. Timezone-qualified ISO timestamps default
to the last 24 hours, with a maximum window of 31 days. Activity defaults to
100 events per page, with a maximum of 1000. Recorder retention and event
exclusions apply.

`voip_stack.announce` delivers one TTS message or audio file to `targets` and
returns per-target outcomes. `voip_stack.stop_announcement` accepts the returned
`announcement_id`. See [actions](SERVICES.md#group-membership-operators-and-paging),
[queue setup](GROUPS_AND_QUEUES.md) and [paging](PAGING.md) for complete fields,
defaults and examples.

## ESP `voip_stack`

```yaml
voip_stack:
  id: phone
  microphone: phone_mic
  speaker: phone_speaker
  audio:
    codecs:
      - codec: pcm
        tx:
          - {sample_rate: 16000, frame_ms: 20}
        rx:
          - {sample_rate: 16000, frame_ms: 20}
  extension: "300"
  transport: udp  # SIP signaling transport only; audio is always RTP/UDP.
  sip_port: 5060
  rtp_port: 40000
  static_contacts:
    - name: Kitchen
      ip: 192.168.1.42
      transport: udp
      port: 5060
      rtp_port: 40000
```

Group membership and conference ringing are configured on the SIP PBX account.
For VoIP Stack, use the existing HA group selectors. The former firmware group
options and native group entities are retired; remove them from custom YAML.

### ESP component options

This is an index of commonly used contracts, not a copy of the complete Native
schema. Use the pinned component source for all fields and resource limits.

| Option | Meaning |
| --- | --- |
| `id` | Component ID. Required when an action or entity cannot infer the only `voip_stack` instance. |
| `transport` | SIP signaling transport: `udp` or `tcp`. SIP is implicit; this is not a protocol-family selector and does not move audio to TCP. RTP audio remains UDP. |
| `sip_port` | Local SIP listener port. |
| `rtp_port` | Local RTP media port. |
| `udp_max_payload` | RTP payload budget, default `1200` bytes. The accepted implementation range is `576..1488`; raise it only for a LAN whose MTU was verified. |
| `microphone` / `microphone_source` | Optional TX audio source. Use only one. `microphone_source` adds channel/sample-width selection for a wider native microphone. |
| `speaker` | Optional RX audio sink. Omitting the speaker produces a `mic_only` endpoint; omitting the microphone produces a `speaker_only` endpoint. |
| `audio.codecs` | Required ordered list of explicitly enabled codecs: `pcm`, `g722`, or profile-supported `opus`. Each codec has independent ordered `tx` and `rx` format lists. No codec is inserted implicitly. See [ESP codecs and migration](ESP_AUDIO_CODECS.md). |
| `audio.codecs[].tx` / `.rx` | Up to eight formats per direction in total. Each format declares `sample_rate` and `frame_ms`; `pcm_format` defaults to `s16le` and `channels` to `1`. The PCM boundary rate and RTP clock are distinct for G.722 and Opus. |
| `extension` | Optional internal dial-plan alias published to HA when the endpoint entity surface is exposed. |
| `registration` / `registration.accounts` | Optional registered accounts, capacity, default line, MWI and direct-call policy. Manual PBX accounts and an HA-managed line are distinct; see [ESP registration and lines](ESP_REGISTRATION.md). |
| `blf` | Optional SIP presence/dialog subscriptions for account-bound contacts. See the selected Native registration/BLF guide and [phonebook identities](PHONEBOOK_PROTOCOL.md#standard-ldap-directory). |
| `static_contacts` | Optional manual contacts loaded at boot. Structured entries accept `name`, `ip`, `port`, `rtp_port`, and `transport`. Compatible managed firmware uses the [LDAP directory](PHONEBOOK_PROTOCOL.md#standard-ldap-directory) for shared contacts and preserves manual entries. |
| `initial_contact` | SIP username, number or URI to select at startup. Leave it empty to select the first contact in alphabetical order. |
| `calling_timeout` | Outgoing ringing budget. Maintained packages explicitly set the user-editable `voip_calling_timeout: 120s` substitution. Omitted or `0s` is unlimited; SIP transaction timers remain active. REFER uses the same outgoing value. |
| `ringing_timeout` | Independent incoming ringing limit. The P4 phone retains `30s` incoming; it no longer sets the outgoing budget. See [firmware timeouts](FIRMWARE_CALL_TIMEOUTS.md). |
| `dc_offset_removal` | Remove DC bias from TX microphone samples. |
| `buffers_in_psram` | Place VoIP-owned staging buffers in PSRAM. |
| `task_stacks_in_psram` | Place supported VoIP task stacks in PSRAM. Requires PSRAM and is rejected on the original ESP32. |
| `network_socket_headroom` | Validation-only reservation for additional lwIP sockets in composite firmware. |
| `audio_debug` | Verbose PCM-level diagnostics; keep off outside targeted tests. |
| `video` | Optional compile-time SIP video contract. Set exactly one `codec`, `jpeg` or `h264`, plus a `source`, `camera_id`, `sink`, or a valid combination. Omitting this block keeps the firmware audio-only and excludes the video sockets, codec defines and P4 media components. |
| `video.codec` | RTP/JPEG or H.264. One firmware cannot contain both. JPEG uses payload type 26; H.264 uses a dynamic payload type. |
| `video.source` / `video.camera_id` / `video.sink` | Encoded TX source, standard JPEG camera adapter and encoded RX sink. H.264 requires an encoded source rather than `camera_id`. |
| `video.width` / `video.height` / `video.framerate` | Advertised local video envelope. It must match the source and receiver profile wired by the YAML. |
| `video.rtp_port` | Local video RTP port. The following port is reserved for RTCP and neither may overlap audio RTP. |
| `video.offer_payload_type` | Defaults to 26 for JPEG and 103 for H.264. H.264 accepts dynamic values from 96 through 127. |
| `video.max_rtp_payload` | Encoded RTP payload budget, default `1200` bytes. |
| `video_debug` | Compile-gated video and optional ESP-Hosted counters. It is rejected unless `video` exists. |

### ESP video components

The maintained ESP32-P4 video packages select the camera, codec-specific source
and receiver components below. These roles are independent. A standalone
renderer does not require VoIP; the Native transport adapter is created only
when `voip_stack.video.sink` selects that renderer.

| Component | Purpose and options |
| --- | --- |
| `esp_video_camera` | Espressif `esp_video` V4L2 camera source and native ESPHome camera entity. Required `i2c_id`; options include `device`, `resolution`, `jpeg_quality`, `max_framerate`, `rotation`, XCLK controls and optional UVC support. `device: jpeg` exposes hardware JPEG frames, while `device: csi` exposes raw CSI frames for H.264. |
| `esp_jpeg_video_source` | Borrowed JPEG access-unit adapter with `camera_id`, `width`, `height` and `framerate`. It requires a JPEG-producing camera and performs no decode/re-encode or per-frame allocation. |
| `esp_h264_video_source` | ESP32-P4 hardware H.264 encoder with `camera_id`, `width`, `height`, `framerate`, `bitrate` and `gop`. Width and height must be multiples of 16 and the camera must use `device: csi`. PPA performs crop, rotation and scaling before the Espressif encoder. |
| `p4_video_renderer` | Independent encoded-frame renderer from the renderer repository, with `codec`, preferred `width`, `height`, `framerate`, decode bounds, `display_id`, `on_first_frame` and `on_video_ended`. Both codecs present through the display owner's pixel transaction. The display owns rotation, conversion and framebuffer writes; LVGL supplies the logical video rectangle and page visibility. `display_rotation` is deprecated. |

The source and renderer codec must match `voip_stack.video.codec`. The shipped
P4 packages are the reference wiring; custom YAMLs should copy one complete
JPEG or H.264 package instead of mixing parts from both profiles.

S3 LCD profiles use the independent `esp_video_renderer` JPEG renderer wired by
[`s3_video_jpeg.yaml`](../packages/voip/s3_video_jpeg.yaml). Its defaults are
320x240 at 2 FPS in the shared package; board profiles can override that
preference. The profile supplies an LVGL video container and the call page
switches on a remote frame. This is distinct from an S3 with only camera TX and
from the display-less Waveshare S3 Audio Board. It does not imply S3 H.264 RX
or physical-panel qualification for every board that includes the package.

### ESP triggers

| Trigger | Meaning |
| --- | --- |
| `on_calling` | Automation hook for outbound INVITE state. |
| `on_ringing` | Automation hook for inbound INVITE ringing state. |
| `on_dest_ringing` | Automation hook for remote `180 Ringing`. |
| `on_incoming_call` | SIP-aware hook with `call_id`, `caller`, `callee`, `uri`. |
| `on_outgoing_call` | SIP-aware hook with `call_id`, `caller`, `callee`, `uri`. |
| `on_bridge_request` | SIP-aware hook when the selected route targets HA/bridge. |
| `on_in_call` | Automation hook for established SIP call. |
| `on_idle` | Automation hook when the call FSM returns to idle. |
| `on_hangup` | Terminal/hangup hook with `peer` and `reason`. |
| `on_call_failed` | Terminal failure hook with `peer` and `reason`. |
| `on_call_progress` | Progress reported by the other side, with `code` 181, 182 or 183. |
| `on_dtmf` | Keypad digit received during a call, with `digit`. |
| `on_video_start` / `on_video_end` | Video starts or ends. |
| `on_registration_state` | The state of a registered account changed. Requires `registration`. |
| `on_message_waiting` | The voicemail counts changed. Requires `registration.message_waiting: true`. |
| `on_destination_changed` | Selected phonebook destination changed. |
| `on_phonebook_update` | Local phonebook content changed. |

### ESP actions

- Call control: `voip_stack.start`, `voip_stack.stop`,
  `voip_stack.call_toggle`, `voip_stack.answer_call`,
  `voip_stack.decline_call`, and `voip_stack.call` (`target`).
- Contact navigation: `voip_stack.next_contact`, `voip_stack.prev_contact`,
  and `voip_stack.set_contact` (`contact`).
- Local phonebook: `voip_stack.add_contact` (`entry` or structured
  `name`/`ip`/ports/`transport`), `voip_stack.remove_contact` (`entry`)
  and `voip_stack.flush_contacts`.
- Routing/identity: `voip_stack.set_remote_endpoint` (`ip`, optional `port` and
  `rtp_port`) and `voip_stack.set_ha_peer_name` (`name`).
- Keypad, video, mailbox and pickup: `voip_stack.send_dtmf` (`digit`, optional
  `duration_ms`), `voip_stack.set_video_send` (`enabled`),
  `voip_stack.call_mailbox` and `voip_stack.pickup_contact` (`contact_id`).
- Audio/diagnostics: `voip_stack.set_volume` (`volume`),
  `voip_stack.set_mic_gain_db` (`gain_db`), and
  `voip_stack.publish_entity_states`.
- Accounts/lines: `voip_stack.start_call_on_line`, `select_line`,
  `set_account`, `remove_account` and `reset_account`; see
  [ESP registration](ESP_REGISTRATION.md) for exact action prefixes, arguments
  and persistence semantics. The native API command is
  `start_call_on_line(dest, line, send_video, receive_video)`; its YAML action
  uses `target` and optional video booleans. Auto-enrollment exposes
  `register_ha_account()` without arguments. Rebuild and upload ESP firmware
  and update maintained HA packages together for this native surface.

Use the [supported ESPHome builder](STABILIZATION.md#esphome-builder) and set
`custom_services: true` under `api:`. The `voip_stack` component then provides
Home Assistant discovery and native call controls.
No VoIP HA package is required. Use `ha_integration: false` for standalone SIP
with unrelated API features. Full profiles retain separate runtime connectivity
hooks for their UI and Assist orchestration.
See [ESP_ENTITY_SURFACE.md](ESP_ENTITY_SURFACE.md) for migration and customization.

ESPHome native API actions generated by the component include
`esphome.<slug>_add_contact`, `esphome.<slug>_remove_contact`,
`esphome.<slug>_flush_contacts`,
`esphome.<slug>_start_call`, `esphome.<slug>_answer_call`,
`esphome.<slug>_decline_call` and `esphome.<slug>_hangup_call`.
The contact actions mutate only that ESP's manual static contacts. LDAP is the
sole dynamic directory provider and exposes configuration/refresh actions. Use HA
`voip_stack.add_contact` / `remove_contact` / `set_contacts` for the central
phonebook.

ESP static contacts and the structured `add_contact` action intentionally use a
small local contract: `name`, optional `ip`, `port`, `rtp_port`, and
`transport: udp|tcp`. The richer central HA roster additionally supports
`address`, `sip_uri`, `extension`, `number`, groups, and media metadata. HA
publishes that central data through LDAP for compatible managed firmware.
See the [phonebook contract](PHONEBOOK_PROTOCOL.md).

`name` remains the only user-facing identity needed by a static contact. On
the wire SIP keeps two separate standard fields: a stable URI user for routing
and a human display name in the quoted name-address. On registered ESP lines
the URI user is the literal account username. Managed accounts default to the
effective ESPHome `friendly_name`, or effective node name when absent, including
ESPHome's native MAC suffix. SIP percent-encodes the username once; LDAP and
Digest retain its original UTF-8 value. Incoming caller names are read from SIP `From`, not
rewritten from the HA roster. After answer, HA also publishes the selected
callee through an RFC 4916 connected-identity UPDATE when the peer supports the
normal in-dialog method.

### ESP conditions

- `voip_stack.is_idle`
- `voip_stack.is_calling`
- `voip_stack.is_remote_ringing`
- `voip_stack.is_ringing`
- `voip_stack.is_in_call`
- `voip_stack.is_incoming`
- `voip_stack.destination_is` (`destination`)
- `voip_stack.is_ha_destination`
- `voip_stack.is_active`
- `voip_stack.can_send_dtmf`
- `voip_stack.is_registered` (`account_id`)
- `voip_stack.has_waiting_messages` (optional `account_id`)

<a id="ha-logical-phones"></a>

## SIP accounts and HA clients

The integration creates one SIP account on first setup, named from the Home
Assistant location. Add or remove accounts under
**Settings > Devices & services > VoIP Stack**. Choose **+ SIP account** to add
one. Each account is a native HA config subentry; cards select its Device. Names, extensions and
SIP usernames are dial-plan destinations rather than alternative card
identifiers.

| Object | HA representation | Client behavior |
| --- | --- | --- |
| SIP account | Integration-owned `DeviceEntryType.SERVICE` Device with call state, connectivity, DND and call events. | Registered SIP clients and authenticated HA cards share the account. Cards use WebSockets; they do not need a SIP REGISTER. |
| Managed physical phone | Separate inventory Device with model, line bindings, provisioning state and administrative controls. | Each managed line binds an existing SIP account. Registration and call state belong to that account. |
| Phonebook contact | Photo, numbers, email address and default number on the linked account's Device, or an optional [Device for each other shared contact](CONTACT_SOURCES.md#show-people-as-home-assistant-devices) under a second config entry. | A view of the phonebook. It has no line, call state or control over a phone. |
| ESPHome phone | The existing ESPHome physical Device and its native VoIP entities. | VoIP Stack discovers and routes it without creating a duplicate physical Device. |

There is no custom `phone` entity platform. Home Assistant's Device Registry is
the phone/container and standard sensor, binary sensor, switch and event
entities expose its state and controls. This preserves native areas, Device
automations, entity ownership and config-subentry removal semantics without a
private HA Core patch.

An enabled account can receive calls through a registered SIP client, a
connected browser using that account, an enabled call popup or a configured
Companion Phone receiver. A saved card alone cannot receive calls with the
page closed. With popups enabled, a browser can join while the account is
still ringing. See [account availability](ACCOUNTS_AND_CLIENTS.md#availability-and-live-documents).
If the account is busy, its [busy rule](PHONE_ROUTING.md) can forward the
next call. Without a fallback, the caller gets `486 Busy Here`.

The SIP account device has switches for **Do not disturb**, **Auto answer**
and **Can call external numbers**. Edit the extension, group memberships
and conference ringing in the account editor or the card's options. The
settings actions update the same account. If an automation uses an old
text entity or conference ringing switch, follow the
[migration steps](BREAKING_CHANGES.md#administrative-account-settings-use-the-account-editor).

One SIP account may be displayed by several cards. The first browser that answers
atomically owns its audio/video media; later answers cannot steal it. Create a
separate account when a tablet needs an independent extension and call state. A
dashboard reload may reclaim its still-active call only after every old media
socket has closed; a second live tab cannot preempt the owner. Audio-only
destinations remain audio-only even if the caller requests video. For
video-capable browser calls, offer/answer direction and each browser's camera
permission are independent.

## HA services

The groups below index common actions. [SERVICES.md](SERVICES.md) is canonical
for the complete action schemas, selectors, responses and preconditions.

- `voip_stack.capture_sip`: start, stop, inspect or clear a bounded SIP trace;
  returns a temporary PCAP download URL. See [SIP diagnostics](SERVICES.md#sip-diagnostics).

- `voip_stack.call`
- `voip_stack.answer`
- `voip_stack.decline`
- `voip_stack.hangup`
- `voip_stack.forward`
- `voip_stack.transfer`
- `voip_stack.pickup`: recover a ringing call or parking slot on a selected phone.
- `voip_stack.get_phone_state`: read phone, call and mailbox state into an action response.
- `voip_stack.send_message` sends text or a saved transcription to the registered clients of a selected SIP account. See [message delivery](SERVICES.md#send-a-sip-text-message).
- `voip_stack.send_dtmf`: send keypad digits through an Automation call context or a selected phone's established call, using its negotiated RTP or SIP INFO sender. See [keypad input](SERVICES.md#voip_stacksend_dtmf).
- `voip_stack.route`
- `voip_stack.select_inbound_destination`
- `voip_stack.set_deadline`
- `voip_stack.cancel_deadline`
- `voip_stack.set_dnd`
- `voip_stack.set_auto_answer`
- `voip_stack.set_send_video`
- `voip_stack.set_account_settings`
- `voip_stack.set_phone_settings`
- `voip_stack.add_contact`
- `voip_stack.remove_contact`
- `voip_stack.find_contacts`
- `voip_stack.update_contact`
- `voip_stack.set_contacts`
- `voip_stack.clear_contacts`
- `voip_stack.export_phonebook`
- `voip_stack.push_phonebook`
- `voip_stack.create_account`
- `voip_stack.remove_account`
- `voip_stack.rotate_account_password`
- `voip_stack.enable_account`
- `voip_stack.disable_account`
- `voip_stack.list_accounts`

Playback and waiting: `voip_stack.play_media`, `tts_say`, `wait_unanswered`
and `wait_for_dtmf`. Mailboxes: `set_voicemail_settings`, `send_to_voicemail`,
`transcribe_voicemail` and `get_voicemail`.
Recording: `start_recording`, `stop_recording`, `get_recording` and
`delete_recording`. Parking: `park` and `pickup`. All names in these groups
use the `voip_stack.` domain; follow the service guide for required fields.

`call` accepts one required `destination`. The destination can be a
phonebook name, extension, ring group, conference group, SIP URI, direct
`user@host` target or external number. Set `ha_bridge: true` to force the HA
bridge path. Set `send_video: true` to offer the selected browser phone's
camera when SIP video is enabled. `answer` accepts the same
`send_video` choice; receiving video never requires it.

`set_auto_answer` saves the account's **Auto answer** setting for all its
browser clients. Each browser needs microphone permission.

[`set_send_video`](SERVICES.md#voip_stackset_send_video) starts or stops
the camera of the card or popup handling an established call. It fails
without an active browser client and leaves saved preferences unchanged.
For future calls, set **Send Camera** in that browser's card options.
Incoming video appears automatically when the other party sends it.

`call`, `answer`, `decline`, `hangup`, `forward`, `set_dnd` and
`set_account_settings` expose one optional `device_id` phone selector. If
omitted, the explicitly preferred phone is used, or the sole compatible phone
when only one exists. An ambiguous selection fails instead of guessing. This
is the local phone performing the action, not the remote destination:
`destination` is resolved independently by the central phonebook. Internal
endpoint IDs are reported in state and events for PBX correlation, but are not
alternative action inputs. Native VoIP triggers supply the call identity automatically. Explicit
`call_id` is for legacy rules or intentional multi-call operations.

`route` applies an automation decision to a pending inbound SIP route. Use
`action: answer_ha`, `decline`, `busy`, `cancel`, `forward`, `bridge`, or
`default`.

`select_inbound_destination` is the ordinary initial-routing action for a
pending `route_requested` occurrence. `set_deadline` and `cancel_deadline` are
advanced call-global controls: deadline expiry publishes a timeout-requested
occurrence but never changes routing by itself.

`forward` moves an existing HA-owned call to another dial-plan destination.
Pass `call_id` when more than one call could be eligible; when exactly one call
is forwardable for the selected logical phone, HA infers it. Use `call` to
originate a new call.

`add_contact` requires only `name`. Optional fields are `id`,
`address`, `sip_uri`, `extension`, `number`, `ha_bridge`, `transport`, `port`,
`rtp_port`, `ring_group`, `conference_group` and `conference_ring`.
Current SIP/SDP supplies negotiated media capabilities.
HA updates `sensor.voip_phonebook` and the shared directory. Compatible managed
ESPs refresh LDAP by generation. The public HA sensor and administrator JSON
export are diagnostic projections, not firmware delivery channels.

`remove_contact` exposes one `name` input whose value may match a manual
contact's name, stable ID, extension or number.
`set_contacts` replaces manual central contacts from JSON.
`clear_contacts` removes manual central contacts. `push_phonebook` republishes
the current merged roster without changing it.

`create_account` creates or replaces a local account for Zoiper, Linphone,
baresip, pjsua, a VoIP desk phone or another standard SIP endpoint registering
directly to HA. The `username` is the SIP username and central roster ID.
`display_name`, `person`, `password`, `enabled`, `replace`, `extension`, `ring_group`,
`conference_group` and `conference_ring` are optional. If `password` is omitted,
HA generates one and returns it once in the action response. Capture that
response in an automation with `response_variable`, or copy it from Developer
Tools immediately. A caller-supplied password is preserved but deliberately
not echoed. The shared directory lists the account once for all its clients.
Managed ESPs refresh the directory through LDAP. `list_accounts` includes the
assigned person when present and omits passwords.

Ring groups and conference groups are dynamic phonebook entries. A ring group
forks a call to all callable members except the caller and bridges the first
answered member. A conference group creates an HA-hosted SIP conference room;
calling the group joins immediately, while members with `conference_ring`
enabled are invited when the room starts.

## HA setup options

The integration configures the local PBX. Named SIP trunks are added separately
through **Add SIP trunk** on its integration page:

| Option | Meaning |
| --- | --- |
| `sip_port` | HA SIP listener port. HA accepts SIP signaling over both UDP and TCP on this port. |
| `rtp_port` | Base HA RTP UDP port used by browser client media and relays. |
| `advertise_host` | Optional Contact/SDP host override for routed, VPN, LXC, Docker or multihomed installs. |
| `sip_remote_phones` | **SIP phones over the Internet**. Phones outside your network use the hostname of Home Assistant's external URL, while phones on the LAN keep the local address. Forward the SIP and RTP ports on your router. No ports open automatically. See [the setup steps](ACCOUNTS_AND_CLIENTS.md#sip-phones-over-the-internet). |
| `assist_intents` | Optional voice commands for calls, voicemail messages, phone availability, Do Not Disturb, queue status, mobile forwarding and phonebook searches. See [voice commands and customizable responses](ASSIST_INTENTS.md). |
| `assist_endpoint_enabled` | Publish a native HA Assist pipeline as a callable phonebook destination. Disabled by default. |
| `assist_extension` | Choose an unused extension of 1 to 255 digits for Assist. No extension is reserved. |
| `assist_pipeline` | HA pipeline ID, or `preferred` to resolve HA's preferred pipeline. The pipeline's existing STT, conversation agent, TTS, language and voice settings are used. |
| `assist_advanced_call_context` | Disabled by default: Assist starts listening without an initial text message. When enabled, sends `Incoming SIP call from ...` with caller name, caller ID, phonebook match, source and called extension once at connection. These values are untrusted metadata; a phonebook match is not authentication. |
| `debug_mode` | Opt-in detailed SIP/RTP/media logs and metrics. It never records call audio. |
| `media_capture` | Explicit opt-in for WAV/JSON call captures under `VoIP_Stack/debug` in HA's configured `local` media directory or its first configured media directory. HAOS normally stores these at `/media/VoIP_Stack/debug`. The Media browser shows the WAV files. Existing HA media access applies. Captures contain up to 15 s per browser client direction and 8 s per relay leg, retained at most 24 files / 64 MiB with directory mode `0700`. Leave disabled for normal operation. |
| `experimental_sip_video` | Enables the supported SIP video profile for HA browser phones. Direct H.264, VP8 and JPEG require a secure context and compatible browser. ESP support follows its compiled profile: P4 can select JPEG or H.264, S3 LCD receivers use JPEG, and audio-only or camera-only profiles retain their own limits. The persisted option key retains its original name so existing configured entries do not need migration. |
| `video_transcoding_enabled` | Shown only after SIP video is enabled. Direct compatible media remains preferred. Home Assistant's FFmpeg binary may convert legacy receive codecs to browser VP8 and may convert incompatible HA-owned SIP bridge directions to the H.264 or JPEG contract negotiated by the receiver. This also applies when a peer adds video to an established audio-only bridge through re-INVITE. Browser JPEG send may use one bounded RFC 2435 normalizer. Converting calls own their workers independently, so multiple calls can transcode concurrently. Workers are released on hangup, rollback and integration shutdown. |
| `video_camera_send_enabled` | Shown only after SIP video is enabled. Exposes **Send Camera** in browser clients for negotiated H.264, VP8 or JPEG transmit media. Each client keeps its own choice and camera permission; it is not an account default or a physical phone control. Receiving video never requires camera access. |
| `sip_registrar_enabled` | Allow standard SIP endpoints to register to HA with accounts created through the account services. This does not gate inbound calls by phonebook membership. |

`sip_port` and `rtp_port` belong to the integration runtime, not to individual
phones. Every logical phone shares the same SIP listeners and dynamic RTP pool;
adding ten kiosk phones does not require ten signaling ports or ten fixed RTP
ranges.

When `assist_endpoint_enabled` is true, the setup flow asks for
`assist_extension` and `assist_pipeline`. The resulting contact is part of the
central phonebook/dial plan. Calls run directly against the selected HA Assist
pipeline; no separate SIP port or Assist satellite is created.

The named trunk configuration contains:

| Option | Meaning |
| --- | --- |
| `trunk_enabled` | Enables this named trunk. This is a trunk subentry setting, not a second main setup step. A disabled line does not start its client or accept new external calls. |
| `trunk_register` | Register with the peer, or disable REGISTER for a static trunk. |
| `trunk_allowed_ips` | Allowed incoming source IPs/CIDRs for a static trunk. |
| `trunk_audio_codecs` | Audio codec allowlist for this line. At least one is required. |
| `trunk_video_codecs` | Video codec allowlist for this line. Empty disables video on it. |
| `trunk_transport` | SIP transport used toward the provider: `udp`, `tcp`, or `tls` for registered trunks. |
| `trunk_server` | Provider registrar/proxy host. |
| `trunk_port` | Provider SIP port, normally `5060`. `0` finds the server and port through DNS SRV. |
| `trunk_local_port` | **Local SIP port** on Home Assistant for a line that registers over UDP. `0` chooses one automatically. Give each line a different free port, such as `5070` or `5072`, when you need a fixed one. See [two lines with the same server](SIP_TRUNK.md#register-two-udp-lines-with-the-same-server). |
| `trunk_domain` | Optional SIP realm/domain; defaults to `trunk_server`. |
| `trunk_username` | SIP account user and default incoming Request-URI user. |
| `trunk_auth_username` | Optional digest auth username when different from `trunk_username`. |
| `trunk_password` | Digest auth password. |
| `trunk_register_expires` | REGISTER expiration in seconds. |
| `trunk_outbound_proxy` | Optional proxy host or `sip:host:port` used as signaling next hop. |
| `trunk_media_nat` | Outgoing trunk media: `auto` (new default) discovers each actual RTP/RTCP socket's mapped IPv4 destination using HA's STUN servers for public IPv4 peers; `direct` keeps local destinations; `manual` uses the address override below with unchanged ports. Existing saved overrides retain manual behavior. STUN is not ICE or TURN. See [external media](SIP_VIDEO.md#external-media-address-on-a-trunk). |
| `trunk_outbound_media_address` | Optional IPv4 or IPv6 address announced for audio and video on calls placed through this line, required in `manual` mode. HA must be reachable at this address with the advertised RTP/RTCP ports unchanged. Preserved for existing configurations; update it when the public egress address changes. |
| `trunk_inbound_default_target` | Receiving phone or dial-plan destination selected by name, used when no called destination matches. An Automation contact can supply an explicit spoken menu. |
| `automation_routing_enabled` | Legacy event-based routing opt-in, disabled by default. Matching native routing triggers activate the bounded decision window themselves. |

Incoming trunks follow the shared DID and configured-destination rules. The
retired `trunk_inbound_mode`, `trunk_dtmf_enabled`, `trunk_dtmf_timeout_ms`
and `trunk_dtmf_terminator` settings are no longer trunk options. Migration preserves
the configured target and raises a Repair for a previously enabled menu; it
does not create a replacement automation. Use the [Welcome menu](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu)
for TTS, a total input limit, an inter-digit timeout and explicit forwarding.

## Home Assistant automation events

Use native `voip_stack.*` triggers for new call automations. The existing
`event.voip_stack_call` entity continues to expose call lifecycle, routing
deadlines and DTMF for event-based automations. Each integration-owned phone Device also has a scoped call Event Entity
for room-specific automations.

Call events include `inbound_trunk_id` and `outbound_trunk_id` when available,
with `inbound_trunk_name` and `outbound_trunk_name` resolved from the current
configured line labels when published. IDs stay stable through renames; names
are presentation strings. The **SIP trunk** selector in
the editor matches the receiving line. In YAML, `inbound_trunk_id` and
`outbound_trunk_id` match a line by ID. The outgoing line is included only on
calls that go out on a line. All configured filters must match their respective
event fields; a call can use different receiving and placing lines.

Public occurrence types are:

- `automation_requested`, `route_requested`, `outgoing_call`, `calling`
- `account_offered`, `ringing`, `remote_ringing`, `forwarding`
- `answered`, `connected`, `picked_up`
- `calling_timeout_requested`, `ringing_timeout_requested`
- `dtmf`
- `ended`, `missed`, `failed`, `state_changed`
- `application_occurrence`

`account_offered` records the PBX admitting an offer to a receiving SIP
account, independently of SIP provisional responses. Native `call_received`
uses this occurrence rather than `ringing`. Several registered clients of one
account share one receiving occurrence for a route attempt. Group filters
observe one group offer; account filters observe their respective members.
After forwarding, destination filters identify the new recipient; the original
ingress called number remains available separately. A SIP callback to the
calling account is not a received-call trigger for that account.

Room and membership facts use `application_occurrence`; `type` identifies the
specific fact, such as `conference_participant_joined`. An associated call state
is read from the committed participant. A room event without a Call-ID has no
call state or terminal cause and is independent of call lifecycle occurrences.

The payload includes the canonical SIP fields when available: `state`,
`sip_state`, `type`, `call_id`, `sequence`, `previous_state`, `route_history`,
`automation_control`, `caller`, `callee`, `peer_name`, `direction`,
`local_name`, `target`, `sip_uri`, `route_kind`, `sip_transport`,
`sip_status_code`, `terminal_reason`, `terminal_detail`, `endpoint_id`, source/destination endpoint
and Device IDs, stable `ingress` / `origin` (`trunk` or `extension`), selected
media formats, and RTP counters.

For a terminal occurrence, `reason` and `terminal_reason` contain the same
canonical cause from `TerminalReason`. `terminal_detail` is diagnostic text,
not an additional call-state vocabulary. `sip_status_code` and
`last_sip_reason` retain the SIP result when available. A failed operation that
leaves the conversation alive, such as a refused video re-INVITE, is not a
terminal occurrence. See [terminal causes](TERMINAL_CAUSES.md).

Existing Event Entity automations use HA's `event.received` trigger. Raw event-bus messages
are internal plumbing between the integration, frontend and Event Entities and
are not a second public automation API. See the
[automation cookbook](AUTOMATION_DIALPLAN.md) for complete recipes.
Completed calls are described automatically in the Home Assistant Logbook as
compact entries such as `Cucina called Portone · 45 s`. Missed and failed calls
use equally explicit summaries. `duration_seconds` is included in terminal
events when the call reached `in_call`; unanswered calls deliberately have no
talk duration.
With SIP/RTP debug enabled, the account state snapshot also exposes `sip_trunk`
when a trunk client exists,
including registration status, last SIP status and last trunk SIP event.

The in-call DTMF payload uses the same call envelope and contains `call_id`,
`dest_call_id`, `caller`,
`callee`, `source`, `source_leg`, `side`, `digit` and `transport`. `digit` is
one string value from `0-9`, `*`, `#` or `A-D`; a multi-key sequence produces
one event per key. `transport` is `rtp_event` for negotiated RFC 4733 named
events, `sip_info` for the widely deployed legacy SIP INFO representation, or
`browser` for keypad input received from an authorized HA document. This event
field is distinct from the media descriptor's `media_transport: websocket`.
HA can observe this only when VoIP Stack is a signaling/media participant in
the call; direct ESP-to-ESP or third-party peer-to-peer calls bypass HA.

## SIP state values

Public SIP call states: `idle`, `calling`, `remote_ringing`, `ringing`,
`connecting`, `in_call`, `terminating`, `busy`, `declined`, `cancelled`,
`media_incompatible`, `transport_unreachable`, and
`auth_required_unsupported`. A durable logical-phone sensor may additionally
show `offline` when its endpoint is unavailable and `held` while an established
call is on hold; these are phone/entity availability phases, not terminal SIP
outcomes.

### Automation contacts and call announcements

`voip_stack.add_contact` accepts `type: automation` for a local service with a
name, optional extension, `fallback_destination` and inactivity `timeout`.
Its `automation_requested` event identifies the call and generation.
`voip_stack.tts_say` needs a TTS provider and message in a native call automation.
The native trigger or a preceding Automation-source Call in the same execution
supplies call identity automatically. Advanced actions can still
supply explicit `call_id` and `expected_generation`. Optional language, provider
options and maximum announcement duration are advanced fields.
Use `voip_stack.forward` as the next action to continue to another destination.
See the [automation examples](AUTOMATION_DIALPLAN.md#automation-contacts).

### Native call automation interfaces

The integration provides native HA triggers: `voip_stack.call_started`,
`voip_stack.call_received`, `voip_stack.route_requested`,
`voip_stack.call_unanswered`, `voip_stack.call_connected`,
`voip_stack.call_ended`, `voip_stack.call_picked_up`,
`voip_stack.dtmf_received`, `voip_stack.phone_state_changed`,
`voip_stack.mailbox_changed` and `voip_stack.voicemail_received`. The cookbook
lists [the data each trigger passes](AUTOMATION_DIALPLAN.md#use-the-data-a-trigger-passes-to-your-automation)
and [every option](AUTOMATION_DIALPLAN.md#narrow-a-trigger-with-its-options).
Optional filters select caller, destination and local/trunk origin. The unanswered trigger uses `for`
as a duration measured from ringing, cancelled by answering or forwarding.

On a call handled by an Automation contact, `voip_stack.ask_question` can
collect a spoken answer or a keypad choice. When the contact makes the call,
enable `return_result` on `voip_stack.call` to handle a busy or unavailable
phone in the same script. See the [confirmation example](AUTOMATION_DIALPLAN.md#ask-for-a-spoken-or-keypad-confirmation).

Call actions inherit the triggering call. Explicit identifiers remain accepted
for older automations. `voip_stack.wait_for_dtmf` waits for this caller's input
and exposes its result through `voip_stack.is_dtmf_result` or an optional action
response. Other conditions are `voip_stack.is_call_state`,
`voip_stack.is_call_origin`, `voip_stack.is_queue_exit_reason`,
`voip_stack.is_phone_available`, `voip_stack.is_phone_state`,
`voip_stack.has_ringing_call` and `voip_stack.has_voicemail`.

Use **Add call destination** in VoIP Stack settings to configure a number,
a SIP address, an automation or a media player. An Automation destination
provides a Home Assistant device and Call event for your automation.

### Wait without answering

`voip_stack.wait_unanswered` keeps an unanswered Automation contact call ringing
without accepting it or opening media. `duration` defaults to 60 seconds and
accepts 1-3600 seconds. Native VoIP triggers bind the call automatically.
Caller cancellation stops the wait; expiry permits the next action. A completed
native automation ends a still-unanswered call with SIP 480. See the
[no-answer recipe](AUTOMATION_DIALPLAN.md#leave-an-incoming-call-unanswered).

## Per-phone trunk permission

`voip_stack.set_external_call_access` takes a required `device_id` and Boolean
`allowed`. All phones start with external access enabled. Administrators and
automations can persistently restrict a browser, SIP-account or ESPHome phone
without disabling the trunk for other phones. See
[external call permissions](SERVICES.md#external-call-permissions) for scope and
[the automation editor example](AUTOMATION_DIALPLAN.md#control-external-calls-per-phone).


### Recorded audio on a call

`voip_stack.play_media` sends an audio file through an Automation call's RTP
channel. Use the native **Audio file** picker, or provide `media` containing
`media_content_id` and `media_content_type`. The selected call follows the same
owner and generation checks as `voip_stack.tts_say`. Playback blocks until
transmission finishes; the next action decides whether to hang up or continue.

See [service fields](SERVICES.md#voip_stackplay_media) and the
[complete example](AUTOMATION_DIALPLAN.md#play-a-recorded-announcement).

### Mailbox actions

- `voip_stack.set_voicemail_settings`: select a phone with `device_id`, then
  configure `enabled`, `max_seconds` and optional `pin`. Choose one of
  `greeting_media`, `greeting_text` and `clear_greeting`. Spoken greetings and
  menu prompts use the voicemail voice and language selected in Reconfigure.
  Omitted settings retain their existing values. Enabling a mailbox does not
  configure a forwarding rule. Setting `enabled: false` permanently deletes its
  messages, files, PIN and settings.
- `voip_stack.send_to_voicemail`: select the receiving phone with `mailbox` and
  optionally set `skip_greeting`. The current native Automation execution
  identifies the call; explicit `call_id` and `expected_generation` are also
  accepted. This action hands ownership to the mailbox and returns. The mailbox
  saves the message on remote hangup or its recording limit, independently of
  the completed script.

The native `voip_stack.voicemail_received` trigger binds the saved message to
subsequent `voip_stack.transcribe_voicemail` and `voip_stack.get_voicemail`
actions. STT uses an existing HA entity; the message action returns its existing
audio file and HA media-source identifier. See the [voicemail guide](VOICEMAIL.md)
for complete automation examples.

See [mailbox configuration](SERVICES.md#voip_stackset_voicemail_settings) and
[call handoff](SERVICES.md#voip_stacksend_to_voicemail) for limits and the current
implementation boundary. SIP mailbox access and MWI use the common PBX call
and subscription owners. The SIP account card lists received messages and offers
playback and deletion. Its dialpad can also dial `*97` and send the same DTMF
menu commands as a conventional SIP phone.


## Park an established call

`voip_stack.hold` pauses an established browser conversation on the SIP
account selected by `device_id`. `voip_stack.resume` restores its previous
audio and video directions. The original account keeps the call. These
actions require an active card or popup that owns the media. Specify
`call_id` and `media_client_id` together to target that document explicitly.

`voip_stack.park` parks the selected phone's current audio call. `device_id`
selects the phone, `slot` optionally selects a configured parking slot, and
`call_id` / `expected_generation` can identify a specific current call. The
optional action response contains `slot`, `call_id` and `generation`.
The selected phone must own the call. Parking is available by default; configure
its numbers and resolve any reported dial-plan conflicts. Retrieve the caller through the normal call action or SIP dialer
using the slot number. See [Call parking](CALL_PARKING.md) for configuration,
examples and the documented verification scope.


## Conversation recording

`voip_stack.start_recording` records the selected phone's established call,
with an optional `max_seconds` limit (1 through 3600, or `0` for no limit). `voip_stack.stop_recording`
finishes that recording without hanging up. Both accept `device_id`, optional
`call_id` and `expected_generation`; native call triggers supply call identity.
`voip_stack.get_recording` takes `device_id` and `recording_id` and returns the
saved file's `file_path` and `media_source_id`, without copying it. The normal
HA event `voip_stack.recording_finished` identifies completed or partial files.
See [Record a conversation](CALL_RECORDING.md) for examples and media scope.

`voip_stack.delete_recording` accepts the same `device_id` and `recording_id`
and removes the recording together with its metadata.

## Keypad sending from an established call

`voip_stack.send_dtmf` sends up to 32 digits using the existing negotiated
RFC 4733 sender or SIP INFO fallback. Supply `digits`; a normal phone call uses
`device_id`, while a native call trigger or a preceding Automation-contact
`voip_stack.call` in the same execution supplies call context automatically.
Explicit Automation `call_id` selection also requires `expected_generation`.
Optional `duration_ms` (160 by default, 40-5000) and `gap_ms` (100 by default,
50-2000) set press/gap timing. Teardown cancels any remaining sequence. See the
[service example](SERVICES.md#voip_stacksend_dtmf).
