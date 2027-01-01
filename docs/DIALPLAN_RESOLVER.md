# Dial plan and resolver

Home Assistant owns the central dial plan and exposes its shared phonebook
through `sensor.voip_phonebook`. The Lovelace card uses `voip_stack.call` with
the selected SIP account and target. Registered phones, including ESP devices,
send SIP INVITEs to HA for routing. An ESP can also use a direct line with
its own local contacts.

## Roster sources

The central roster is rebuilt from these sources:

- Native SIP account subentries, including accounts associated with ESPHome hardware or HA clients.
- Current registrar Contact bindings and standard SIP/SDP capability evidence.
- Manual contacts created with `voip_stack.add_contact` or `voip_stack.set_contacts`.
- Callable Assist and Automation destinations from their configured owners.
- Native ring and queue groups with one ordered `members` list, plus configured conference destinations.

ESPHome DeviceInfo and native entities identify hardware, API controls and camera
previews. They do not supply SIP routes, extensions or media capabilities. An
API connection does not make an unregistered SIP account reachable. Routing reads
the canonical directory; it never parses `sensor.voip_phonebook`.

Losing connectivity or a REGISTER binding does not
remove a saved phone identity. Routing still checks availability, DND and the
phone's policy. Removing the configured phone removes that identity. A dynamic
group exists while a configured endpoint or manual contact declares it. See
[the directory contract](PHONEBOOK_PROTOCOL.md#standard-ldap-directory) for the
distinction between a record and a reachable phone.

## Target classes

The HA dial plan recognizes the following targets.

- `sip:user@host[:port]` and `sips:user@host[:port]` are explicit SIP addresses.
- `user@host[:port]` can be a literal roster name. If no such name exists, HA adds the `sip:` prefix.
- Numeric targets such as `101` or `+12025550123` select an extension or number.
- `mobile+Alex`, `home+Alex` and the other [readable addresses](FEATURE_ADDRESSES.md).
- Any other text: roster name or ID, then the name of a person in the phonebook.

Matching is case-insensitive for names and IDs. Numeric matching first checks
roster `extension`, then falls back to `number` or trunk rules where allowed.

Routing identity and presentation identity are separate. A stable SIP URI user
selects the endpoint, while the standard quoted display name preserves the
human name, including spaces. For incoming trunk numbers, a unique directory
match is displayed ahead of the provider's name. This leaves the original
`From` name and number available to routing rules. A local phone retains its
explicit display name. After answer, RFC 4916 connected
identity can report the canonical destination selected by an extension or
group route.

## Route actions

The resolver returns one of these route actions:

- `direct`: the caller can call the target URI directly.
- `forward`: HA originates a SIP call to the resolved target and manages state.
- `bridge`: HA anchors signaling/media between source and destination.
- `answer_ha`: the target is the SIP account.
- `group`: the target is a ring group or conference group.
- `trunk`: the target is routed through the configured SIP trunk.
- `reject`: no valid route exists or the target is disabled.

## ESP origin

When `voip_stack.call` selects an ESP phone, HA sends `start_call_on_line`
with the `ha` line and the chosen destination. The phone originates the INVITE
on its registered line. HA resolves names, checks local extensions before
trunk numbers and runs group calls. For example, when `WS3` calls `Garage`
on this line, HA forwards the call to the current Contact for `Garage`.

The shared LDAP directory supplies PBX addresses. A group with extension
`861` uses that extension as its SIP user. Without an extension, the group
`RG Casa` uses `RG%20Casa` on the wire.

On the `direct` line the ESP looks for a local contact first and uses its
configured address and transport. It can also dial an explicit
`sip:user@host[:port]` address. For other targets, including a bare
`user@host`, the ESP sends the dialed text to its configured HA peer.
If that peer is missing, the call fails locally.

## Browser client origin

When Home Assistant or the card calls:

- A roster name resolves to the current roster entry.
- An extension resolves to the entry that owns that extension.
- A registered SIP endpoint resolves to its current registration Contact.
- A group name runs the group controller.
- A public number uses the selected available trunk. Registered and static
  trunks have different readiness rules.
- A name found only in the phonebook calls that person by [the name rule](DIALING_CONTACTS.md#what-a-name-calls).
- A name found nowhere is rejected.

`voip_stack.forward` uses the same central dial plan. If the destination is a
registered SIP endpoint, HA keeps the endpoint's registration Contact as the
bridge destination. Dialing the PBX's own directory address here would send
the call back through inbound routing and create a `route_requested` loop.

## Registered SIP endpoint origin

Local SIP endpoint accounts are standard SIP users registered to HA. They are
not special card endpoints and they are not limited to softphones: Zoiper,
Linphone, baresip, ATAs and desk phones can all be accounts.

When a registered endpoint calls HA:

- If the target is in the central roster, HA routes it immediately.
- If the target is the SIP account name or extension, HA rings.
- If the target is another registered endpoint, HA forwards/bridges to that
  endpoint's current Contact.
- If the target is a ring group or conference group, HA runs the group logic.
- If the target is a public number and the trunk is ready, HA sends it to the
  trunk.
- It must not enter the automation `route_requested` path for ordinary roster
  targets. Registered SIP endpoints use the same central dial plan as ESP and
  HA-originated calls.

## Trunk fallback

Trunk routing is only for targets that are not internal roster extensions and
look like public numbers, or for contacts that explicitly carry `number`.

Rules:

- Internal `extension` wins over trunk.
- Contact `number` can route through the trunk.
- Raw public numbers can route through the selected trunk when it is available.
- A registered trunk needs a usable registration. A static trunk does not
  REGISTER. If its optional OPTIONS check is enabled, availability requires a
  successful check; with that check disabled, its configured route is ready.
  An unavailable selected line means `trunk_unavailable`.
- Unresolved text names are not sent to the trunk.

## Groups

Ring groups and conference groups have native HA configuration and ordered
members. Their group records populate the callable roster; phone memberships
select these existing groups instead of creating them.

Ring group:

- Caller is excluded from the fan-out.
- All callable members ring in parallel.
- First answer wins.
- Losing early dialogs receive CANCEL.
- Caller hangup before answer cancels every fork.

Conference group:

- Caller joins the room immediately.
- Other endpoints can join later by calling the same group name.
- Members with conference ringing enabled are invited when the room starts.
- HA can be a member through its account settings.
- The room stops when the last participant leaves.

## Canonical examples

`Garage` is an ESP:

- `Garage` by name from HA: `forward` to the ESP's stable SIP URI user at its
  current address, with `Garage` retained as the display name.
- An ESP on the HA line calls `Garage` through HA. On the direct line, a
  matching local contact lets the ESP call `Garage` at its configured address.
- HA resolves the extension for `Garage` to that phone.

`MobileOffice` is a registered SIP endpoint with extension `210`:

- `MobileOffice` by name: HA forwards to its active Contact.
- `210`: HA resolves to `MobileOffice`.
- If it unregisters: its SIP Contact is no longer callable. Its saved directory identity remains and its unavailable policy can apply.

`Elena` is a manual contact with `number: 218`:

- `Elena`: trunk route to `218` when the trunk is ready.
- `218`: trunk route unless another roster entry owns extension `218`.

`CG Casa` is a conference group:

- Calling it joins the conference.
- Members with conference ring enabled are invited.
- Members with conference ring disabled can still join manually.

`Home ring group` is a ring group:

- Calling it rings members.
- First answer wins and all other forks are cancelled.
