# Ring groups and conference groups

VoIP Stack implements two PBX-style group primitives on the HA side. The PBX
owns membership; ESP devices and other SIP endpoints place normal SIP calls.

![Ring groups and audio conference groups](images/ring-group-conference-group.png)

## Choose the group type

| What should happen? | Choose |
| --- | --- |
| Ring Kitchen and Office, then speak only to the first person who answers | Ring group |
| Let Kitchen, Office and another phone all talk together | Conference group |

Create the group with **Add ring group or queue** under **Settings > Devices & services >
VoIP Stack**, then choose its members in the group's editor or in each phone's
membership controls. Ring and conference groups have their own configuration
and device. The card uses checkbox lists for both: select several existing
groups without typing their names. The group appears in the shared phonebook;
call it like a contact. The detailed membership and YAML options below cover
custom setups.

## Ring group

A ring group is the PBX "ring many, first answer wins" primitive.

Example: `Home ring group`.

Behavior:

- Caller dials `Home ring group`.
- HA excludes the caller from the member list.
- HA sends parallel INVITEs to all callable members.
- The first endpoint that answers wins.
- All other early dialogs receive CANCEL.
- Caller is bridged to the winning endpoint.
- Busy/declined/unreachable members do not fail the whole group while another
  member can still answer.
- If nobody answers, the call goes to the group's **Common fallback**, under
  **Fallback destinations**. If that is empty, the call ends.

Use ring groups for "call anyone in this area".

## Conference group

A conference group is an audio SIP conference focus hosted by HA. It does not
mix or distribute video.

Example: `CG Casa`.

Behavior:

- Caller dials `CG Casa`.
- Caller joins the conference immediately.
- Other members can join by calling the same group.
- Members with conference ringing enabled are invited when the room starts.
- There is no winner: every answered member becomes a participant.
- Participants hear an N-1 mix: everyone except themselves.
- The room stops when the last participant leaves.

Use conference groups for "join a shared room".

## Ring on conference

`conference_ring` is not a separate group type. It is a per-member preference
inside a conference group.

When a conference room starts:

- members with `conference_ring: true` receive an invitation;
- members with `conference_ring: false` do not ring, but can still join
  manually by calling the group.

Use this when one phone should ring while another joins only on demand.
Auto-answer is a separate per-phone policy. For a browser member to ring
physically or auto-answer, its receiving HA frontend must be active with media
permissions and a card loaded or global popups enabled. See
[account availability](USER_GUIDE.md#account-availability-and-closed-browsers).

## Configure memberships

Create the groups before selecting them in an account editor, phone card,
device entity or membership action. Those controls change membership without
creating new groups. The examples below assume that the selected groups
already exist.

Configure an ESP's memberships on its existing SIP account in HA, just like
another SIP phone. Firmware does not declare group names or conference-ringing
preferences. The account's **Ring for conferences** setting replaces the
retired ESP switch. Existing groups are imported during the HA upgrade before
old firmware settings stop affecting membership.

For a SIP account, select it in **VoIP Stack: Configure account settings** and
edit its group fields. The picker supplies `device_id`. If omitted in YAML,
settings apply only to the configured preferred or sole compatible phone;
choose explicitly when several room phones exist.

Update an existing SIP account:

```yaml
service: voip_stack.set_account_settings
data:
  conference_group: "CG Casa"
  conference_ring: true
  ring_group: "Home ring group"
```

Create a SIP account for a registered client:

```yaml
service: voip_stack.create_account
response_variable: new_account
data:
  username: Zoiper
  password: "..."
  extension: "210"
  conference_group: "CG Casa"
  conference_ring: true
  ring_group: "Home ring group"
```

Manual contact:

```yaml
service: voip_stack.add_contact
data:
  name: Garage Phone
  sip_uri: sip:garage@192.168.1.80:5060;transport=udp
  conference_group: "CG Casa"
  ring_group: "Home ring group"
```

Multiple groups use comma-separated values:

```yaml
ring_group: "Home ring group, Garage ring group"
conference_group: "CG Casa, CG Monitor"
```

## Group configuration and membership

Use the native group editor to create, rename or delete a group. Renaming a
group keeps its native identity and updates its membership references.
Manually created groups are kept when empty by default. Removing a phone's last
membership does not create a replacement group. Deleting the group removes its
membership references.

Existing conference names and comma-separated memberships are imported into
native group configurations. Account identities and saved group names are
preserved. Later firmware reports do not replace the PBX memberships. Membership changes
continue to update the shared phonebook.

Group entries are ordinary roster entries from the dial-plan point of view.
The card and ESP devices see the same central phonebook.

## Collision rules

- A group name must not collide with a real endpoint/contact name.
- The group editor reports conflicting names; resolve the conflict before
  assigning membership.
- The caller is never called back by its own ring group fan-out.
