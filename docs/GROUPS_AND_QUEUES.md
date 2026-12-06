# Ring groups and call queues

Ring groups and queues are VoIP Stack service devices in Home Assistant. A ring
group calls its members together and connects the first answer. A queue keeps
callers in arrival order and offers each call to available agents. Conference
groups retain their separate shared-room behavior described in [Groups](GROUPS.md).

## Create and edit a group

Use **Add group** on the VoIP Stack integration to create a ring group or queue.
Choose a name, an optional numeric extension and the member phones. The group
has its own configuration subentry and service device. Its internal identity
stays the same when its name or extension changes.

A group also appears when the SIP account configuration explicitly declares a
new name under **Groups and queues**, or through an explicit firmware/YAML
declaration. Multiple accounts declaring the same name join the same group.
Device membership entities and card pickers select existing groups and do not
create groups from typed text. Their multiple-choice controls need no keyboard
modifiers; clear the selection to leave all selected groups. Firmware/YAML
declarations retain comma-separated names. Queue names are limited to 32
UTF-8 bytes and their declaration list to 240 bytes. Existing HA ring-group
declarations retain their 255-byte text limit. ESP firmware retains its native
group limits of 32 bytes per name and 240 bytes per list.

The central group editor and the fields on individual phones edit the same phone
declarations. In a queue, **Queue members** is one vertical list: add a phone,
drag its handle to change its order, or remove its row. The list contains both
the members and their distribution order. HA displays their existing device
names. A group rename keeps its identity and the agents' existing queue state.

The **Keep empty** setting controls lifetime:

- A manually created group keeps an empty service device by default.
- An automatically created group disappears when its last configured membership
  is removed. A temporary phone disconnection does not remove membership.
- Enabling **Keep empty** preserves an automatic group even with no members.

## ESPHome declarations and offline changes

For maintained native firmware:

```yaml
voip_stack:
  ring_groups: "Reception"
  queues: "Support, 1002"
```

With the native HA integration enabled, the firmware exposes **VoIP Ring
Groups** and **VoIP Queues** configuration texts. To omit the queue text while
keeping the other HA controls, set `ha_integration: { queues: false }`. With
`ha_integration: false`, an optional standalone text can be configured using
the existing text platform:

```yaml
text:
  - platform: voip_stack
    type: queues
    name: VoIP Queues
```

HA persists central-editor and card changes before attempting delivery to an
ESP. An offline change remains pending and is delivered through the existing
ESPHome text entity when it becomes available. Neither a membership change nor
its delivery requests a new SIP registration or integration reload.

A reconnect snapshot cannot replace a declaration already owned by HA. Unknown
and unavailable text states preserve it. A matching text report confirms the
pending value; a subsequent live text change on the same connected ESPHome
owner can update it. Because the native text has no revision token, a local
firmware/YAML change made while HA is offline does not override a declaration
HA already knows. Use the HA editor after reconnect to change that declaration.
The first declaration from a previously unknown phone is imported normally.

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
time per ring attempt, 1 second without any available online agents before fallback,
1 second between retries and no wrap-up delay. Fallback destination and waiting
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

## Actions

| Action | Fields |
| --- | --- |
| `voip_stack.set_phone_queues` | `phone`, `queues` as CSV text or a list of names. |
| `voip_stack.set_phone_memberships` | `phone`, `field` (`queues` or `ring_group`), `value` as CSV text or a list. |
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
SIP domain, replacing `<groupid>` with the queue's stable group ID:

- `queue-login+<groupid>` toggles its own state between logged out and available.
- `queue-pause+<groupid>` switches a paused phone to available; otherwise it sets
  the phone to paused. Using it while logged out therefore logs in as paused.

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

The queue editor derives membership and order from **Queue members**. The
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

The common `fallback` is inherited by empty specific exit settings:
`fallback_full`, `fallback_timeout`, `fallback_no_agents`, `fallback_disabled`
and `fallback_removed`. Their reasons remain distinct in activity. Without a
fallback, a full queue rejects admission with SIP 486; a caller already answered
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
