# Call flows

This document explains what happens on the wire and in Home Assistant for the
main call paths. It is intentionally operational: when a call behaves oddly,
start here and compare the observed log path against the expected path.

![SIP call-flow sequences](images/call-flow-sequences.png)

## Common pieces

Every call has these layers:

- SIP signaling: INVITE, 100 Trying, 180 Ringing, 200 OK, ACK, BYE, CANCEL.
- SDP negotiation: each leg negotiates its own RTP format.
- RTP media: direct endpoint media or HA-anchored relay/mixer media.
- Call registry: HA tracks source call ID, destination call ID, relay, client,
  pending invite and account state.
- Phonebook resolver: maps the dialed target to a route action.
- SIP identity: URI users provide stable routes, quoted display names preserve
  human names, and RFC 4916 can report the selected callee after answer.

For incoming trunk calls, a unique match for the calling number takes
precedence over the provider's SIP `From` display name. Otherwise the
provider's display name is used, or the number as received, including any
leading `+`. The original `caller_name` and `caller_number` remain distinct.
Anonymous and privacy-marked calls keep their private presentation. A local
authenticated account keeps its explicit SIP display name.

A ring group or queue can add a label while its recipients ring. For example,
the Sales team sees `Sales - Alex`. If the call falls back to Support, that
team can show `Alex - Support`. A direct extension has no department label.
The number in the SIP URI stays the same throughout. The PBX checks ringtone
profiles in order, starting with the caller, then the current group or queue,
and finally the incoming trunk. It uses the first available profile.
Compatible local SIP phones receive a configured
`Alert-Info` key. The PBX omits this optional hint when it would exceed the
UDP size budget. Paging keeps its separate auto-answer instructions.

When an endpoint answers a call dialed by extension, it can return its
canonical name in a connected-identity UPDATE after the initial ACK.

## ESP to ESP direct

1. ESP A selects `ESP B` from its synced phonebook.
2. The entry has a direct address/SIP URI and does not require `ha_bridge`.
3. ESP A sends SIP INVITE directly to ESP B.
4. ESP B rings or auto-answers depending on its own config.
5. RTP flows directly between ESP A and ESP B.
6. HA observes state through ESP sensors but does not route media.

Expected HA behavior: no `route_requested` event.

## ESP to a browser client

1. ESP dials the SIP account name or extension, for example `Casa` or `666`.
2. ESP sends the call to HA.
3. HA resolves the target as `answer_ha`.
4. HA sends `100 Trying` then `180 Ringing`.
5. The SIP account state becomes `ringing`.
6. An admitted browser client of that SIP account may answer.
7. On answer, HA sends `200 OK` with SDP and the browser audio WebSocket binds
   to the call.
8. On decline/hangup, HA sends the appropriate SIP final response or BYE.

If SIP account DND is enabled, HA returns `486 Busy Here` with terminal reason
`dnd`.

If SIP account is already ringing, in call or has an active browser media
session, HA returns `486 Busy Here`.

![Browser, Home Assistant and ESP media path](images/browser-ha-esp-path.png)

## HA/Card to ESP

1. The card sends `voip_stack.call` with the selected target.
2. HA resolves the target from the canonical directory. The phonebook sensor is a diagnostic projection.
3. For a SIP account, HA uses its current registered Contact bindings and configured call policy.
4. The SIP account state moves to `calling`.
5. If the ESP rings, HA state becomes `remote_ringing`.
6. If the ESP answers, HA state becomes `in_call`.
7. If the call terminates, HA stops the client, relay/media reservation and
   updates the account state to a terminal state.

The card does not decide routing and does not filter the phonebook. It displays
the central roster and mirrors SIP account state.

See the [historical recording of Home Assistant calling an ESP endpoint](https://github.com/n-IA-hane/esphome-intercom/blob/ded4014ab83e1c73333b377e867490450afaa24b/docs/images/call-from-home-assistant-to-esp.gif).

## ESP mirror card to target

1. The ESP mirror card is bound to one ESPHome device.
2. Contact next/previous buttons press that ESP's own contact-cycler controls.
3. The normal Call button presses the ESP call control for the currently
   selected contact.
4. The keypad/manual target view sends the typed target to the same ESP
   `start_call` action.
5. The ESP first resolves the target through its local synced phonebook. Direct
   SIP targets can be called by the ESP itself.
6. If the target is not locally direct, the ESP sends the call to HA and HA
   applies the central dial plan: extension, group, registered SIP endpoint,
   trunk number or reject.

The keypad is not a second HA-only routing path and it must not overwrite the
ESP selected-contact sensor. Closing the keypad returns to the ESP contact
cycler.

![ESP route resolution](images/esp-route-decision.png)

## Registered SIP endpoint to registered SIP endpoint

1. Endpoint A registers to HA with a local SIP account.
2. Endpoint B registers to HA with a local SIP account.
3. Endpoint A sends INVITE to HA, target `EndpointB` or B's `extension`.
4. HA recognizes A as a registered endpoint and uses the central dial plan
   immediately.
5. HA resolves B to B's current Contact URI.
6. HA sends INVITE to B and bridges the SIP/RTP legs.
7. B's final response is propagated back to A.

Expected log shape:

- `SIP RX INVITE sip:<target>@<ha>`
- `SIP TX INVITE <target>@<registered-contact-host>:<port>`
- `SIP bridge registered ... target=<target>`

Unexpected log shape:

- `SIP route requested ...` for ordinary registered endpoint calls. That means
  the call left the canonical dial plan and went into the automation fallback.

See the [historical recording of a SIP bridge across transport boundaries](https://github.com/n-IA-hane/esphome-intercom/blob/ded4014ab83e1c73333b377e867490450afaa24b/docs/images/cross-transport-bridge.gif).

## Unknown or unregistered caller

1. The listener validates the request transaction and determines its admission
   path before allocating a new call.
2. HA identifies a configured trunk, a current locally owned SIP leg or an
   account authenticated by SIP Digest. A network-reachable unknown peer does
   not gain access through the destination phonebook.
3. An ESP checks its recognized PBX bindings. A direct peer requires the
   explicit `registration.accept_direct_calls` option.
4. An admitted request proceeds through destination routing, busy/DND checks
   and SDP negotiation. An idle direct ESP rings for manual answer when its
   configured direct-call policy and media contract permit the call.

Registration publishes reachability. Admission determines whether a new
request may use it. See the [architecture](ARCHITECTURE.md) and
[registered ESP accounts](ESP_REGISTRATION.md) for the current owners.

## In-dialog hold or media update

1. A call is already established with its original negotiated media.
2. One peer sends an in-dialog INVITE or UPDATE carrying an SDP offer.
3. An ESP endpoint rejects changes to its established audio contract with
   `488 Not Acceptable Here`, but can accept compatible video add/remove or
   direction changes through its existing media owner. Active video retargets
   and incompatible formats remain rejected. Use the
   [compatibility table](ARCHITECTURE.md#in-dialog-media-compatibility) for the
   exact scope; a rejected offer preserves the original dialog and media.
4. An HA-owned dialog validates the offer against the live media owner. A
   compatible audio change or direction/hold/resume update is answered and
   committed once without rerunning the dial plan or creating a second call.
5. An established HA video stream may change direction or RTP endpoint while
   keeping a compatible codec contract. A direct HA-browser dialog may add or
   remove compatible video. When a SIP-to-SIP bridge receives video on an
   audio-only call, HA first sends a matching re-INVITE on the other dialog,
   prepares a direct or transcoded video relay, then answers the source offer.
   A rejection on either leg leaves the original audio session usable.
6. A successful re-INVITE follows the normal 2xx/ACK transaction. If ACK never
   arrives, HA terminates the uncertain dialog; UPDATE needs no ACK.
7. Either peer can later send BYE and both sides clean up the active call.

HA never adds video without a peer offer. The paired outbound re-INVITE is the
B2BUA continuation of the source offer, not an unsolicited media upgrade.

An offerless UPDATE is accepted as a session refresh. For an offerless
re-INVITE, HA sends the current compatible media contract as a new offer in the
`200 OK` and commits the remote answer only after it arrives in the ACK. A
missing or incompatible delayed answer terminates the dialog explicitly.

An initial INVITE without SDP follows the same RFC 3261 delayed-offer contract.
HA reserves the source RTP port before signaling, sends its offer in the first
`200 OK`, validates the answer carried by ACK, then continues through the same
browser, Assist, registered-phone or trunk router used by an ordinary INVITE.
The reservation is transferred to that route owner, never allocated a second
time, and invalid or missing ACK media closes the confirmed dialog with BYE.

## Registered SIP endpoint to HA

1. Registered endpoint calls `Casa` or HA's extension.
2. HA resolves the target as `answer_ha`.
3. HA sends `180 Ringing` immediately and updates SIP account state.
4. If the caller sends CANCEL before answer, HA returns `487 Request
   Terminated` and clears pending state.

This path is a useful regression test for TCP SIP clients. The SIP listener
must send the `180` response before any slow UI/event work can delay the
transaction.

## HA forward to registered SIP endpoint

1. An HA-owned inbound/ringing call already exists.
2. HA service `voip_stack.forward` is called with that `call_id`, or without it
   when exactly one call is forwardable on the selected logical phone; the
   destination is, for example, `SvcPhone` or extension `761`.
3. HA resolves the registered endpoint to its current Contact URI and replaces
   the destination leg while preserving the source call.
4. HA must not rewrite the destination to `sip:<target>@<ha-ip>`.

If it does rewrite to HA itself, the call loops into the inbound router and
appears as `route_requested`. That is a bug.

Use `voip_stack.call`, not `forward`, when there is no existing source call.

## Ring group

1. Caller dials a group such as `Home ring group`.
2. HA resolves a roster entry with `metadata.group_type = ring`.
3. HA sends `180 Ringing` to the caller.
4. HA forks INVITE to all callable members except the caller.
5. Busy/declined members drop out.
6. First member to answer wins.
7. HA cancels the remaining forks.
8. HA bridges caller to the winner and reports `answered_by`.
9. Hangup from either side propagates to the other side.

Caller cancellation before answer must cancel every fork and release every RTP
reservation.

## Conference group

1. Caller dials a group such as `CG Casa`.
2. HA resolves a roster entry with `metadata.group_type = conference`.
3. Caller joins the HA conference room immediately.
4. If configured, HA invites members listed in `ring_members`.
5. Invited members that answer join the room. There is no winner.
6. Members without conference ringing can still join manually by calling the
   group.
7. A browser client can join like other phone clients.
8. The room ends when the last participant leaves.

Conference media is HA-mixed. Each participant receives the N-1 mix: everyone
except itself.

## Trunk outbound

1. Caller dials an external number or a contact with `number`.
2. HA checks that no internal `extension` owns that target.
3. HA requires the selected trunk to be enabled and ready: a current
   registration for a registered trunk, or an active runtime with configured
   trusted networks for a static trunk.
4. HA creates a trunk SIP client leg and a relay.
5. RTP is relayed between local caller and trunk endpoint.

If the selected trunk is unavailable, HA rejects with `trunk_unavailable`.
There is no implicit fallback to another provider. See [SIP trunks](SIP_TRUNK.md).

## Trunk inbound

1. A provider or PBX sends an INVITE through its configured registered or
   static trunk. Static ingress must match the configured trusted sources.
2. HA applies the existing DID and called-address routing rules, then selects
   the named trunk's configured inbound destination when needed.
3. An applicable routing automation can select a different destination through
   the normal bounded decision window.
4. The result can ring an account or registered phone, join a group or queue,
   call Assist, or reach an Automation contact.
5. HA negotiates and bridges the source and destination media legs when the
   route needs a bridge.

The trunk has no implicit pre-answer digit collector. An Automation contact
can answer with a greeting and run [an explicit keypad menu](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu).
Its input action owns the total wait, inter-digit timeout and end key; forwarding
keeps the existing logical call. Once connected, later negotiated keys remain
ordinary in-call DTMF events without restarting initial routing.

## Optional automation decision

Use the native VoIP Stack routing triggers for new automations; their matching
filters can enable the decision window without the legacy event-routing
option. See the [automation cookbook](AUTOMATION_DIALPLAN.md). The older
event-based override remains a separately configurable compatibility path and
is disabled by default.

When the dispatcher admits an applicable override, HA publishes one
`route_requested` occurrence and waits up to 1.5 seconds for a decision:

The decision occurs before the configured destination when the ingress and
matching policy admit the override. If no automation acts, the original
phonebook decision continues. A forward action moves the
same logical source call and does not create a second inbound call.

The legacy public surface is the `route_requested` type on
`event.voip_stack_call`, consumed through Home Assistant's native
`event.received` trigger. Raw event-bus messages are integration plumbing, not
a second automation API.

The dispatcher does not open this window for every target or group. In
particular, the legacy path does not open it for:

- registered endpoint calling another roster target;
- HA/card calling a roster target;
- ESP calling a known roster target;
- an inbound call without an enabled legacy option or matching native override.

A matching native routing trigger can admit a registered caller to the window;
registration alone is not a universal exclusion. Trusted-ingress checks and
the earlier DID, called-address and routing branches still apply.

## Unanswered HA forward

1. The selected route places the HA-owned logical call in `ringing`.
2. The call-state Sensor Entity attached to the destination phone publishes
   the same state and Call-ID as its account/card stream. Every phone uses
   the same Device-owned entity model.
3. A native HA state trigger may wait with `for:`, for example 30 seconds.
4. `voip_stack.forward` resolves the only forwardable call and claims a new
   routing revision.
5. HA releases the browser client leg, publishes its terminal `forwarded` transition,
   and attaches the replacement destination to the still-open source call.
6. On route failure, `on_failure: resume` restores HA ringing exactly once.

Room-specific automations should use the destination phone's state Sensor or
call Event Entity. Reserve aggregate `event.voip_stack_call` triggers for
PBX-wide inspection and the initial `route_requested` decision.

Callbacks from the previous revision cannot resurrect the released HA ringing
state. The card only renders these authoritative backend transitions.
