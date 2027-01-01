# Ring groups and call queues

Ring groups and queues are VoIP Stack service devices in Home Assistant. A ring
group calls its members together and connects the first answer. A queue keeps
callers in arrival order and offers each call to available agents. Conference
groups retain their separate shared-room behavior described in [Groups](GROUPS.md).

## Create and edit a group

Use **Add ring group or queue** on the VoIP Stack integration to create a ring group, queue or
conference group.
Choose a name, an optional numeric extension and the member phones. The group
has its own configuration subentry and service device. Its internal identity
stays the same when its name or extension changes.

To show the team name with the caller, or to give a ring group or queue its own
sound, open **Caller display and ringtone** in the same editor. See
[Caller labels and distinctive ringtones](DISTINCTIVE_RINGING.md).

Use the **Enabled** switch on the service device for a ring group, queue,
conference group or paging group. Automations can use `switch.turn_on` and
`switch.turn_off` on that same entity. Editing the members leaves the saved
switch position alone. Disabling the entire device in Home Assistant blocks
new calls even if the switch was on. Re-enabling the device restores the
saved switch position. A disabled queue retains its members and uses its
configured disabled fallback.

A phone's account editor, membership entities, card and membership actions
select existing groups. Entering a new membership name does not create a group;
create it with **Add ring group or queue** first. Ring, queue, paging and conference pickers
use the same checkbox controls. Select several groups, reopen the list to add
another, or clear the selection to leave them. Existing conference memberships
are retained when their groups acquire a native configuration and device.
Existing firmware and YAML memberships are imported during the upgrade. New
memberships belong to the PBX account; the ESP firmware does not declare them.
HA action fields continue to accept comma-separated names. Queue names are limited to 32
UTF-8 bytes and their declaration list to 240 bytes. Existing HA ring-group
declarations retain their 255-byte text limit. These limits apply to HA's saved
memberships; group membership is no longer declared by ESP firmware.

The central group editor and the fields on individual phones edit the same phone
declarations. In a queue, **Members in order** is one vertical list: add a phone,
drag its handle to change its order, or remove its row. The list contains both
the members and their distribution order. HA displays their existing device
names. A group rename keeps its identity and the agents' existing queue state.

On the VoIP Dashboard Card, open **Options** and select an existing queue
under **Queues**. If the list is empty, administrators can follow **Open
VoIP Stack settings** to create a group.

Under **Your status in each queue**, choose **Logged in**, **Paused** or
**Signed out** for each queue separately. Pausing or signing out keeps your
membership and position in the list. Clear the membership checkbox only
when you want to leave the group. A phone using the same account can also
change that state with [SIP keys](#sip-keys-and-blf).

The **Keep empty** setting controls lifetime:

- A manually created group keeps an empty service device by default.
- An automatically created group disappears when its last configured membership
  is removed. A temporary phone disconnection does not remove membership.
- Enabling **Keep empty** preserves an automatic group even with no members.

## Memberships on ESP phones

Choose the ESP's existing SIP account in the group editor, or select existing
memberships on that account. The same controls apply to ordinary SIP phones.
Changes are stored by HA and apply to group calls without a new SIP
registration or firmware update.

Group declarations, group text entities and the conference-ringing switch are
retired from the ESP firmware. Existing memberships are imported into the PBX
once. An older phone republishing its old group settings cannot overwrite those
memberships. Its retired ESPHome controls may remain visible until its next
firmware update; use the VoIP Stack account controls instead.

Upgrade HA and check the imported groups before rebuilding firmware. Remove the
retired YAML keys as described in [Breaking changes](BREAKING_CHANGES.md#group-membership-selects-existing-groups).

## Queue agent state

Each phone's participation is independent for each queue:

| State | Meaning |
| --- | --- |
| `available` | Logged in and eligible when the phone is reachable and free. |
| `paused` | Logged in, temporarily excluded from new queue offers. |
| `logged_out` | Excluded until explicitly logged in again. |

A newly created membership starts as `available`. Existing logout and pause
states persist across reconnects and HA restarts. The phone card displays these
states and changes them without modifying the membership declaration. A busy,
offline or wrapping-up phone is not eligible merely because its state is
`available`.

Queue defaults are 10 waiting callers, 60 seconds maximum wait, inherited PBX
time per ring attempt, 1 second between retries and no wrap-up delay. A new queue
does not wait when no operator is available: **Wait without operators** starts at
`0`. Fallback destination and waiting
audio are empty by default. Configure them on the queue device or with
`voip_stack.configure_queue`.

Set **Maximum wait** (`max_wait`) to `0` to remove the caller's total waiting
deadline. The 60-second initial value and existing saved positive limits are
preserved. Zero does not remove admission limits, no-agent fallback, retry
delays, per-offer ringing policy, or operator eligibility checks. In particular,
an unlimited maximum wait does not override a configured no-agent exit.

These timers belong to the queue. An unanswered 20-second offer releases the
phones, then the same caller can be offered again after the retry delay. Their
cards can briefly return to idle between offers while the caller keeps the
same place and call. The maximum wait includes ringing and retry pauses, so the
last offer may be shorter.

A phone's personal no-answer timeout and voicemail rule apply to direct calls.
They do not take over an offer from a queue. When the queue's maximum wait
expires, it uses its own timeout destination, then its common fallback if the
specific destination is empty. Without either destination, it ends the call.
For example, a fallback to `Casa` starts an ordinary call with Casa's personal
rules; `voicemail.Casa` deposits directly in Casa's enabled mailbox. To keep one
continuous ring-all offer until the queue's deadline, set the ring time per
attempt to zero. The queue maximum wait still applies. Existing explicit
20-second offers and 30-second ring-group policies survive migration; only
inherited values use the PBX setting. See [ringing policy](RINGING_POLICY.md).

## Decide when callers can enter and stay

Open the queue editor and expand **Queue limits**. New queues check for a
logged-in operator before answering or starting music. If everyone is offline,
paused, signed out or on Do not disturb, the caller goes straight to the
configured destination. A busy colleague still counts. Callers hear the
chosen music until someone answers or the configured waiting limit expires.

The example below shows an alternative for a desk that accepts callers
even before the first operator signs in. Choose **Always** at entry and
set **Wait without operators**, under **Ringing and timing**, to the time you want
to allow.

<img src="images/queue-join-stay.png" width="390" alt="Queue limits with Always selected for entry and at least one online, unpaused operator required for callers to keep waiting">

| Condition | Who counts |
| --- | --- |
| Always (`always`) | The condition always passes, even with no members. Capacity and queue opening still apply. |
| At least one logged-in operator (`logged_in`) | Includes paused and offline members who are still logged in. |
| At least one online, unpaused operator (`online`) | Includes busy, ringing and reserved members, Do not disturb and after-call pauses. |
| At least one operator ready to answer (`ready`) | Requires a free, reachable, logged-in operator. |
| Custom exclusions (`custom`) | Select which states to exclude at entry (`join_exclude`) or during the wait (`stay_exclude`). |

The caller cannot serve their own call. A logged-out operator never counts
as staff. The custom choices are `paused`, `offline`, `busy`, `dnd`, `ringing`,
`reserved` and `wrap_up`. A reservation or ring for this same caller does not
make the caller lose their place. Eligibility to ring an agent still requires
a free phone, even when the policy permits waiting for a busy one.

New queues use `custom` for both checks, excluding `paused`, `offline` and
`dnd`. Both grace periods start at zero. Existing queues retain their settings.
For an older queue, check **Allow callers to join** and **Keep callers waiting**
separately. A saved `join_when: always` still allows entry without operators.
The **Entry grace period** (`join_wait`) defaults to zero. A positive duration
reserves a place and counts toward the maximum wait. If the condition is
satisfied during the grace period, normal distribution starts. Once admitted,
only the waiting condition applies. **Wait without operators** (`no_agent_wait`)
starts when that condition fails and resets when it recovers. It also applies
while an offer is ringing and while the welcome is playing, so a long greeting
does not postpone it. Zero makes the corresponding decision immediate.

To let callers leave a message when that timer expires, enable the
[SalesMail mailbox](VOICEMAIL.md) and choose `voicemail.SalesMail` under
**Fallback destinations > Fallback without operators**. Leave this field
empty to use the **Common fallback** instead.

<img src="images/queue-fallback.png" width="390" alt="Fallback without operators sends the caller directly to the SalesMail mailbox">

### Add a backup team

Choose **Level** beside an operator in **Members in order**. The first level is 1.
Under **Ringing and timing**, set **Time before adding the next level** in seconds.
Each interval makes one more configured level eligible, up to 16. The
current offer is bounded by the next opening. The next attempt includes
earlier levels, so the first team can still answer. **Skip levels with no
free operators** opens the next staffed level immediately. With the timer
at zero and skipping disabled, the existing strategy uses all members.
The FIFO and reservations across queues still apply.

### Let callers hear their position or leave a message

Under **Hold audio**, enable **Play a waiting tone when no music is selected**
for a short, quiet cue every 10 seconds. It pauses for announcements and
stops when someone answers. A selected recording takes priority. The option
defaults to off and is also available as `waiting_tone` in `voip_stack.configure_queue`.

Under **Hold audio**, add a row in **Caller messages and operator confirmations**.
Choose an audio file or enter a message and select the text-to-speech provider.
Speech can include `{queue}` and `{position}`. The first caller is number 1.
When a caller leaves the queue, the next caller moves up immediately. An
operator can take that call while the previous caller hears the exit message
or waits for the fallback phone to answer.

<img src="images/queue-caller-messages.png" width="400" alt="Hold audio with a voice, a welcome, the caller's position and an operator confirmation">

For recordings, select **Queue position** and set **Only for position** to
play a specific recording for that place. An empty position applies to all
other places. Use only one row for each event or specific position.

**Welcome** plays once. The position and periodic messages repeat at the
**Announcement interval** (30 seconds by default). Hold music resumes from
where it stopped, and callers a message does not concern hear no
interruption. A configured exit
recording or speech plays before leaving. A prompt on an otherwise refused
entry answers the call so the message can be heard. With no prompt the
existing unanswered fallback behavior is preserved. Operator confirmations
play to the operator who dialed the authenticated login or pause key, after
the state changes. They are optional for login, logout, pause and resume.

Under **Fallback destinations**, configure a single **Key to leave the queue**
and its destination. The key works during the greeting, music and agent
ringing. Leave it empty to disable it. The caller needs negotiated keypad
events or SIP INFO. A caller can use the key to reach an Automation contact
that offers a callback or selects a destination by calendar.

This example updates an existing Support queue. Replace the account, TTS
provider and destination names with your own. The service uses the same
settings as the editor. Omitted fields keep their saved values.

```yaml
action: voip_stack.configure_queue
data:
  queue: Support
  join_when: logged_in
  stay_when: online
  join_wait: 0
  no_agent_wait: 3
  max_wait: 90
  strategy: ring_all
  agent_levels:
    - phone: Night desk
      level: 2
  escalate_after: 20
  skip_empty_levels: true
  fallback_join_empty: Closed office
  fallback_no_agents: Closed office
  fallback_timeout: Record a message
  exit_key: "9"
  fallback_key: Request callback
  announcement_tts: tts.home
  announcement_language: en
  announcement_interval: 30
  announcements:
    - event: welcome
      message: Welcome to support. Press nine for a callback.
    - event: position
      message: "Your position in {queue} is {position}."
    - event: periodic
      media: media-source://media_source/local/thank-you.wav
    - event: login
      message: "You are signed in to {queue}."
```

### Handle several exits in one automation

If every caller should leave a message when the queue is empty, choose
the department mailbox directly under **Fallback destinations**. For a
mailbox on extension **3000**, you can also enter `voicemail+3000`.

Use an automation when the same queue exit should lead to different places.
For example, the front desk can route a call from an authenticated door
phone to a backup team and send outside callers to voicemail. Check the
original account for the door phone before applying the public call rule.

Choose an Automation contact as the destination for each exit you
want to handle. In **VoIP call received** select its **Automation contact device**.
**Reason for leaving the queue** reads `trigger.call.queue_exit_reason`.
The event also carries the queue's stable `trigger.call.queue_id`. Direct
calls to the contact do not have a queue exit reason. Keep an explicit
default branch for them. The event names for recorded or spoken messages
use the last column below.

| Exit | Destination | Reason | Message |
| --- | --- | --- | --- |
| Entry condition failed | `fallback_join_empty` | `queue_join_empty` | `join_empty` |
| Waiting condition failed | `fallback_no_agents` | `queue_no_agents` | `no_agents` |
| Maximum wait | `fallback_timeout` | `queue_timeout` | `timeout` |
| Caller pressed the exit key | `fallback_key` | `queue_key` | `key` |
| Queue full | `fallback_full` | `queue_full` | `full` |
| Disabled | `fallback_disabled` | `queue_disabled` | `disabled` |
| Removed while waiting | `fallback_removed` | `queue_removed` | `removed` |

**Original authenticated SIP account** selects the local SIP login
verified at the initial INVITE. The field
`trigger.call.original_caller_account_username` follows the retained call
through forwarding and transfers. A provider presenting the same caller
number cannot satisfy that filter. A shared account identifies the login,
so give a door phone its own account if its calls need special handling.
For a public caller, select **SIP trunk** and the incoming line. The
corresponding fields are `trigger.call.ingress` and
`trigger.call.inbound_trunk_id`. For schedules, use Home Assistant's
time or calendar conditions and the existing **Forward call** action. The
cookbook has a complete example that
[calls the person on call](AUTOMATION_DIALPLAN.md#send-department-calls-to-the-person-on-call).

## Actions

| Action | Fields |
| --- | --- |
| `voip_stack.set_phone_queues` | `phone`, `queues` as CSV text or a list of names. |
| `voip_stack.set_phone_memberships` | `phone`, `field` (`queues`, `ring_group`, `paging_groups` or `conference_group`), `value` as CSV text or a list of existing groups. |
| `voip_stack.set_queue_agent_state` | `queue`, `phone`, `state` (`available`, `paused`, `logged_out`), optional pause `reason`. |
| `voip_stack.get_queue_state` | `queue`, optional `phone`; returns queue and member state. |
| `voip_stack.configure_queue` | `queue` and the policy fields to change. |
| `voip_stack.get_queue_activity` | `queue`, optional `since`, `until`, `limit`, `cursor`; returns Recorder events. |
| `voip_stack.get_queue_metrics` | `queue`, optional `since`, `until`; returns admission-cohort metrics. |

Phone selectors accept an existing phone identity or device. Queue selectors
accept its stable group ID, name or configured extension. The actions enforce
the caller's permissions; queue policy and full queue-state inspection require
administrative access.

For example, an automation can pause one phone without changing its other
queues:

```yaml
action: voip_stack.set_queue_agent_state
data:
  queue: Support
  phone: Reception
  state: paused
```

## SIP keys and BLF

An authenticated SIP phone can dial or subscribe to these user parts at the HA
SIP domain. Use the queue extension, name or stable group ID after the plus
sign. For example, for a queue on extension 1002, configure these two keys.

- `queuelogin+1002` signs the agent in or out.
- `queuepause+1002` starts or ends a pause. A signed-out agent joins paused.

For a phone without letters, [choose a numeric prefix](FEATURE_ADDRESSES.md#keypad-aliases)
for either function. With `*45` as the login prefix, dial `*451002`.

VoIP Stack provisions the same value for the button and its lamp. Existing
`queue-login+1002` and `queue-pause+1002` keys still work, even if the
phone drops the hyphen only when dialing. Keep any hyphens in the queue
name itself. The older forms `queue-login+<groupid>` and
`queue-pause+<groupid>` remain valid for installed phones.

These controls resolve the authenticated calling/subscribing phone. They do
not accept another agent's identity and require that phone to belong to the
queue. The login resource reports SIP dialog state `terminated` while logged in
(including paused) and `confirmed` while logged out. The pause resource reports
`confirmed` while paused and `terminated` otherwise. Common BLF settings show
terminated as green and confirmed as red; the physical colors depend on the
phone's lamp policy. Ordinary call BLF keeps its normal call-state meaning.

The local automated tests cover HA configuration, synchronization, service and
dialog-info contracts. They do not establish physical lamp behavior or acoustic
quality on a particular phone.

## Distribution and exits

`strategy` defaults to `ring_all`. The alternatives reuse the same global phone
reservation owner:

- `ring_all`: offer to all eligible members together. The list order does not
  establish a ringing priority.
- `round_robin`: remember the last operator actually offered a call, including
  across restarts, and continue around the configured list. An unavailable phone
  or a failed preparation does not advance the cursor.
- `longest_idle`: offer to the eligible phone whose last conversation ended
  longest ago, including ordinary calls outside a queue. The list breaks ties.
- `ordered`: offer in configured order and escalate after an unsuccessful
  attempt.

The queue editor derives membership and order from **Members in order**. The
`configure_queue` action retains its `agent_order` field for automations that
only change priority; it accepts existing members, and unlisted members follow
in their existing order. Opening an older queue preserves its preferred order
and appends its other members to the editor list. No data changes until Save.

Sequential strategies reserve only the current candidate. Other queues may
still use another eligible phone. Callers remain FIFO within their queue; there
is no priority or aging policy between queues in this release.

`auto_pause_after` is disabled at `0`. Set it to `3` to pause an operator in
this queue after three consecutive offers that actually rang and timed out.
Busy, DND, offline, cancelled offers and losing legs do not count as missed
answers. A successful answer or setting the operator available clears the
counter. The pause reason is `no_answer`; other queues retain their state.

Empty specific destinations inherit the common `fallback`. An empty
`fallback_join_empty` first tries `fallback_no_agents`. Their reasons remain
distinct in activity. Without a fallback or announcement, a full queue
rejects admission with SIP 486. A caller already answered
is terminated through its existing call owner. A transfer between two distinct
queues preserves the caller and replaces the admission atomically. The same
queue cannot immediately re-enter itself, and genuine routing loops remain
bounded.

`get_queue_state` includes unavailable reasons, reservation queue and attempt,
remaining wrap-up, last answer/end, consecutive misses and the oldest waiting
call. The phone card shows the primary exclusion reason beside the queue name, with
additional detail in its label tooltip.
Wrap-up starts when the connected conversation ends, not when it is answered.

## Activity and metrics

Each queue device has an activity event entity. The raw versioned
`voip_stack.queue_event` occurrences are recorded by Home Assistant Recorder
and described in Logbook. Admission, offer, answer, exit and operator changes
have separate identities; multiple attempts are not multiple incoming calls.
No audio, credentials or SIP header dumps are retained in these events.

The two history actions require administrative permission. They default to the
last 24 hours, accept timezone-qualified ISO timestamps and limit each window to
31 days. Activity is paginated (`limit` 100 by default, maximum 1000). Reuse the
returned `next_cursor` with the same queue and window. Retention and event
exclusions are controlled by Recorder. Without Recorder, calls still work and
history reports that it is unavailable.

Metrics select admissions in `[since, until)` and evaluate their state as of
`until`. They distinguish pending, answered, abandoned, timeout, transfer and
rejected calls. Wait statistics include completed waits only; pending calls are
not counted as successful zero-wait answers. Operator workloads and talk time
come from answered/completed conversations. An admission before the requested
window is not counted as a new call just because its exit occurs inside it.
These are operational counters, not a contractual service-level guarantee.

The distribution semantics follow the established ideas documented in
[Asterisk queue configuration](https://github.com/asterisk/asterisk/blob/master/configs/samples/queues.conf.sample)
and [FreeSWITCH call queues](https://developer.signalwire.com/freeswitch/applications/call-queues/).
Their settings are not copied into an extra PBX engine: HA endpoints, sessions,
Recorder and the existing fork/reservation owners remain authoritative.

## Native operator controls and exit classification

Each queue device has a native Select entity for every configured member. Select
`available`, `paused` or `logged_out` using the same authorized queue state action
used by automation and BLF keys. Offline status, DND, reservation and remaining
wrap-up are separate eligibility facts; changing login state does not remove the
member from the queue. These controls update from the queue owner, without
periodic polling.

The queue login and pause resources use the SIP states documented in
[SIP keys and BLF](#sip-keys-and-blf). On phones using the common green/red
mapping, logged-in is green, logged-out is red and a paused pause-key is red.

A successful fallback preserves its original exit cause, such as `queue_timeout`
or `queue_no_agents`, in `reason` and `outcome`. The separate `disposition` states
whether it was forwarded, ended, rejected or completed, and `destination`
identifies a forwarded target. Thus a successful transfer does not erase why the
caller left the queue. Existing historical records are not rewritten.

Disabling a queue controls its admission policy. Its dial-plan address remains
resolvable so `fallback_disabled` can run, including a transfer from another
queue. A disabled queue without a fallback rejects admission without destroying
a still-recoverable source application.
