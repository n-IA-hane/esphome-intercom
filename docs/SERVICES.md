# Home Assistant services

For ring groups and queues, see [group and queue actions](GROUPS_AND_QUEUES.md#actions)
and [paging announcements](PAGING.md). Group declarations, operator login and
announcement jobs are separate operations; changing one does not unregister a
phone or change its global autoanswer preference.

The `voip_stack.*` services are the public control surface for SIP accounts,
browser clients, the central phonebook and automation fallback routing.

The card uses these services too. The card does not implement private routing
logic.

## Start in the visual editor

This page is the detailed action reference. For ordinary use, add an action in
HA's automation editor or **Developer tools > Actions**, choose **VoIP Stack**,
and fill its named fields. Phone and trunk pickers save their identifiers for
you. See the [illustrated Call action](USER_GUIDE.md#choose-the-calling-phone-in-the-editor).

Use [phone defaults](PHONE_ROUTING.md) for a persistent rule such as a ringing
timeout. Use a [call automation](AUTOMATION_DIALPLAN.md) when the result depends
on time, presence or keypad input. The reference below explains exact fields,
call context and failure behavior for more complex sequences.

Call-handling actions place **Specific call** at the bottom, closed by default.
Use it only for manual testing or to control a different call. Native VoIP
triggers already select their call, so leave that section empty. A phone that
starts a call or receives a persistent setting remains a normal visible target.
The action's own optional controls use separate sections, such as **Options**,
**Speech options** or **Time limits**. Grouping does not nest the saved YAML:
existing field names stay flat. Generation and dial-attempt guards remain
accepted in YAML, but are not shown in the visual editor.

## Send a SIP text message

Choose **VoIP Stack: Send SIP message** and select a recipient account.
The PBX sends the same UTF-8 text to every SIP client currently registered
to that account. The selected phones must support SIP MESSAGE.

```yaml
action: voip_stack.send_message
data:
  device_id: Kitchen
  message: "Your visitor has arrived."
response_variable: delivery
```

VoIP Stack keeps SIP texts in private Home Assistant storage. The sending
account has a sent copy and the local recipient has a received copy.
A message from Home Assistant appears once in the recipient's history
when at least one client accepts it. Acceptance gives no read receipt.

An authenticated Home Assistant WebSocket client with control permission
on the account can request its history. For example, send this request for
the account with ID `kitchen`.

```json
{"id": 1, "type": "voip_stack/messages/list", "endpoint_id": "kitchen", "offset": 0, "limit": 50}
```

The result contains `received` and `sent` lists, newest first. Each message
has an `id`, a Unix timestamp in `time`, a `peer` and plain `text`. Each
list uses the same optional `offset` and `limit` (defaults 0 and 50,
maximum 100 per request). VoIP Stack keeps up to 200 messages per direction
per account and up to 4096 UTF-8 bytes per message. Removing the integration
clears its message store.

To send a saved voicemail transcript, omit `message`. Supply the mailbox
and message ID from the transcription event instead. This example sends
every completed transcription of the chosen mailbox to Reception. Replace
the example mailbox ID with your account's ID.

```yaml
alias: Deliver voicemail transcripts to Reception
triggers:
  - trigger: event
    event_type: voip_stack_voicemail_transcribed
    event_data:
      mailbox_id: kitchen
actions:
  - action: voip_stack.send_message
    data:
      device_id: Reception
      mailbox: "{{ trigger.event.data.mailbox_id }}"
      message_id: "{{ trigger.event.data.message_id }}"
mode: queued
```

The action checks control of the recipient and access to the selected mailbox.
It leaves the voicemail unread. A phone can retain delivered text after the
voicemail is deleted. Enable this automation only for trusted recipients.

An optional response contains `accepted`, `total` and `statuses` in contact
order. A successful response means the client accepted the message. It does
not confirm that anyone read it. If no client accepts, the action reports
an error. A message is limited to 4096 UTF-8 bytes. For UDP, the entire
request including headers must fit within 1300 bytes. A local size failure
is reported as 513. Long transcripts are never silently truncated.
MWI continues to report message counts.

## Group membership, operators and paging

| Action | Required fields | Behavior |
| --- | --- | --- |
| `voip_stack.set_phone_memberships` | `phone`, `field`, `value` | Set `ring_group`, `queues`, `paging_groups` or `conference_group` on the selected phone. `value` accepts existing group names/IDs as CSV text or a list; empty removes memberships. Create new groups with the integration's group editor first. |
| `voip_stack.set_phone_queues` | `phone`, `queues` | Queue-specific form of the same membership operation. Select existing queues; create a new queue with **Add ring group or queue** first. |
| `voip_stack.set_queue_agent_state` | `queue`, `phone`, `state` | Use `available`, `paused` or `logged_out` without changing membership; optional `reason` records the pause reason until the next state change. |
| `voip_stack.get_queue_state` | `queue` | Return policy, waiting count and member availability; optional `phone` filters the members. |
| `voip_stack.get_queue_activity` | `queue` | Read Recorder events with optional `since`, `until`, `limit` and `cursor`. |
| `voip_stack.get_queue_metrics` | `queue` | Read admission-cohort metrics with optional `since` and `until`. |
| `voip_stack.configure_queue` | `queue` | Update `enabled`, `max_waiting`, `max_wait`, `ring_timeout`, `no_agent_wait`, `retry_delay`, `wrap_up`, `fallback`, `hold_media`, `strategy`, `agent_order`, `auto_pause_after`, `fallback_full`, `fallback_timeout`, `fallback_no_agents`, `fallback_disabled`, `fallback_removed`, `fallback_join_empty` or `fallback_key`. It also sets who can join and stay (`join_when`, `join_wait`, `join_exclude`, `stay_when`, `stay_exclude`), operator levels (`agent_levels`, `escalate_after`, `skip_empty_levels`), the keypad exit (`exit_key`), caller messages (`announcements`, `announcement_tts`, `announcement_language`, `announcement_interval`) and `waiting_tone`. See [queue examples](GROUPS_AND_QUEUES.md#decide-when-callers-can-enter-and-stay). |
| `voip_stack.announce` | `targets` and either TTS or media | Supply `message` with `tts_entity_id`, or `media`. Optional `language`, `options`, `answer_timeout`, `timeout` and `wait` control delivery. |
| `voip_stack.stop_announcement` | `announcement_id` | Stop only that announcement; repeating the request is safe. |

Phone selectors accept a VoIP endpoint identity, device ID or unambiguous name.
Queue selectors accept a stable group ID, name or extension. Policy and full
queue inspection require administrative access; phone operations respect its
existing control permissions. Changing `paging_groups` also needs an administrator. HA stores membership changes even while an ESP
phone is offline; firmware controls are not required to confirm them.

`strategy` accepts `ring_all` (default), `round_robin`, `longest_idle` or
`ordered`. `agent_order` lists stable phone identities in preferred ringing
order; other members follow, without changing membership. `auto_pause_after`
is disabled at `0`. A positive value pauses the operator in this queue after
that many consecutive offers that actually rang and timed out. Busy, offline,
DND, cancellations and losing legs do not count; answering or setting the
operator available clears the counter. Automatic pause records `reason: no_answer`.

The specific exit destinations `fallback_full`, `fallback_timeout`,
`fallback_no_agents`, `fallback_disabled` and `fallback_removed` inherit the
common `fallback` when empty. They distinguish a full queue, maximum wait,
no available operators, a disabled queue and a removed queue.

Both history actions require administrative access and use Home Assistant
Recorder. `since` and `until` accept ISO timestamps with timezones. The default
window is the last 24 hours, with a maximum of 31 days. Activity defaults to
`limit: 100` (maximum 1000); pass its returned `next_cursor` as `cursor` with
the same queue and window to read the next page. Metrics count admissions in
`[since, until)` and evaluate their outcomes as of `until`, separating pending,
answered, abandoned, timed-out, transferred and rejected calls. Recorder
retention and event exclusions apply; without Recorder, history is unavailable
while calls continue to work.

See [group devices and queues](GROUPS_AND_QUEUES.md) for limits, operator states
and BLF keys. See [paging](PAGING.md) for announcement results and the requirements
for unattended speakerphone or browser playback.

## Phone state and pickup

### `voip_stack.get_phone_state`

Choose **Phone** in the action editor and name a response variable. This read-only
action returns that phone's current state, its calls and its mailbox counts.
The required `device_id` comes from the picker; there is no need to copy an ID
from the device registry.

The response contains `schema_version`, `endpoint_id`, `device_id`, `name`,
`extension`, `kind`, `availability`, `dnd`, `state`, `calls` and `mailbox`.
`state` is `idle`, `unavailable`, `calling`, `ringing`, `in_call` or `held`.
DND is separate from availability and call state. Each call includes the logical
`call_id`, `generation`, `leg_id`, peer identity and `pickup_available`.
`sip_call_id` identifies the SIP dialog, not the call token used by HA actions.
The mailbox has `enabled`, `waiting`, `new` and `old` fields.

For ordinary automations, use the native **Phone state changed** or **Phone
mailbox changed** trigger and the **Phone is in state**, **Phone has a ringing
call** or **Phone has voicemail** condition instead of parsing this response with templates. These features read
the same backend state used for SIP dialog notifications and the card.

### `voip_stack.pickup`

Choose **Recovering phone**, then either **Ringing phone** or **Parking slot**.
The recovering phone must be available. For a SIP or ESPHome phone, the PBX calls
that phone and connects the caller when it answers. A browser client needs
its active audio connection. **Wait for answer** is optional, from 0 to 3600
seconds. Omit it to inherit the recovering account's limit or the stored PBX
limit; `0` explicitly allows unlimited ringing. Ordinary and parked callbacks
use the existing forward owner, so pickup adds no second timeout.

The fields are `device_id`, either `target_device_id` or `slot`, and optional
`answer_timeout`. Advanced `call_id`, `expected_generation` and `leg_id` identify
one particular ringing call. `accept_video: false` retrieves a parked call in a
browser with audio only. If several eligible calls are present, select one
explicitly: pickup never guesses from whichever call was displayed most recently.
A native call trigger can supply call context, but the recovering phone is always
an explicit choice.

The optional response contains `schema_version`, `call_id`, `generation`,
`endpoint_id` and `state`. A successful pickup also produces the native
**Call picked up** trigger. An already answered, ended or replaced call cannot
be recovered using an old call token. For parking setup and slot dialing, see
[Call parking](CALL_PARKING.md).

## External call permissions

### `voip_stack.set_external_call_access`

Choose a **Phone** and switch **Allow external calls** on or off. The phone
can be a browser client, a configured SIP account, or a discovered ESPHome
phone. Every phone is allowed initially. Both `device_id` and `allowed` are
required, so the action never silently applies a restriction to another phone.

The setting is saved in the integration configuration and follows the phone's
stable identity through renaming and Home Assistant restarts. Removing and
recreating a phone creates a new identity with the default permission.
Administrators and automations can change this setting; ordinary users cannot
restore their own access through the service.

Blocking external access prevents new trunk legs from that account unless
the resolved number is an exact match in **Allowed number exceptions**.
Existing calls continue. Internal and incoming calls remain available.
The action changes the permission without changing the saved exceptions.

Set exceptions in the SIP account editor under **Outgoing caller ID**. Enter
one number per row using digits and an optional leading `+`. Keep leading
zeros. For example, `0039061234` and `+39061234` require separate entries.
Spaces, prefixes with wildcards, patterns and service codes are rejected.
An empty list keeps all external numbers blocked while the permission is off.
Every restricted account involved in a transfer or forward must allow the
resolved number. A destination selected by keypad input still needs explicit
permission to leave the PBX.

The account's call state sensor exposes `allow_external_calls` and
`external_call_exception_count` as attributes. The list itself is private.
VoIP Stack has not been validated for emergency calling. Keep an independent
way to call emergency services.

A restricted call can still transfer to a known internal phone. SIP REFER to
an HA group or Automation contact is rejected for restricted calls: the other
phone would start a new call under its own identity, losing the original
permission. Ordinary calls to groups and Automation contacts retain their
origin in HA and remain subject to the checks on each outgoing leg.

This controls routes handled by VoIP Stack in Home Assistant. It cannot prevent
a physical phone from calling another SIP server directly outside HA. Configure
that phone and your network accordingly if you need a security boundary.

See the [editor walkthrough](AUTOMATION_DIALPLAN.md#control-external-calls-per-phone).

## Account and call services

A native VoIP trigger supplies the current call to call-handling actions,
including across waits and synchronous scripts. You do not enter its ID.
The optional Phone selector is mainly useful when starting a call or applying
a setting outside a call-triggered automation. It identifies the local phone,
never the remote destination.

For phone settings and phone-originated calls, omitted phone selectors use the
configured preferred phone or the sole compatible phone. Automation media and
Hang up instead require their execution's call or an explicit phone/call selection.
Ambiguous requests fail explicitly.
Explicit-call fields remain available for legacy YAML automations.

### `voip_stack.call`

Originate a call from Home Assistant.

For a backend announcement, set `source_automation` to an enabled Automation
contact's name or extension instead of selecting `device_id`. A SIP account
can answer from an open Dashboard, a registered phone or either one when
both are available. You can also call a ring group or send the announcement
straight to a mailbox with `voicemail+3000` for extension 3000. Set
`answer_timeout` only for an explicit initial-attempt override (0-3600 seconds;
omitted inherits account/PBX policy, zero is unlimited). After the destination answers and media
is ready, the next `tts_say`, `play_media` or `hangup` automatically selects this
execution's outgoing call. No `response_variable` or call identifiers are needed
for a single-call sequence. Advanced workflows may still capture the response
and pass `call_id` and `expected_generation` explicitly. Multiple live calls in
the same execution require that explicit selection. A missing or ended implicit
call raises an error, never a fallback to another phone.
See the [complete scheduled-call recipe](AUTOMATION_DIALPLAN.md#place-a-scheduled-announcement-call)
for lifecycle, supported destinations and failure behavior.

For an Automation contact, enable **Options > Return the call outcome**
(`return_result: true`) and save the response in a variable. This lets your
script try another destination after an unanswered call. With the option off,
an unsuccessful attempt still stops the action. A missing caller, invalid
configuration or insufficient permission remains an error in both modes.

| Response field | Meaning |
| --- | --- |
| `status` | `answered`, `busy`, `declined`, `unreachable`, `no_answer`, `cancelled` or `failed`. A ringing phone that times out gives `no_answer`. A phone that never responds to SIP can be `unreachable`. |
| `reason` | The PBX reason for the failure, or an empty string on success. |
| `sip_status` | Present when a final SIP error response was received, for example 486. |
| `answer_type` | `extension`, `mobile`, `home`, `work`, `fax` or `other` for a fallback to a number of the linked contact, `trunk` for other outside calls, or `voicemail` for a local mailbox. Empty without an answer. |
| `answered_by` | Name of the local recipient when known. Empty if the PBX cannot identify the answering party. |
| `call_id` and `generation` | Present when the PBX created a call. Only `answered` allows the next step to use that live call. |

An outside line can answer on behalf of a carrier mailbox. To confirm that a
person is available, [ask for a reply](AUTOMATION_DIALPLAN.md#ask-for-a-spoken-or-keypad-confirmation).

`destination` is the only destination field. Its value can be a roster name,
extension, group name, public number, `user@host` or `sip:user@host`.
The central phonebook resolves that value; no destination Device ID is needed.

With a selected calling account, the PBX requests automatic answering for that
calling leg only. SIP clients receive `Answer-Mode: Auto` and the existing
compatible `Call-Info` hint; browser clients receive the equivalent per-call
intent. An open associated card or popup can prepare its microphone without
pressing Answer once browser permission is granted. Do not enable the account's
global **Auto answer** setting for this action. Ordinary incoming calls retain
their saved answer policy, and SIP clients may decline or require manual answer
according to their own policy.

Only after a calling client is ready does the PBX call `destination`, retaining
that exact participation. If several clients share the calling account, the
first accepted client handles the conversation and the other offers are
cancelled. A SIP phone registered with that account can therefore take the call
instead of its browser. The destination keeps its normal answer, forwarding and
outgoing-line permissions; it receives no automatic-answer request merely
because an HA action started the call. A Contact user or GRUU does not replace
the account's logical calling identity.

Select **Calling phone** in the action editor. For example, after replacing the
example device ID with the selected SIP account's device ID:

```yaml
- action: voip_stack.call
  data:
    device_id: "0123456789abcdef0123456789abcdef"
    destination: Reception
    send_video: false
    receive_video: false
  response_variable: started
```

The response's `call.state: calling` means that the first phone is being called;
it does not assert that the destination answered. Observe **Call connected** for
the completed connection. A declined or unanswered first phone prevents the
destination attempt. Hanging up closes the same call and its pending offers.
An unavailable account, missing registration or self-destination is rejected
without manufacturing a new SIP peer.

When the physical ESPHome client is explicitly selected, and provides the
native `start_call_on_line` action, HA sends the dial command over its existing
ESPHome API. The ESP sends its own SIP INVITE on its HA line; HA does not first
ring that ESP as a callback. Without the line action, the physical phone can
ring over registered SIP without an automatic answer request.
Selecting the SIP account instead uses the account
callback described above, even when an ESP is registered to it.
A command from an account card or Dashboard identifies that client's media
session, even when the account also has other registered clients. An account
selected by an HA action uses the common callback above, whether its available
clients are SIP phones, browser clients or both.

For example, an automation with **Calling phone: Famoes** and
**Destination: Doorbell** prepares the available Famoes client automatically
for this call, then calls Doorbell. If Doorbell has its own auto-answer enabled,
the conversation starts without an Answer click. Famoes does not need global
Auto answer enabled. A client that cannot prepare or accept the calling leg
prevents the destination attempt. Changing HA views within the same document
does not create another call or select another browser as the source.

`ha_bridge` continues to force HA bridging on direct routes that support it.
Account-originated calls already use the common PBX media owner. This flag
neither selects a different calling client nor enables global Auto answer.

Calls started with **Call** in an account card or popup already identify their
calling client, so they go directly to the destination without ringing that
same client first. For an announcement without a human caller, use
**Calling Automation contact** (`source_automation`) and the scheduled-call
recipe above. That remains a separate purpose, not a requirement for live
account-to-account calls.

Optional:

- `send_video`: offer the selected phone's camera when SIP video is
  enabled. Receiving video does not require this flag.
- `receive_video`: request remote video independently of the local camera.
  For a SIP callback, both directions are included in the first phone offer;
  set both video fields to `false` for an audio-only call.
- `ha_bridge`: force HA to anchor the route when that is valid.
- `trunk_id`: select a named outgoing line. Per-call selection wins over the
  phone preference, then the global default. An unavailable selected line fails
  instead of silently using another provider. Choose the line through the
  device picker; see [line selection](SIP_TRUNK.md#choose-an-outgoing-line).

`voip_stack.call` supports Home Assistant's optional action response. When a
caller requests a response, it receives the authoritative logical-phone
snapshot after origination, including `call_id`, `state`, endpoint identity and
the negotiated media fields already available at that point. The Lovelace card
uses the standard Home Assistant `call_service` WebSocket command with
`return_response: true`; there is no parallel private start command.

### `voip_stack.forward`

With `call_id`, moves an HA-owned pending, ringing or remotely ringing call to
another dial-plan destination. Repeated forwarding cancels the previous
ringing SIP leg before starting the replacement.

If `call_id` is omitted, HA infers it only when exactly one call is forwardable
for the selected logical phone. Use `voip_stack.call` to originate a new call.

Within a native call automation, `use_collected_digits: true` selects the
complete result of the last `wait_for_dtmf` on that call. Leave `destination`
empty. Collection may finish with an end key, the digit limit or a pause;
non-empty input completed by `inter_digit_timeout` remains a valid selection.
By default, this selection may resolve to a local destination, but cannot
directly select an outgoing trunk, including a saved numeric alias or SIP URI
that resolves to a configured trunk server, domain or proxy.

Set `allow_external_numbers: true` on the same action only when that menu
intentionally lets callers dial external numbers or provider service codes.
This option requires `use_collected_digits: true` and does not override the
source phone's outgoing-call restrictions. Admission checks run before a
denied selection replaces the current destination or cancels a ringing fork.

The restriction applies to the destination selected from collected input.
Explicit destinations, including templates, keep their existing behavior.
By default, the selected account's forwarding rules and the queue's configured
fallback still apply. DTMF sent during an established
call, including a call through an outgoing trunk to an external IVR, is
unaffected; `send_dtmf` does not require `allow_external_numbers`.

When a queue sends a caller to an Automation contact, you can give the person
on duty 20 seconds to answer on their SIP account. Turn off **Follow account
forwarding** under **Options** for that action.

```yaml
- action: voip_stack.forward
  data:
    destination: "205"
    ringing_timeout: 20
    follow_account_forwarding: false
    on_failure: resume
```

This attempt skips personal forwarding before and after ringing, including
mobile numbers, voicemail and SIP redirects from the phone. Do not disturb,
busy status and call permissions still apply. If the account cannot answer,
`resume` lets the Automation contact use its own fallback after its configured
waiting time. Other calls keep following the account's rules. The default
for `follow_account_forwarding` is `true`.

Important rule: forwarding to a registered SIP endpoint keeps that endpoint's
current registration Contact as the destination. It must not rewrite to
`sip:<target>@<ha-ip>`.

Optional stale-decision guards:

- `expected_state`: state copied from `event.voip_stack_call`.
- `expected_sequence`: sequence copied from the same occurrence.
- `on_failure`: `resume` (default), `terminate`, or `busy`.

These choices also apply while an Automation contact's outgoing announcement
is waiting for an answer. `resume` starts a fresh SIP attempt to the previous
destination using its previous trunk; the automation keeps its original call
reference. `trunk_id` can select another configured line for the forwarded
destination. Each forward resolves its destination's ringing policy, or the
explicit `ringing_timeout` supplied on that action. The original call action's
`answer_timeout` is not an additional timer spanning every replacement.

The failure policy covers routing preflight as well as a destination that rings
and fails. Once an operation has accepted a valid, authorized source call,
an unknown destination, unavailable line or routing loop produces a failed
transfer result and applies `resume`, `terminate` or `busy` to that source.
Invalid action arguments, stale call guards, non-forwardable sources and denied
permissions remain action errors and do not terminate a valid existing call.

Forwarding can replace a pending SIP destination after a 183 with audio. The
caller keeps its negotiated media contract and port ownership during the move;
the retired destination cannot change the replacement through late responses.
If `resume` needs the retired destination again, a new SIP transaction is used.

See [Automation Dial Plan](AUTOMATION_DIALPLAN.md) for complete examples.

### `voip_stack.transfer`

Transfer an established call through its existing backend owner. SIP peers use
the standard REFER subscription where appropriate.
`call_id` identifies the active call. For a blind transfer, set `destination`
to a configured phone, extension, `user@host` or `sip:user@host`. For an
attended transfer, set `replaces_call_id` to the established consultation call;
VoIP Stack derives the RFC 3891 dialog tags and sends them in `Refer-To`.

For a call between two HA browsers, a blind transfer can select another browser
or route the remaining participant to a SIP phone or trunk. The latter reuses
the ordinary forwarding and RTP bridge, with a 30-second operation deadline.
A failure or cancellation before the handoff commits restores the original
conversation. For browser-to-SIP/trunk handoffs, turn off both local cameras first. A local
call with an active video sender is rejected without changing it; merely having
video capability does not prevent an audio transfer.
Attended transfers require the corresponding SIP consultation dialogs.

For a local Automation contact, a name or extension resolves to HA's reachable
SIP listener, using the contact's extension when assigned. It is not addressed
to the remote phone's SIP host. Explicit `sip:` and `sips:` URIs retain their
supplied destinations. A successful target resolution does not establish that
the receiving phone supports REFER; verify its SIP response and NOTIFY result.

The optional action response reports whether the transfer completed. For a
transfer delegated with REFER, its status comes from the final `message/sipfrag`
notification; a locally controlled handoff reports the backend outcome. This is distinct from
`voip_stack.forward`, which moves a pending or ringing HA-owned route before
the call is established.

### `voip_stack.answer`

Answer the pending call on the selected phone. The phone picker lists your
SIP accounts. In YAML, `device_id` can also name an ESPHome phone.

For a SIP account, answering requires the browser media session that will
receive the call. Cards and popups supply their own session. Selecting an
account without a browser session does not remotely answer an associated ESP
or desk phone. An explicitly selected physical ESPHome client uses its native
answer control instead.

If `call_id` is omitted and exactly one call is pending, that call is answered.
Set `send_video: true` to send that browser phone's camera when SIP video is
enabled and the negotiated call permits it. Set `accept_video: false` to answer
an offered video call with audio only.

For conference calls, `call_id: conference:<room>` joins the SIP account to
the room.

### `voip_stack.decline`

Reject the pending call on the selected phone.

Fields:

- `call_id`: optional when only one call is pending.
- `status`: SIP final status, default `603` for this action. Automatic busy and
  DND routing decisions use `486` independently.
- `reason`: SIP reason phrase.
- `decline_reason`: application terminal reason propagated in Reason headers
  and state.

### `voip_stack.hangup`

Hang up the selected phone's active call or a specific `call_id`.

It stops SIP client legs, relay/media reservations, pending invites and HA
browser client media where applicable.

### `voip_stack.send_dtmf`

Send up to 32 keypad digits (`0-9`, `A-D`, `*` and `#`) on the established call.
A normal phone call selects `device_id`. An Automation contact's call uses its
native trigger context or the outgoing call already bound to the same HA
execution, just like TTS and Hang up; it does not need a phone selector.

```yaml
sequence:
  - action: voip_stack.call
    data:
      source_automation: Gate-Control
      destination: Doorphone
  - action: voip_stack.send_dtmf
    data:
      digits: "1234#"
  - action: voip_stack.hangup
```

The call action returns after final acceptance and local media preparation.
DTMF uses the existing negotiated RFC 4733 payload/clock, or SIP INFO when
telephone-event is unavailable. `duration_ms` defaults to 160 (40-5000 allowed)
and `gap_ms` to 100 (50-2000 allowed). Teardown cancels an active sequence before
releasing media. An explicit Automation `call_id` also needs its
`expected_generation`; native triggers and a single outgoing call supply these
automatically. Separate Developer Tools executions do not share that context.

### `voip_stack.set_dnd`

Enable or disable DND on the selected SIP account.

When DND is enabled, calls targeting HA return `486 Busy Here` with terminal
reason `dnd`.

### `voip_stack.set_auto_answer`

Enable or disable Auto Answer on the selected SIP account. The value is
persisted in that phone's config subentry and exposed by its native **Auto
answer** switch. Every card bound to the phone sees the same setting; clearing
one browser's cache does not reset it. A browser still needs persistent
microphone permission before it can answer automatically. Audio requires an
active receiving frontend. An enabled popup association can keep the account
callable while that frontend is closed; a native HA notification can open it,
and Answer prepares its microphone/audio before connecting the waiting call.
No dashboard needs to be open before the call. Account callability alone does
not supply audio. See [account availability](USER_GUIDE.md#account-availability-and-closed-browsers).

### `voip_stack.set_send_video`

Start or stop the camera of the HA card or popup that owns the selected
established call, subject to camera permission and the negotiated media.
Only that client changes; other clients sharing the account retain their
choices. Incoming video appears automatically when the peer sends it.
Physical phones, including ESPHome phones, use their own camera controls.

This action requires an admitted HA client on an active call. An idle account
or a call without that client raises a validation error; no account camera
default is saved. When the account has several calls, select the intended
`call_id` under **Specific call**. In saved YAML, `expected_generation` guards
against a replacement call and `media_client_id` identifies the owning card or
popup together with its `call_id`. An authenticated user can change a live
camera only on a call they control.

### `voip_stack.set_phone_settings`

Set persistent routing defaults for a selected browser, SIP-account or ESPHome
phone. Select the Phone in the HA action editor; it supplies `device_id`.

Each rule has an action and, when the action needs one, a destination:

| Rule | Fields | When it applies |
| --- | --- | --- |
| Always | `forward_action`, `forward_to` | Every new call. |
| Busy | `busy_action`, `busy_to` | The phone is busy or Do not disturb is enabled. |
| Unavailable | `unavailable_action`, `unavailable_to` | The phone is unavailable or the SIP attempt reports temporary unavailability. |
| No answer | `no_answer_action`, `no_answer_to` | The ringing time ends without an answer. |

| Action | Destination field |
| --- | --- |
| `none` | Not used. Clears the rule. |
| `hangup` | Not used. Ends the call. |
| `forward` | A phonebook name, extension, number or SIP address. |
| `voicemail` | Another phone with an enabled mailbox. Leave it empty for this phone's own mailbox. |
| `number` | A number of the contact linked to this phone: `mobile`, `home`, `work`, `fax` or `other`. |

For example, send busy calls to this phone's voicemail and calls that arrive
while it is off to the person's home number:

```yaml
action: voip_stack.set_phone_settings
data:
  device_id: YOUR_PHONE_DEVICE_ID
  busy_action: voicemail
  unavailable_action: number
  unavailable_to: home
```

`number` follows the saved number when somebody edits it. If the contact has
two numbers of the same type, choose the exact one in the card or the account
settings. A destination without an action still forwards the call, except for
the no-answer rule, which always needs its action.

An enabled popup association keeps an account callable when its app or
dashboard is closed. Without one, a SIP registration or live HA document is
needed. An offered but unanswered call follows the no-answer rule while the
notification opens its frontend.

The remaining fields are:

- `ringing_timeout`: seconds before the no-answer action; zero is unlimited,
  YAML `null` restores PBX inheritance, and omission leaves the value unchanged.
- `outbound_trunk`: preferred line for this phone's outside calls. A line chosen in the call action takes precedence.

Omitted fields retain their current values. An empty string clears that rule.
Known phone destinations are stored by identity, so renaming the destination
does not break the rule. Self-forwarding and unconditional cycles are rejected.
These settings do not move a call already in progress. Explicit automation
routing decisions take precedence; external-call restrictions still apply.

An unset account duration inherits the PBX value from Reconfigure, initially
filled with 120 seconds. Explicit zero means unlimited. A `call_unanswered`
trigger without `for` follows this resolved timeout. With an explicit `for`, the
automation retains its own duration. At the phone deadline, matching automations
have the existing 1.5-second routing decision window before the configured
fallback is committed. A notification alone leaves the fallback in effect;
answering or handing the call to another owner supersedes it. SIP transaction
timeouts remain separate from this application policy.

The shared roster marks policy-controlled destinations for HA routing. Calls
made directly to a physical phone's IP bypass Home Assistant and its policies.
An unavailable forwarding destination produces the normal routing error; it
does not silently fall back to another phone or operator.

For an outgoing Automation announcement, a configured no-answer contact can
redirect the attempt to another supported SIP or ESPHome phone. The `call`
action still returns the same application call reference, so the following
`tts_say` and `hangup` need no changes. Each new destination resolves its ringing
budget through the same policy. Synthesis starts only after the selected phone answers; a failed
replacement ends the action and releases both attempts. An explicit forward
with `on_failure: resume` can start a fresh attempt to the previous destination,
with that destination's resolved budget. A no-answer policy cannot replace this
still-ringing announcement destination with a mailbox; handing an answered
Automation call to voicemail is a separate action.

### `voip_stack.set_account_settings`

Use this administrator action to change a SIP account without re-entering
its other settings. Choose the account in **Phone** or supply its
`device_id`. If you omit the phone, Home Assistant uses the preferred or
only compatible account.

- `person` links the account to a Home Assistant person, for example
  `person.raven`. Omit the field to keep the current assignment. Use
  `person: ""` to clear it. A profile picture is optional.
- `extension`: internal extension published in the central roster.
- `ring_group`: comma-separated ring group memberships.
- `queues`: existing queue memberships, as CSV or a list.
- `conference_group`: comma-separated conference group memberships.
- `conference_ring`: whether HA rings when another participant starts one of
  its conference groups.
- `auto_answer`: persistent Auto Answer preference.

The account action editor no longer offers `send_video`. Existing YAML still
accepts it with the optional call and document selectors, but it changes only
the admitted HA client on an established call. It never saves an account camera
default. Without a valid active client, the action raises a validation error
before saving any other fields. Use `set_send_video` for new camera actions.

The account editor and this action share the same settings. The directory
updates automatically, even if the phonebook sensor is disabled. Assigning a
person leaves [Companion phones](USER_GUIDE.md#android-incoming-calls) and call
permissions unchanged. The DND and Auto answer switches remain available.
If an older automation uses administrative text entities or the conference
ringing switch, follow the [migration steps](BREAKING_CHANGES.md#administrative-account-settings-use-the-account-editor).

## Phonebook services

### `voip_stack.add_contact`

To put a speaker in the directory, select **Media** as the contact type.
Choose an existing Home Assistant player and give it a name. The extension
is optional.

```yaml
action: voip_stack.add_contact
data:
  type: media
  name: Kitchen speaker
  media_player: media_player.kitchen_speaker
  extension: "613"
```

A verified internal caller can now dial `613` or choose **Kitchen speaker**.
You can also dial `media.kitchen_speaker` directly without adding a contact.
VoIP Stack never adds players automatically or creates phone devices for them.

The speaker plays the caller's voice until hangup or the announcement time
limit. It needs to be able to open Home Assistant's signed URL and play a live
audio stream. The call connects when a reader opens that stream. Playback may
start a little later while the device buffers audio. The player's microphone
is never used. Home Assistant asks players with native announcement support to
handle music interruption and resumption. Other players return busy during
playback or pause. Calls arriving through trunks cannot page a speaker.

Ordinary SIP contacts also accept `sip_profile` (`auto` or `dahua`) and
`dahua_audio` (`auto`, `standard`, `pcm` or `symmetric`). The same choices appear in the
contact editor. Explicit audio choices require the Dahua profile. They do not
alter registration state or fabricate a User-Agent. See the
[Dahua setup and comparison guide](DAHUA.md) for direct and trunk examples.

Add or replace one manual central contact. A new contact starts in the
[favorites](ACCOUNTS_AND_CLIENTS.md#choose-the-favorites-of-an-account) of every
SIP account. New contacts keep their native integration rows. An existing panel contact retains its storage location when
the updated fields are compatible.

Useful fields:

- `name`: required.
- `id`: optional stable ID, defaults to name.
- `address`: direct endpoint host/IP.
- `sip_uri`: complete SIP URI.
- `extension`: internal dial-plan alias. For a number-only external contact,
  dial the full number or choose the contact by name.
- `number`: external trunk number.
- `ha_bridge`: force HA routing.
- `transport`, `port`, `rtp_port`: direct SIP/RTP endpoint metadata.
- `tx_formats`, `rx_formats`, `tx_rate`, `rx_rate`, `max_payload_bytes`: optional media metadata. Leave them out unless a device needs them.
- `ring_group`, `conference_group`, `conference_ring`: group membership.

### `voip_stack.remove_contact`

The action exposes one required field named `name`; its value may match the
manual contact's name, stable ID, extension or number.

`add_contact` and `remove_contact` rewrite the whole saved set. If the saved
contacts cannot be read, they fail with an error and change nothing. Correct or
remove the invalid contact, or replace everything with `set_contacts`.

### `voip_stack.find_contacts`

Search the shared phonebook by part of a name, an organization, a category or a
number. The words may be in any order. Use a response variable to read the result.

```yaml
- action: voip_stack.find_contacts
  data:
    query: Alex
  response_variable: found
- action: notify.notify
  data:
    message: >-
      {{ found.contacts[0].name }}:
      {{ found.contacts[0].numbers | map(attribute='number') | join(', ') }}
```

`total` counts the matches and `contacts` holds the first 50:

| Field | Value |
| --- | --- |
| `name` | The name to call |
| `default` | The type that [the name alone calls](DIALING_CONTACTS.md#what-a-name-calls), empty when several numbers have no preferred one |
| `default_number` | The exact number or extension behind `default`. It tells two accounts or two mobiles apart |
| `numbers` | A list with `type` and `number`. Types are `extension`, `mobile`, `home`, `work`, `fax` and `other` |
| `address` | The SIP address of a contact without a number |
| `organization`, `email` | Present only when saved |

Private numbers, hidden contacts and contacts limited to selected accounts are
never returned. To call a result, write `mobile+Alex` as the destination.

### `voip_stack.update_contact`

Change only the given parts of a saved contact. An administrator or an
automation can run it.

```yaml
action: voip_stack.update_contact
data:
  contact: Alex
  mobile: "+12025550114"
  default_number: mobile
```

- `contact`: the contact device or its SIP account device. YAML also accepts
  the exact name.
- `name`, `organization`, `email`: the new value. An empty organization or email
  removes it.
- `mobile`, `home`, `work`, `fax`, `other`: replace, add or remove the public
  number of that type. An empty value removes it.
- `default_number`: `extension` or a type. Write the number itself when two
  share the type.

The same checks as the Contacts panel apply, so a name or number that belongs to
someone else is refused. Private numbers, photos, accounts and visibility never
change. Two numbers of one type are changed in the panel. A synced contact is
changed in its address book.

### `voip_stack.set_contacts`

For a file from **Contacts > Export**, use the panel's
[Import tab](CONTACT_SOURCES.md#import-contacts). It previews the changes.

Replace all manual contacts with a JSON roster document. This acts on both
places that hold manual contacts: panel contacts in the contact store and the
contact subentries, Automation contacts included. A document without a contact
removes it from either. Contacts synced from an address book are never changed.

Dynamic ESP, HA and registered SIP endpoint entries are not manual contacts and
are rebuilt from their live sources.

Supply a JSON array of manual roster records or an object containing a
single `contacts` or `entries` array. The entire service response, a Contacts
panel file, duplicate JSON keys and a list containing a malformed record are
rejected before replacement. An explicit empty list (`[]`) clears the manual
contacts, including automation and media destinations.

### `voip_stack.clear_contacts`

Clear manual contacts only, from both the contact store and the contact
subentries, Automation contacts included. Contacts synced from an address book
and every other roster entry are kept.

### `voip_stack.export_phonebook`

Return the current central JSON phonebook in the administrator-only service
response. The roster is never broadcast on the Home Assistant event bus.

For a downloadable file use [**Contacts > Export**](CONTACT_SOURCES.md#export-contacts).
To reuse individual records with `set_contacts`, read the `roster_json` value
and select the manual records you intend to keep. The full directory also
contains routes that belong to SIP accounts, groups and services.

- `roster_json` holds the directory rows, including manual contacts that are
  not shared. It does not include contacts synced from an address book, so
  restoring it with `set_contacts` never turns synced contacts into manual
  ones.
- With `include_contacts: true`, `contacts` also lists panel and synchronized
  contacts, including unshared entries. Each item has the
  contact fields plus `source_id`, `source_title` (the address book title, or
  `manual`), `share_override` and `shared` (whether phones and cards see it).

Neither field includes credentials, numbers marked
**Hide this number from Phonebook and exports** or
[local links to SIP accounts](CONTACT_SOURCES.md#link-sip-accounts-to-one-contact).
This also applies with `include_contacts: true`. For the shared set that
phones and cards see, see [contact sources](CONTACT_SOURCES.md#share-contacts-with-phones).

### `voip_stack.push_phonebook`

Request a central directory rebuild. Changed directory generations schedule
managed account/directory synchronization; each compatible ESP retrieves its
contacts through LDAP. This compatibility HA service does not send JSON rows
to firmware. Normal synchronization follows directory changes and the device
API inventory. Use the phone's `refresh_ldap_directory` native action when a
new LDAP query is needed with otherwise unchanged configuration.

### `voip_stack.purge_devices`

This retired action is not registered. Remove calls to it from old automations.
VoIP Stack does not own ESPHome Device Registry entries and never removes them;
manage the hardware through its owning ESPHome integration.

## Local SIP endpoint account services

These accounts are for standard SIP endpoints registering to HA: phones,
softphones, ATAs, baresip, pjsua and similar clients.

<table>
  <tr>
    <td><img src="images/create-account-service.png" alt="Create SIP account action"/></td>
    <td><img src="images/create-account-service-filled.png" alt="Filled SIP account action"/></td>
  </tr>
</table>

### `voip_stack.create_account`

Create a local SIP account. To change one preference on an existing account,
use [Configure account settings](#voip_stackset_account_settings). Creating
an account with `replace: true` and no password generates a new password.

- `username`: SIP username and roster ID.
- `display_name`: optional friendly name.
- `person` optionally assigns a Home Assistant person. When replacing an
  account, omit this field to keep the assignment or pass `""` to clear it.
- `password`: optional. If omitted, HA generates one and returns it once in the
  administrator-only action response.
- `enabled`: default true.
- `replace`: allow replacing an existing account. Give every field again:
  an omitted `extension`, `display_name`, `ring_group` or `conference_group` is
  cleared or reset, and an omitted `password` changes the password.
- `extension`: optional internal extension. When set, the endpoint can be
  called by name or extension.
- `ring_group`, `conference_group`, `conference_ring`: group membership.

If a manual password is provided, HA preserves it exactly without echoing the
password in the response, logs or events.

### `voip_stack.remove_account`

Remove a local SIP endpoint account and active registration. This also
permanently deletes its voicemail messages and audio files. To keep them, use
`voip_stack.disable_account`.

### `voip_stack.enable_account`

Allow the account to register again. Home Assistant sends any pending
settings to the linked ESPHome phone when it connects.

### `voip_stack.disable_account`

Block registration and clear current registrations. The account, its
assigned person and its linked phones stay saved. On supported ESPHome
phones, this also stops registration on the managed `ha` line. Other PBX
lines on that phone keep their own settings.

### `voip_stack.rotate_account_password`

Generate a new password, clear active registration and return the replacement
once in the administrator-only action response.

### `voip_stack.list_accounts`

Return configured accounts without passwords in the administrator-only action
response. An assigned account includes its `person` entity ID. Each entry
in `accounts` includes the unrestricted permission
`allow_external_calls` and the saved list `external_call_allowed_numbers`.
An empty list means no exceptions. When `allow_external_calls` is true the
list is retained for the next time external calls are restricted.

## Automation route service

### `voip_stack.set_deadline` / `voip_stack.cancel_deadline`

Arm or cancel an explicit per-call `calling` or `ringing` deadline. Expiry
publishes `calling_timeout_requested` or `ringing_timeout_requested` only when
the call is still in the same state and sequence. A deadline never changes the
route itself.

These call-global controls are administrator-only for authenticated service
callers. Internal Home Assistant automations remain allowed.

Fields for `set_deadline`:

- `call_id`, `phase`, `timeout`.
- optional `expected_state` and `expected_sequence` stale-decision guards.

### `voip_stack.route`

Apply a decision to a pending inbound SIP route request.

This call-global control is administrator-only for authenticated service
callers. Internal Home Assistant automations remain allowed.

Fields:

- `call_id`: supplied by a native VoIP trigger; required for legacy explicit routing actions.
- `action`: `answer_ha`, `decline`, `busy`, `forward`, `bridge`, `default`,
  `cancel`.
- `destination`: forward/bridge destination.
- `status`, `reason`, `decline_reason`: optional terminal response metadata.

Use this while an initial routing decision is pending. A matching native
routing trigger opens that decision window. Without an applicable automation,
the phonebook continues to select the destination.

### `voip_stack.select_inbound_destination`

Select the initial destination while an inbound `route_requested` decision is
pending. This is the normal automation action for initial trunk routing.

- `destination`: required phonebook name, group, extension, registered phone,
  Assist extension, SIP URI or routable number.
- `call_id`: supplied by a native VoIP trigger, including concurrent calls.
  Legacy actions may omit it only when exactly one inbound route is pending.
- `expected_state` / `expected_sequence`: optional stale-event guards.

For incoming SIP calls, you can choose one fallback under **Options**. If the
selected phone is offline before ringing, set `fallback_to_original: true`
to keep the original route, or set `fallback_destination` to another destination.
For example, a weekend rule can send a door call to Office and keep Kitchen as
the original destination when Office is offline. You can also select **Voicemail
for Office** as the destination or the offline fallback. This sends the caller
to `voicemail.Office` to leave a message without ringing Office.

```yaml
action: voip_stack.select_inbound_destination
data:
  destination: Office
  fallback_to_original: true
```

Leave both options unset to keep the usual behavior. Busy phones, Do Not
Disturb, rejected calls and unanswered attempts do not trigger this fallback.
The final destination remains subject to permissions and phone availability.

This action does not forward an already-ringing call. Use
`voip_stack.forward` for that later lifecycle operation.

## Native call event entity

`event.voip_stack_call` is the browsable automation surface for call lifecycle,
routing deadlines and in-call DTMF. Its state is the last occurrence timestamp;
the occurrence type and call envelope are attributes. Raw event-bus messages
are internal transport between the integration and its Event Entities, not a
second public automation API.

Each integration-owned phone Device also exposes a scoped call Event Entity
and an enum call-state Sensor Entity. Those entities remain available for automations
about one room/handset, such as "Casa has rung for 30 seconds" or "Test missed
an incoming call". Use the aggregate entity for PBX-wide logic and
`route_requested`. Every phone has its own Device-owned call-state sensor.

The call-state sensor is durable and therefore supports native state triggers
with `for:`. Its attributes include `call_id`, `direction`, `ingress`,
`peer_name` and `terminal_reason`; `ingress` is `trunk` for provider/PBX calls
and `extension` for locally originated calls. The selected sensor identifies
the phone: an automation on Casa's sensor does not apply to every logical
phone.

## In-call DTMF event entity occurrence

For new rules, prefer the native `voip_stack.dtmf_received` trigger. Automations that operate
gates, locks or other security-sensitive devices must validate the expected
caller/source and digit rather than matching the digit alone.

During an established call bridged by HA, each negotiated RFC 4733
`telephone-event` key or compatible in-dialog SIP INFO key produces a `dtmf`
occurrence on the involved phone Event Entity and on
`event.voip_stack_call`. This does not invoke the initial trunk extension
router and does not transfer the active call.
Detection and event publication are HA-backend features; they add no DTMF
parser, callback or media-loop work to ESP endpoints.

```yaml
triggers:
  - trigger: event.received
    target:
      entity_id: event.casa_call
    options:
      event_type:
        - dtmf
conditions:
  - condition: state
    entity_id: event.casa_call
    attribute: source
    state: Cordless
  - condition: state
    entity_id: event.casa_call
    attribute: digit
    state: "1"
actions:
  - action: lock.unlock
    target:
      entity_id: lock.gate
```

The event carries one key at a time plus both call IDs, caller, callee,
`source`, `source_leg`, diagnostic `side`, and the transport (`rtp_event`,
`sip_info`, or `browser` for the document's keypad). It is available only for calls that pass through VoIP Stack in
HA; direct peer-to-peer ESP calls remain invisible to HA.

See the complete
[in-call DTMF recipe](AUTOMATION_DIALPLAN.md#open-a-gate-with-in-call-dtmf)
for source-leg filtering and security notes.

## SIP diagnostics

### `voip_stack.capture_sip`

Administrator action to record this integration's SIP signaling without SSH,
tcpdump or extra HA OS tools. Required `operation` is `start`, `stop`, `status`
or `clear`. Optional `duration` is 10 to 300 seconds (default 120), used only
for `start`. The action returns a response with capture status, message and
drop counts, size, stop reason and a short-lived `download_url`.

Start before the call and stop after reproducing the failure. Open the returned
`download_url` in your browser to download a Wireshark-readable Upper PDU PCAP. The
capture is bounded to 4 MiB or 20,000 messages and deleted 15 minutes after
stopping. Authorization values are redacted; phone numbers and addresses are
not. A start while active is rejected; a new start after stopping replaces the
previous capture. This records application SIP I/O, not RTP or kernel packets.
See [the capture instructions](troubleshooting.md#capture-sip-signaling-from-home-assistant-including-ha-os)
for the complete procedure and diagnostic limits.

## Announcements in automation calls

`voip_stack.tts_say` speaks to the caller of a contact with `type: automation`.
Choose a `tts_entity_id` (such as a configured Piper or xTTS entity) and
`message`; `language` and provider `options` are optional. `timeout` limits
synthesis and playback together, defaults to 120 seconds and accepts 1-600 seconds.
The action answers the call if needed and waits for the audio to be sent before
returning. It does not play on a room speaker or start Assist.

Native VoIP triggers and a preceding Automation-source Call in the same execution
supply the call identity automatically. Legacy event-based
automations can keep passing `call_id` and `expected_generation` from their
triggering event.
A different automation cannot take over an already claimed call. A stale event
cannot control a later call, even if a SIP Call-ID is reused.

`voip_stack.add_contact` accepts `type: automation`, a required `name`, optional
numeric `extension`, optional `fallback_destination` and `timeout` (inactivity,
1-300 seconds, default 30). Do not provide an address, SIP URI or external number.
For native triggers this limits the initial wait for an automation to take
control. Legacy event-based automations also use it between actions, but not
while TTS is running. With no fallback, the call ends on timeout. A TTS error stops the
HA action sequence unless its standard `continue_on_error` option is enabled.

See [automation contacts](AUTOMATION_DIALPLAN.md#automation-contacts) for examples.

## Native call automations

Native VoIP triggers bind each action to the call that triggered that execution.
`voip_stack.call_received`, for example, can filter `destination: Welcome`
directly. In that automation, omit `call_id` and `expected_generation` from
`voip_stack.tts_say` and `voip_stack.forward`. The binding also survives normal
HA waits and synchronous script calls. Separate calls never share this binding.
Legacy event-based automations can continue supplying explicit identifiers.
The trigger also passes the caller, number, line and queue to your templates.
See [the data passed by each trigger](AUTOMATION_DIALPLAN.md#use-the-data-a-trigger-passes-to-your-automation).

When a native automation finishes, an automation contact still controlled by
that execution ends its call. A successful forward hands the call to the new
destination instead. Observational automations, such as notifications, do not
end calls merely because their action sequence finished.

An unanswered SIP account call can also be taken over by its native
`call_unanswered` automation. For an incoming SIP caller or a browser calling
another SIP account, `tts_say` answers the original caller and releases the ringing
phone. Subsequent actions use that same call. A notification alone leaves the
phone ringing and does not acquire control. The caller can still hang up.

If nobody answers the `Kitchen` account within 30 seconds, this automation
plays a greeting and hangs up. The trigger sets its own delay, so it also
works when the phone has no configured timeout.

```yaml
alias: Kitchen unanswered greeting
triggers:
  - trigger: voip_stack.call_unanswered
    options:
      destination: Kitchen
      for:
        seconds: 30
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      message: "Nobody is available in the kitchen. Please try again later."
  - action: voip_stack.hangup
mode: parallel
```

Use your own TTS entity. A phone answer that wins the race invalidates the
unanswered trigger's control, so the automation cannot interrupt that answer.
A browser call whose SIP destination is still ringing can use this same rule:
the outstanding SIP attempt is cancelled before the automation takes over the
browser caller. The browser keeps its call identity and hangup control. This
does not take over an already answered conversation or an outgoing Automation
announcement, whose application owner is already established.

### `voip_stack.wait_unanswered`

**Wait without answering** keeps an unanswered Automation contact call in its
existing ringing state. `duration` is the number of seconds to wait (default
60, range 1-3600). The contact route sends SIP `180 Ringing`; this action sends
no `200 OK` to the INVITE and starts no audio stream, TTS or physical ringtone.
It rejects an already answered call. Put it before any TTS or keypad action.

The native VoIP trigger supplies the Call-ID automatically. The action claims
that execution's call and suspends the contact's initial inactivity timer while
waiting. Caller cancellation cancels the wait through the existing call owner.
At expiry the next action runs, for example `voip_stack.forward`. If the native
automation ends with the call still unanswered, it ends with SIP `480`, not BYE.
Errors or automation cancellation use the contact's normal fallback policy.

For provider no-answer forwarding, choose a duration longer than the provider's
configured forwarding interval and leave the contact fallback empty. The
provider must implement that forwarding; HA cannot guarantee its policy.
See [the no-answer recipe](AUTOMATION_DIALPLAN.md#leave-an-incoming-call-unanswered).

### `voip_stack.send_dtmf`

Send keypad digits on the current Automation contact's call, or on a selected
phone's established call. The action reuses the negotiated RTP event sender or
the actual SIP INFO dialog, with the existing media transport and cleanup owner.
It does not generate in-band tones when neither sender is available.

Required `digits` accepts 1 to 32 characters from `0-9`, `A-D`, `*` and `#`.
Lowercase `a-d` is accepted and normalized. Optional `duration_ms` defaults to
`160` and accepts `40` to `5000`; `gap_ms` defaults to `100` and accepts `50` to
`2000`.

In a native VoIP call trigger, omit `device_id` to use the same call context as
`tts_say` and `wait_for_dtmf`. The Automation contact answers an incoming call
if needed. After `voip_stack.call` with `source_automation`, the same execution
also selects its outgoing call and generation automatically:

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
  response_variable: keypad_result
- action: voip_stack.hangup
```

When the execution owns multiple calls, select one with `call_id` and
`expected_generation`, using the returned `door_call.call_id` and
`door_call.generation`. An explicit Automation call ID requires its generation.
The call context stays with that execution. Sending digits, speech, playback
and waits share the application's operation lock.

For a normal established phone call, provide its SIP account `device_id`.
Use `call_id` when the phone has multiple calls, `expected_generation` to guard
a stored call reference, and `line_id` to select a physical phone's SIP line.
The existing browser or PBX relay sends the digits with the phone's native
control permission. Automation calls retain the authorization and controller
ownership required by other Automation actions; this action does not take over
an unrelated Assist or mailbox application.

The optional response contains `call_id`, `generation`, normalized `digits`
and the count `sent`. Completion means the sender finished the sequence; it
does not establish that a remote IVR accepted the command. An unauthorized
phone, ambiguous call, changed generation, inactive sender or failed SIP INFO
raises an action error. Ending the call cancels the sequence before the next
digit.

### `voip_stack.ask_question`

Ask a question during a call owned by an Automation contact. Use it after an
incoming call trigger or after that execution's outgoing call has connected.
Save the result with `response_variable`. The action reads the question before
listening. It uses Assist for speech synthesis and transcription only. It
does not pass the reply to a conversation agent or run a voice command.

| Field | What to set |
| --- | --- |
| `message` | Question to read aloud, up to 4096 characters. Include any keypad choices in the question. |
| `answers` | A list of choices. Each needs a unique `id`, a list of complete `sentences` and optionally one `digit`. Phrases and keys cannot select two different choices. Quote numeric keys and words such as `"yes"` in YAML. |
| `pipeline_id` | Optional Assist pipeline with a voice and speech recognition. Defaults to the preferred assistant. |
| `timeout` | Seconds to listen after each prompt, from 0.1 to 300. The default is 10. |
| `retries` | Repeat after silence or an unknown answer, from 0 to 3 extra attempts. The default is one repeat. |

The whole transcript must match a phrase. Case, punctuation and extra spaces
do not matter. Accents do. The result contains `status` (`answered`, `silence`,
`unrecognized` or `hung_up`), the selected `id` or null, `sentence`, `digit` and
`attempts`. A key supplies an empty sentence. Speech supplies an empty digit.
Unavailable speech providers raise an error. A caller who stays silent or
gives an unexpected answer leaves the call available for your next action.

[Build a confirmation step](AUTOMATION_DIALPLAN.md#ask-for-a-spoken-or-keypad-confirmation)

### `voip_stack.wait_for_dtmf`

Wait for keypad input from the caller of an automation contact. The call is
answered if needed. `timeout` is the time to wait for input after answering,
in seconds (default 10, range 0.1-300). A timeout stops any remaining prompt,
returns a result and lets the next HA action run.

Open **Optional prompt** to let callers press a key while the menu is playing.
Select a text-to-speech provider (`tts_entity_id`) and enter a `message`,
with optional `language` and provider `options`. For a recording, choose an
audio file (`media`) as in **Play audio to the caller**. Choose one source
or leave the section empty for a silent wait.

For a single-key menu, collapse **Optional prompt** and open **Options**
directly below it. Set **Maximum digits** to `1` so the first digit completes
the choice immediately. See the [three steps in the editor](USER_GUIDE.md#build-a-keypad-menu).

```yaml
- action: voip_stack.wait_for_dtmf
  data:
    tts_entity_id: tts.example
    message: "Press 1 for reception or 2 for the kitchen."
    max_digits: 1
    timeout: 15
```

The first key stops the prompt and counts toward the input unless it is the
configured end key. A key pressed immediately on answer can skip the prompt.
The total time limit includes preparation, playback and any pauses. Finishing
the prompt leaves the remaining time available for input.

By default, the caller enters a complete sequence and pauses for three seconds.
No end key is required. `1` followed by a pause produces `"1"`; `111` followed
by a pause produces `"111"`, rather than selecting on its first digit.

**Options** contains **Maximum digits** (`max_digits`, default 32, range 1-32),
**Pause between digits** (`inter_digit_timeout`, default 3 seconds, range 0.1-300),
and **Optional end key** (`terminator`, empty by default). The pause is a timer;
the end key is a caller-selected `#` or `*`. Set `max_digits: 1` for
an immediate single-key choice. An explicitly configured `#` or `*` ends input
and is excluded from the result. Existing explicit values keep their meaning.

Use the native **Caller keypad input matches** condition
(`voip_stack.is_dtmf_result`) with **Input collection completed**
(`status: completed`) and the expected digits to choose a branch without a
template or response variable. A pause still returns the existing
`status: timeout` with the complete collected string; reaching the digit limit
or pressing an explicitly selected end key returns `status: received`.
An optional HA response variable retains `{status: received|timeout, digits: "..."}`.

The pause restarts after each accepted digit. The total `timeout` includes the
wait for the first digit, and incoming digits never extend it. When you omit it,
the action uses **Wait for keypad input** under **Reconfigure > General settings >
Advanced settings**, initially 10 seconds.

The wait belongs to the current call and accepts digits from the remote party.
Ending the call cancels playback and input. For a menu that must finish
playing before input starts, keep **Speak to the caller** or **Play audio to
the caller** as a separate step before **Wait for keypad input**. Keys pressed
during an earlier step do not carry over.


### `voip_stack.play_media`

Play a recorded audio file to an Automation call. The **Audio file** field uses
Home Assistant's Media picker; it supplies `media.media_content_id` and
`media.media_content_type`. Choose an uploaded file or a direct HTTP(S) audio
URL. HA retrieves and decodes the file, then sends it over the call's existing
RTP channel. The remote phone does not fetch the file.

Like `tts_say`, this action uses the call selected by the native VoIP trigger.
For an outgoing scheduled call, the preceding `call` in the same execution
selects the call automatically; explicit references are optional. The action waits for transmission to finish and
does not hang up automatically. `timeout` defaults to 120 seconds and accepts
1-600 seconds, including download and decoding. Admin users and automations
can invoke it, subject to the existing call owner/controller checks.

See the [recorded announcement recipe](AUTOMATION_DIALPLAN.md#play-a-recorded-announcement)
for a complete script, supported media and cancellation behavior.

### `voip_stack.set_voicemail_settings`

Configure a phone's mailbox. Select the phone with the native **Phone** device
picker (`device_id` in YAML). New SIP accounts start with voicemail on. Turning
it on does not enable call forwarding. Omitted fields retain their current
values, and renaming the phone preserves the mailbox identity.

**Turning it off deletes everything.** `enabled: false` permanently removes the
mailbox messages, files, PIN and settings. Turning it on again creates an empty
mailbox. To only stop sending calls there, change the forwarding rules of the
phone instead.

New messages are always saved as Ogg Opus. `audio_format` is still accepted for
existing automations and no longer has an effect. See
[Saved files and format](VOICEMAIL.md#saved-files-and-format).

`transcription_enabled` enables automatic transcription for future deposits in
this mailbox. To use the defaults from **Reconfigure > Voicemail transcription**,
enable it without specifying a provider on a mailbox that has no override.
Supplying `stt_entity_id` and `stt_language` sets a persistent override for this
mailbox. Omitting these fields later preserves the override. Set
`transcription_enabled: false` to stop transcription and keep the messages.
The account card shows saved transcripts alongside the original audio.

`max_seconds` limits each message, from 1 to 3600 seconds (initially 180), or
accepts explicit `0` for no message-duration deadline. Hangup, storage quota
and write-failure handling still apply; this does not change mailbox input waits.
Choose one greeting option per action. `greeting_media` uses Home Assistant's
Media picker and must identify a `media-source://` item. `greeting_text` sends
1 to 500 characters to the configured voicemail speech provider. Either option
replaces the previous greeting. `clear_greeting: true` restores the tone alone. A missing
or unavailable greeting falls back to the recording tone. Messages are stored
in HA's media directory, with a combined archive quota of 1 GiB and no automatic
deletion. An empty recording creates no message.

`pin` accepts 4 to 10 digits, or an empty value to disable access from another
mailbox. Only a salted PIN hash is persisted. The shared menu voice and language
are configured once in the integration's native reconfiguration flow, not in
each mailbox. An available TTS entity and supported prompt language are needed
for spoken mailbox access and navigation. Depositing a message with the recording
tone or recorded greeting does not require TTS, and there is no global voicemail
enable switch. Current prompt translations cover
English, Italian, German, Portuguese and Arabic, filtered against the selected engine's
supported languages.

Dial `mailbox` or `*97` to access the calling phone's own mailbox without a PIN.
`mailbox+401` opens the mailbox of extension 401 and `*98` asks for the extension.
Another mailbox requires its configured PIN. Dial `voicemail+401` or `*60401` to
leave a message there. You can change the star codes under **Reconfigure >
Function codes**. During access, 1 selects the next message,
2 deletes the selected message, 3 repeats it, and # ends the call. To select
message 1 directly, send the DTMF sequence `01#` after answer. The initial 0
starts message selection and # terminates the number. Any key interrupts the
prompt without losing that key. Message numbers remain fixed for the call.

SIP phones can subscribe to `message-summary` for their account. The PBX sends
RFC 3842 MWI notifications containing new/old counts. The SIP account state
reflects the same mailbox counts. Removing a phone permanently removes its
mailbox; temporary disconnection or registration expiry does not.

The SIP account card shows **Voicemail** when the phone has messages. Open it
to see the caller, the time and a preview when a transcript is available. The
**Listen** triangle calls that message from the same account and brings back the
call controls. Another active call is never replaced. **Delete** removes the
message directly, also during another call. See
[listen and manage messages](VOICEMAIL.md#listen-and-manage-messages).

### `voip_stack.send_to_voicemail`

Transfer the automation's current call to a phone's enabled mailbox. Choose
**Mailbox** with the native device picker (`mailbox` in YAML). Like `tts_say`,
this action uses the call bound to the native VoIP trigger or to the preceding
outgoing `call` action in the same script execution. An explicit `call_id` and
`expected_generation` remain available for deliberately correlated scripts.

The selected mailbox can belong to a different phone. `skip_greeting: true`
skips its configured audio greeting; the recording tone still plays. For
example, a native unanswered-call automation can run `tts_say` first, then this
action with `skip_greeting: true`.

The action returns after handing the call to the mailbox application. That
application answers if necessary, plays the greeting/tone, records the caller,
and ends the call when its recording limit expires. A remote hangup saves the
message immediately. Completing the originating automation does not cut off
the recording. Do not add `hangup` after this transfer: that execution no longer
owns the mailbox call.

`voip_stack_voicemail_received` reports a saved message's stable `mailbox_id`,
`message_id`, caller, duration and whether it is partial. The `message_id` is the
mailbox folder and [file name](VOICEMAIL.md#saved-files-and-format), such as
`Test/Alex-2026-12-08_16-27-04`. The event contains no
public download URL. A recording or storage failure ends the mailbox deposit
and uses the existing call cleanup; it does not leave a hidden media session.

### `voip_stack.transcribe_voicemail` and `voip_stack.get_voicemail`

Both actions select the message associated with the native
`voip_stack.voicemail_received` trigger. Outside that execution, supply both
`mailbox` (the phone's device picker) and `message_id`. Both return response
data, so set `response_variable` in an automation.

`transcribe_voicemail` requires `stt_entity_id` and `language`. It sends a bounded
PCM stream to the existing HA STT entity and returns text and message identity.
`timeout` defaults to 120 seconds. It does not mark the message read or change
its recorded format.

`get_voicemail` returns `file_path` and `media_source_id` for the saved message
in HA's media directory. It creates no copy and does not mark the message read.
Turn on **Include caller and recording details** (`include_details: true`) to
also get `caller_name`, `caller_number`, `caller_origin`, `created_at` and
`duration`. Turn on **Include saved transcript** (`include_transcription: true`)
to get `transcription_status`, `text` and `language`. It reads the saved text and
does not start speech recognition.
The native trigger already supplies these same references in `trigger.voicemail`.
Deleting a message or its phone removes this same audio file.

See [Voicemail](VOICEMAIL.md#process-a-received-message-in-an-automation) for
complete examples, supported STT input and attachment handling.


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
with an optional `max_seconds` limit (1 through 3600), or explicit
`0` for no recording-duration deadline. `voip_stack.stop_recording`
finishes that recording without hanging up. Both accept `device_id`, optional
`call_id` and `expected_generation`; native call triggers supply call identity.
`voip_stack.get_recording` takes `device_id` and `recording_id` and returns the
saved file's `file_path` and `media_source_id`, without copying it. The normal
HA event `voip_stack.recording_finished` identifies completed or partial files.
See [Record a conversation](CALL_RECORDING.md) for examples and media scope.

Omitting `max_seconds` inherits the configured PBX recording duration, initially
3600 seconds. Changing that configuration applies to new recordings.

`voip_stack.delete_recording` accepts the same `device_id` and `recording_id`
and removes the recording together with its metadata.

## Physical phone provisioning

These actions require administrative access and enabled phone provisioning.
Select a configured physical phone with `device_id` or `phone_id`, except when
refreshing the catalog.

- `voip_stack.provision_phone` queues configuration preparation, waiting until
  the bound lines are idle. It does not reboot or reset the phone.
- `voip_stack.get_phone_provisioning_state` returns desired and downloaded
  revisions. Optional `include_url` defaults to `false`; `true` also returns
  the private `provisioning_url`, which contains a device credential.
- `voip_stack.refresh_phone_profiles` takes no fields and refreshes the catalog
  index. Existing phones keep their pinned profile revision.
- `voip_stack.rotate_phone_provisioning_token` invalidates the phone's previous
  download URL and queues preparation with a new credential. Retrieve and
  configure the replacement URL before the next download.

`downloaded` means HA served a file; it does not prove the phone applied its
settings. See [physical phone provisioning](PHONE_PROVISIONING.md) for setup,
manual URL configuration and state meanings.

## Saved card associations

`voip_stack.reload_card_associations` takes no fields and requires administrative
access. It reloads saved dashboard declarations, including YAML dashboards, and
updates which accounts those cards select. A saved card declaration does not
provide closed-app reception. A valid SIP registration, live associated HA page
or independently enabled popup receiving association keeps an account callable;
loading a saved card does not manufacture a live browser contact. It does not reload the PBX or interrupt calls. Storage dashboard
edits already trigger reconciliation through HA events; this action provides an
explicit reload after changing a YAML file. See
[accounts and clients](ACCOUNTS_AND_CLIENTS.md).


### External-call access in the account editor

On the **SIP account** device, find **Can call external numbers** under
**Configuration**. This switch, **Outgoing caller ID** in the account editor
and `voip_stack.set_external_call_access` all change the same permission.
Existing automations can keep using `device_id` and `allowed`. If an older
automation used the retired **External calls** switch, select the new switch.

The rule follows the account across renames and applies to new calls, forwards
and transfers through a trunk. It preserves any allowed number exceptions.
Existing calls, incoming calls and internal calls continue. Only administrators
and internal automations can change the permission.

See [Account media processing](MEDIA_PROCESSING.md) for the native diagnostic
sensor and optional ESPHome presentation.

### Shared ringing configuration

`route`, `select_inbound_destination` and `forward` accept optional
`ringing_timeout`: omitted inherits the destination account/group and PBX value,
zero is unlimited, and a positive value is the selected attempt's limit. Queue
maximum wait remains an enclosing caller-wait budget. Parking return values
override account/PBX ringing values, including zero for unlimited.
See [ringing policy and migration](RINGING_POLICY.md).

Queue `max_wait` separately accepts `0` for no total caller-wait deadline.
Parking residence also accepts `0`; configure it under **Reconfigure > Call
parking**. Existing positive values and finite form prefills remain unchanged.
These settings leave queue no-agent exits, retry timing, storage quotas and
other bounded operations intact.
