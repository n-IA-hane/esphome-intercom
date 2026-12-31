# SIP phonebook contract

The phonebook is the SIP dial plan shared by ESP devices, Home Assistant,
registered local SIP endpoints and the optional trunk. SIP is implicit everywhere:
`transport` only chooses SIP/TCP or SIP/UDP signaling, never a second
call-control protocol.

For behavior-level routing examples, see
[DIALPLAN_RESOLVER.md](DIALPLAN_RESOLVER.md). For signaling/media flows, see
[CALL_FLOWS.md](CALL_FLOWS.md). For service calls that mutate the roster, see
[SERVICES.md](SERVICES.md).

## If you only want to edit contacts

Use the **Contacts** panel in the sidebar for people and address books.
Choose **Add call destination** in VoIP Stack settings for a number, SIP address,
automation or media player. This page describes the wire format for custom
firmware and integrations. See
[basic concepts](CONCEPTS.md) for the difference between a phone, contact,
extension and external number, and [contact sources](CONTACT_SOURCES.md) for
address books, import and sharing.

## Standard LDAP directory

Use matching firmware for managed ESP directory provisioning. SIP BLF,
presence and voicemail MWI work independently of LDAP.

Home Assistant owns one persistent directory. The phonebook sensor, contact
devices, JSON export and LDAP service are projections of the same contacts,
not separate contact databases. Managed phone identities remain listed while
offline; availability describes current reachability without deleting identity.
Native HA device and entity IDs survive explicit account edits. An automatically
named managed account follows an effective ESPHome name change while idle.
An explicitly edited SIP username remains the chosen login; changing only the
HA hardware display label does not replace it. See [ESP account naming](ESP_REGISTRATION.md#how-the-esp-gets-its-sip-username).

Open **VoIP Stack > Reconfigure > LDAP directory** to configure the listener,
base DN, anonymous-search policy and certificate/key paths. The TLS option
selects implicit LDAPS; a certificate and key also permit StartTLS on the normal
listener. Simple bind without TLS exposes credentials on the network. Enabled
phone accounts authenticate independently of whether a SIP registration is
currently active; revoked or removed accounts lose access.

The defaults are TCP port `1389`, base DN `ou=phonebook,dc=voip` and anonymous
searches disabled. Configure a compatible SIP phone's LDAP client with the HA
host and the selected listener settings. This is a standard directory service,
not an alternative SIP registration or call-control channel.

Compatible managed ESP firmware receives its directory configuration privately
and refreshes after effective directory changes. A successful query replaces
the phone's LDAP snapshot atomically. A temporary connection/listener failure
retains its last valid snapshot; administrative disabling is a separate action.
HA Repairs reports listener or TLS setup failures.

Phone `uid` values are the literal SIP account username, up to 64 UTF-8 bytes.
Other entries use their public route identity, up to 1024 UTF-8 bytes. Contacts
from an external address book use a short generated `uid` of 21 characters
instead of their name. Their encoded SIP URI is limited to 2048 bytes. HA device IDs associate provisioning
records; they are not SIP usernames or LDAP phone UIDs.

Entries retain their phone, group or service kind. Only eligible phone entries
are automatic BLF targets. LDAP contact records and public roster metadata do
not contain account passwords. SIP voicemail access and MWI are separate from
the directory service.

## ESP static contacts

Declare static local entries directly in `voip_stack` only when an ESP must
have contacts before HA sync, work offline, or keep a tiny fixed local roster:

```yaml
voip_stack:
  id: phone
  transport: udp  # SIP signaling transport only; audio is always RTP/UDP.
  static_contacts:
    - name: Kitchen
      ip: 192.168.1.42
      transport: udp
      port: 5060
      rtp_port: 40000
    - name: Gate
```

Runtime actions use the same model:

```yaml
on_press:
  - voip_stack.add_contact:
      name: Kitchen
      ip: 192.168.1.42
      port: 5060
      transport: udp
```

Rules:

- `name` is required.
- `ip`, `port`, `rtp_port`, and `transport` are optional on structured ESP
  static contacts and the ESP `add_contact` action.
- If `transport` is omitted for a direct address, SIP uses its default
  transport behavior for that context.
- Name-only entries are logical targets and can be resolved or bridged by HA.
- A numeric target from an ESP is routed to HA. HA resolves `extension` as an
  internal target and `number` as an external trunk target.
- LDAP is the standard shared phonebook for compatible managed ESP firmware.
  The sensor and JSON export remain available for HA clients and diagnostics.
  LDAP is the sole dynamic ESP provider. Static contacts remain local additions
  for offline or custom installations.

The ESP-local schema is intentionally smaller than the HA central-contact
schema. Fields such as `address`, `sip_uri`, `extension`, `number`, group
membership are authored on HA. Standard SIP/SDP supplies current media evidence.
The canonical directory projects public routes through LDAP.

The contact `name` is the only user-facing identity field required by an ESP
static contact. Users do not need to provide a second underscore-safe version
of the same name. SIP keeps routing and presentation separate on the wire:

- the URI user is encoded as a valid, stable SIP route;
- the quoted display name preserves spaces and is shown to the peer;
- an incoming caller display is read from the peer's `From` header, not
  replaced from the roster.

On a registered ESP line, the URI user is the literal account username.
Managed accounts default to ESPHome's effective `friendly_name`, or effective
node name when absent, including ESPHome's native MAC suffix when enabled. A
user-configured account username remains authoritative. The SIP display label
can differ from that username.

### Direct calls between phones

Manual contacts and LDAP contacts use the same local phonebook and scrolling
LVGL contact list on maintained display profiles. A direct static contact
needs the other phone's IP address; a name-only target still needs a resolver.
Its icon follows its contact kind, and live status depends on the peer's SIP
presence support, rather than on how the contact was added.

VoIP-only recipes keep automatic HA enrollment enabled by default. To use two
phones without HA or a registrar, explicitly opt into direct incoming calls
and disable the HA API's no-client reboot timer. For a maintained display
recipe such as Spotpear VoIP-only, omit the managed directory, BLF and MWI
features when those PBX services are not used:

```yaml
substitutions:
  firmware_features: [voip, display, status_led, diagnostics]

api:
  reboot_timeout: 0s

voip_stack:
  ha_integration:
    auto_register: false
  registration:
    accept_direct_calls: true
  static_contacts:
    - name: Kitchen
      route: kitchen-phone
      ip: 192.0.2.42
      kind: esphome
      transport: udp
```

Use the other phone's node name as `route` and its actual LAN address as `ip`.
Add the reciprocal contact on that phone. Merge these overrides into the
maintained recipe; keep its audio, display, wiring and credentials. This
standalone choice is separate from the commented second-PBX example in the
VoIP-only YAMLs, which preserves automatic HA enrollment and adds another line.

## HA roster

![Shared phonebook and endpoint resolution](images/phonebook-endpoint.png)

HA owns the central directory and its `sensor.voip_phonebook` projection. It
contains managed ESP identities, SIP accounts, manual contacts, callable
services, groups and configured external
targets. A saved identity does not require an active Contact binding. Routing
still checks the destination's actual availability and call policy.

Native SIP account subentries own usernames, credentials, labels, extensions and
call policy. Current registrar Contacts and standard SIP/SDP own signaling routes
and media capabilities. ESPHome DeviceInfo identifies associated hardware and API
controls; native camera entities remain available for previews. Hardware API
availability alone does not make an account callable.

The sensor and the LDAP directory publish only the **shared set** of contacts
(see [contact store and sharing](#contact-store-and-sharing)). A contact that is
not shared never appears in `roster_json`, `phonebook` or the count, because any
Home Assistant user can read sensor state.

A shared address book entry with `metadata.quick_dial` set to `false` stays in
the [searchable phonebook](DIALING_CONTACTS.md). Shared favorites exclude
it. A missing flag preserves the existing shortcut. An account can add
or remove individual visible numbers. Those choices and the account's
order never enter the shared sensor. The managed ESP view can return
`voipQuickDialPosition` for those choices.

A linked SIP account and its visible manual contact keep their separate
roster entries. When both entries are public, the account can include
`metadata.linked_contact_id` with the contact's roster `id`. Older readers
can ignore this field. The account card and Dashboard group the routes
before paging search results, including contacts visible only to the
selected account. The SIP route uses the username even when an extension
is displayed. Each favorite still calls one specific route.

When a shared contact has no public number or address, the sensor still
publishes only the visible SIP lines. For two or more such lines,
`metadata.linked_account_id` can point to the first visible line's roster
`id`. That line supplies the group heading. The contact's name, ID, email
and private numbers remain absent. Hiding the contact also hides this link.
An optional `metadata.number_labels` map identifies visible numbers by
dialable digits and label. Older clients can ignore both fields.

The sensor keeps its existing entity ID, unique ID, count state and `roster_json`
attribute. Its diagnostic `phonebook` attribute uses six fields per entry:
`name|SIP username|host|SIP port|RTP port|transport`. RTP port `0` means that no
media endpoint has been negotiated. This attribute is never parsed for routing
or sent to ESP phones.

Roster entries use JSON fields:

- `id`
- `name`
- `address`
- `sip_uri`
- `extension`
- `number`
- `port`
- `ha_bridge`
- `metadata`, including `transport`, `sip_transport`, `sip_port`, `rtp_port`, and audio
  format metadata

Routing is data-driven:

- `address` or `sip_uri` describes a direct SIP endpoint;
- `extension` is a local/internal alias used by HA routing and inbound DTMF;
- `number` is an external/public number used through the optional trunk;
- registered SIP accounts become callable contacts while registered;
- Configured accounts remain represented when offline; current Contacts determine SIP reachability.
- Ring and queue entries project native group records and their ordered membership.

Manual contacts and service calls use the same minimum contract:

```yaml
service: voip_stack.add_contact
data:
  name: MobileOffice
  extension: "210"
```

`name` is the only required field. `extension` is an optional internal alias.
`number` is an optional external/public number.
`address`, `sip_uri`, `transport`, `port`, and `rtp_port` are optional
and come from configured contacts or current SIP account registrations.

Group membership uses the same roster metadata for every endpoint type:

- Native ring and queue subentries own one ordered `members` list. Phone settings
  and firmware membership controls project those records; they do not create a
  second authoritative member list.
- Conference membership remains account configuration. Manual contacts use their
  public route, and account services preserve existing membership on unrelated edits.
- HA clients use their associated SIP account identity. Their state entities are
  presentation and call-state projections, not a directory source.
- HA creates one name-only `ha_bridge` roster entry per group with
  `metadata.group_type` set to `conference` or `ring` and
  `metadata.members` containing the member names. Conference entries may also
  carry `metadata.ring_members`.
- A conference group is an HA-mixed SIP conference focus. Calling the group
  joins immediately. Other members can join manually by calling the same group.
  Members listed in `ring_members` are invited when the room starts; answered
  invitations join the room rather than winning a bridge.
- A ring group forks the call to all callable members except the caller. The
  first answer wins, the caller is bridged to that member, and the other early
  dialogs are cancelled.
- Group names must not collide with device or contact names. If the same name
  is declared as both ring and conference, conference wins.
- The Lovelace card consumes the same roster-derived SIP account targets as ESP
  devices. It must not implement independent routing filters or group policy.
  The active browser owns browser client media; other cards mirror state only.

Central roster services:

- `voip_stack.add_contact`: add or replace one manual central
  contact. `name` is the only required field. New contacts are saved as
  native subentries.
- `voip_stack.remove_contact`: remove one manual central contact
  through its required `name` input, which may match the contact name, stable
  ID, extension or number.
- `voip_stack.set_contacts`: replace manual contacts from a JSON
  roster document. This replaces the contact store's manual contacts and the
  contact subentries together, Automation contacts included. Supply an
  explicit list or a roster object with one `contacts` or `entries` list.
  The service rejects a wrapped action response and an export from the
  [Contacts panel](CONTACT_SOURCES.md#export-contacts) before writing.
- `voip_stack.clear_contacts`: clear manual central contacts from both places.
  Contacts synced from an address book are not touched.

- `voip_stack.push_phonebook`: request a central directory rebuild and
  synchronization of any changed managed LDAP generation.
- `voip_stack.export_phonebook`: return the current roster privately in the
  administrator-only service response for diagnostics/backup. `roster_json`
  holds the directory rows, including manual contacts that are not shared. It
  does not include contacts synced from an address book, so restoring it with
  `set_contacts` never turns synced contacts into manual ones. With `include_contacts: true`, the additional
  `contacts` list includes panel contacts and synchronized contacts with their
  `source_id`, `source_title`, `share_override` and `shared` fields. No
  response field ever holds credentials.

`add_contact` and `remove_contact` rewrite the whole saved set. If the saved
contacts cannot be read, for example because one is invalid, they refuse with an
error and change nothing instead of reading the set as empty. Correct or remove
the invalid contact, or replace everything with `set_contacts`.

ESPHome also exposes native API actions such as
`esphome.<slug>_add_contact`, `esphome.<slug>_remove_contact` and
`esphome.<slug>_flush_contacts`. These are
local ESP actions for manual static entries. In HA-managed installs, prefer the central
`voip_stack.*` services above and let the directory coordinator deliver the
current directory generation through LDAP. `sensor.voip_phonebook` exposes the
same projection for diagnostics; disabling the sensor does not stop delivery.

HA refreshes the directory and delivers its canonical roster when the owning
account, device or configuration changes. Delivery also observes the native
ESPHome action inventory, so a device reconnect does not depend on sensor
publication order. `voip_stack.push_phonebook` requests a central rebuild for
diagnostics; `refresh_ldap_directory` on the phone requests an LDAP query.
Rebuild and upload matching ESP firmware when upgrading from the removed JSON
roster delivery, and update maintained HA packages together.

Local SIP accounts are created with `voip_stack.create_account`.
The `username` becomes the SIP username and central roster ID. If `password` is
omitted, HA generates one and returns it once in the administrator-only action
response. Registered clients publish a dynamic Contact into the roster so ESP
devices can call them by name.

After a routed call is answered, HA and compatible ESP endpoints can publish
the selected callee through an RFC 4916 connected-identity UPDATE. This lets a
caller that dialed an extension show the canonical destination name. Peers that
do not support the in-dialog UPDATE keep the original dialed identity without
affecting the call.

## Search the shared directory

Phone cards call `voip_stack/phonebook/search` over the authenticated HA
WebSocket. Reading this directory requires read access to the phonebook
sensor. The command accepts `query`, `offset` and `limit` (up to 50). It
returns matching shared address book rows in `items` and the matching
`total`. Internal extensions and services keep their existing controls.
The admin commands under `voip_stack/contacts/` remain administrator-only.

The shared sensor retains its version 2 roster. An address book record
with `metadata.quick_dial` set to false is available through the phonebook
without a standalone tile. Older records keep their original placement.
The `imported` contact source denotes a locally stored lookup-only record
from a file. Like a synced record, it supplies the public dial string to
clients without reserving the contact name as a routing alias.

## Contact store and sharing

Native contacts keep their subentries. A private Home Assistant store holds
contacts created or imported through the panel, one cache per CardDAV source,
sharing overrides, the home region and the managed ESP reserve. Existing
automation references remain valid. Only contacts of an unchanged source are
retained across synchronization errors.

Each kind of entry has a different role:

| Contacts | Routing | Caller ID | Published |
| --- | --- | --- | --- |
| Accounts, ESP phones, groups, services, SIP device and Automation contacts | Yes | Yes | Always |
| Manual contacts with routes | Yes, by name, extension and number | Yes | By default (`all`) |
| Contacts imported without an extension from the panel | By name, after every other destination | Yes | As chosen during import |
| Synced contacts | By name, after every other destination | Yes | Only when shared (`caller_id_only` by default) |

A synced contact is not a directory row. A name that matches no row is looked
up in the contacts and becomes an ordinary call to that person's number, so it
raises no name conflicts. Ring groups, forwarding and phone key editors do not
offer it. A client that
shows one dials its **preferred number**, or its SIP URI when it has no number.
Its roster entry has `number` (or `sip_uri`) but no `extension` or `address`, and
`metadata.endpoint_kind` is `contact` with `metadata.contact_source` naming its
source. Never dial its name.

A contact's `photo` is empty or the id of a stored photo: the first 20 bytes
of the SHA-256 of the stored JPEG, as 40 lowercase hex characters. The photo
files are kept outside the store, one per id, under
`.storage/voip_stack_contact_photos/<entry id>/`. The admin command
`voip_stack/contacts/set_photo` takes `contact_id` and `data`, a base64 image
or `null`, and sets or removes the photo of a manual contact. The server
always decodes and re-encodes the image. `list` and `save` return the panel
link as `photo_url`; `save` never changes the photo. LDAP publishes a photo
link and the categories, see
[LDAP phones](LDAP_PHONES.md#contact-photos). Photo and categories are part of
what a managed ESP sees, so changing only those refreshes it.

When linking a manual contact to a Home Assistant person, send the entity
ID in `contact.person` on `voip_stack/contacts/save`. Send an empty string
to unlink it. Omitting the field preserves the current link.

The admin panel also sends two optional checks alongside `contact` to avoid
overwriting changes made while the editor was open.

- `previous_person` is the entity ID read when editing an existing contact,
  or an empty string if no person was assigned.
- `selected_person_id` is the selected person's `attributes.id` from Home
  Assistant, when available. It distinguishes a replacement person who now
  uses the same entity ID.

On a mismatch the server returns `contact_changed` before updating the
contact. Reload the contact and confirm the selection before retrying.
Older clients can omit these checks. Neither field appears in the shared
directory.

Sharing is decided per contact: its override (`share` or `hide`), otherwise
its source's mode. The modes are `caller_id_only`, `all` and `categories`. The
manual source is always `all`. See
[contact sources](CONTACT_SOURCES.md#share-contacts-with-phones).

Caller lookup reads only in-memory data, with no network call in the INVITE
path. It first keeps today's literal match, then matches the caller's E.164
form against every enabled contact. Internal entries win, then manual contacts,
then address books in precedence order. Two different contacts with the same
number in one tier give no name. Assist uses the directory and shared contacts.
Contacts marked **Caller ID only** are excluded from Assist dialing.

## Routing

- `sip:name@host[:port]` and `name@host[:port]` route direct.
- `name` resolves through the phonebook.
- Phone/number targets require HA routing.
- `ha_bridge: true` forces HA to act as a SIP bridge.
- External numbers and unresolved number-like targets can use the selected
  available trunk. Registered trunks need a usable registration; static trunks
  use their configured route without REGISTER.
- Inbound trunks use DID and called-address matching, then their configured
  destination. An explicit Automation menu can collect digits and forward to
  a phonebook `extension`; an unknown selected extension is not silently
  replaced with another destination.
- A matching native `voip_stack.route_requested` trigger opens a bounded
  initial decision window; its action selects the target with
  `voip_stack.select_inbound_destination`. Legacy Event Entity rules use the
  experimental automation-routing opt-in. `voip_stack.route` remains the
  advanced action for explicitly pending decisions. See the
  [automation cookbook](AUTOMATION_DIALPLAN.md#override-the-initial-destination).
- Missing or incompatible media routes must fail explicitly with SIP terminal
  reasons such as `media_incompatible` or `transport_unreachable`.

## Default routing rules

ESP-origin calls:

- explicit `sip:user@host` or `user@host` route direct;
- known ESP contact with direct URI or address routes direct unless
  `ha_bridge` is set;
- known contact without direct route data routes through HA;
- unknown names route through HA;
- numeric targets route through HA.

HA-router calls:

- local HA target rings the SIP account;
- ESP targets forward to their SIP URI/host;
- local SIP endpoints forward to their registered Contact while registered;
- phone/external numbers use the selected available trunk; registered trunks
  require a usable registration, while static trunks do not send REGISTER;
- disabled entries reject with a SIP terminal reason.

Inbound trunk calls:

- if no route hint arrives, the configured inbound default target is resolved;
- if a DTMF/SIP route hint resolves, HA bridges to that local target;
- if a DTMF/SIP route hint is explicit but does not resolve, HA terminates the
  answered trunk leg with `route_not_found`.
