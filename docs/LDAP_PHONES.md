# LDAP phone directory

VoIP Stack includes an LDAPv3 directory listener inside the integration. It
serves the same canonical phonebook used by HA routing, including phones,
contacts and callable services. No separate operating-system LDAP server is
required, and LDAP clients cannot edit the directory.

## Enable the listener

Open the VoIP Stack integration's **Reconfigure** menu and choose the phone
services/LDAP section. The current defaults are:

| Setting | Default |
| --- | --- |
| Enabled | Yes |
| Listen host | `0.0.0.0` |
| LDAP TCP port | `1389` |
| Base DN | `ou=phonebook,dc=voip` |
| Anonymous directory searches | No |
| Implicit TLS | No |

Enter the reachable HA address in the phone's LDAP configuration. The listen
host selects HA's local binding; it is not the server address advertised to a
remote phone. In a container or VM, make the configured TCP port reachable
through the existing network setup. A listener failure creates a Home Assistant
Repair instead of claiming that the directory is available.

For encrypted connections, configure a certificate and its private key on HA.
With **TLS** enabled, clients connect using implicit TLS on the configured port.
With **TLS** disabled but both certificate files supplied, the LDAP listener
offers the standard StartTLS operation on that port. The phone must trust the
certificate and use the matching connection mode. Certificate paths refer to
files accessible by the Home Assistant process.

LDAP simple Bind sends its password as part of the LDAP exchange; use TLS or
an appropriately protected network for that connection. StartTLS and Bind are
defined in [RFC 4513](https://www.rfc-editor.org/rfc/rfc4513.html). LDAP encryption
does not enable or change SIP transport encryption.

## Configure a phone or LDAP client

Use an enabled SIP account already configured in this VoIP Stack integration.
The LDAP listener checks the account's current password through the existing
account owner. It does not maintain another password database. Home Assistant
users and remote trunk credentials are not LDAP accounts. A card has no
separate LDAP identity, but its enabled SIP account can authenticate with that
account's SIP username and password.

For a SIP account named `desk01`, the client settings are:

| Client field | Value |
| --- | --- |
| Server | HA's reachable hostname or address |
| Port | The configured LDAP TCP port, normally `1389` |
| Protocol | LDAP version 3 |
| Authentication | Simple Bind |
| Bind identity | `uid=desk01,ou=accounts,ou=phonebook,dc=voip` |
| Password | That account's current VoIP Stack SIP password |
| Search base | `ou=phonebook,dc=voip` |
| Search scope | Subtree |
| Display/name attribute | `cn` |
| Number attribute | `telephoneNumber` |
| URI attribute, if supported | `labeledURI` |
| Picture attribute, if supported | `thumbnailPhoto` or `jpegPhoto` |

The simple account name `desk01` is also accepted as Bind identity when a phone
cannot enter a full distinguished name. Adapt both DNs if you change the Base
DN. An account can authenticate without a current SIP registration, provided
that it remains configured, enabled and owned by a supported phone.

Use the phone manufacturer's documented placeholder for entered search text.
The LDAP filter structure is standard; the placeholder syntax belongs to the
phone, not this server. For example, a literal search for reception can use:

```text
(cn=*Reception*)
```

A number search can use:

```text
(telephoneNumber=*201*)
```

An OR filter for either field is:

```text
(|(cn=*Reception*)(telephoneNumber=*201*))
```

These are complete example filters, not templates to paste with an invented
phone-specific substitution token. LDAP filter escaping is specified by
[RFC 4515](https://www.rfc-editor.org/rfc/rfc4515.html).

## Directory content and account lifecycle

The base contains category branches for `esphome`, `sip_account`, `browser`,
`contact`, `automation`, `group` and `service`. Search the whole base to find
all categories, or a branch such as `ou=contact,ou=phonebook,dc=voip` to narrow
the result. The directory advertises its naming context in the standard root
DSE.

Each published entry includes `uid`, `cn` and `ou`. `telephoneNumber` contains
the configured extension and/or external number when present. A manual contact
with several numbers lists its extension, then its preferred number, then its
other numbers. Clients can offer each visible number separately. Additional numbers do
not become routing aliases. `labeledURI` provides the canonical SIP address through HA.
A contact with a photo adds a second `labeledURI` value, see
[Contact photos](#contact-photos). A contact's categories are listed in
`businessCategory`.

An exact `telephoneNumber` lookup uses the same visible contact as the
outgoing call display. For example, with Italy selected as the home region,
a lookup with `+39` or `0039` can find a mobile stored in national format.
The directory returns the stored number. A partial search with a wildcard
still matches the text you entered.
A callable entry without a
numeric extension may therefore require the phone's URI-dialing support;
assign an extension if that client can dial only numeric LDAP results.

The directory is derived from existing phonebook owners. A phone going offline
does not by itself delete its configured identity. Renaming, changing an
extension or editing the canonical phonebook updates the directory projection.
Passwords and private authentication metadata are excluded from search results.

Disabling or removing an account, changing its password or replacing its owner
invalidates the corresponding authorization generation. Active LDAP access is
revoked instead of retaining the old password as a session-long permission.

Maintained ESP firmware with the native `configure_directory` and
`refresh_ldap_directory` actions receives its directory settings through the
existing ESPHome API provisioning path. Availability of those actions must be
checked in the running firmware; configuring the HA listener alone does not
prove that an ESP has received a new directory snapshot.

## Contacts from address books and ESP limits

Phones see the common list and the extra entries assigned to their
authenticated SIP account. Choose the [audience](CONTACT_SOURCES.md#give-two-extensions-a-shortcut)
in Contacts. An anonymous bind can only see the common list. Account-only
entries stay out of the public phonebook sensor.

A shared synced contact is a record under `ou=contact`:

- `uid` is a generated 21-character identifier that starts with `c`, not the
  name, so it stays within firmware limits. It is stable for that contact.
- `cn` and `displayName` hold the display name.
- `telephoneNumber` is multi-valued, with the **preferred number first**.
  Older ESP firmware uses the first number.
- `labeledURI` is the preferred number routed through Home Assistant as a SIP
  URI. A contact with no number has its own SIP address instead.
- `businessCategory` holds the contact's categories, if it has any. A search
  can filter on it, for example `(businessCategory=Family)`.

A client dials the number or URI, never the name. Home Assistant does not
route a synced contact's name.

Standard LDAP searches keep SIP accounts and linked contacts on separate
rows. This keeps both numbers reachable on desk phones that display only the
first telephone number. For example, searching a colleague's mobile number
still returns their name when a desk phone with that same name registers
on their extension. Clients that request `voipSipAccount` explicitly
receive grouped entries.

The ESP phonebook requests `voipSipAccount`, `voipNumberLabel` and
`voipPreferredNumber`. The last attribute is present only for a single
preferred number among the visible choices. It never contains a private number.
Each account value carries its percent-encoded SIP username followed by
an optional space and extension. Each labeled number carries the type
(`cell`, `home`, `work`, `fax` or `other`), a space and the dialable number.
The selected account is excluded from its own choices. If a combined entry
exceeds the firmware choice budget, the server keeps separate entries.
When only SIP lines are visible for a shared contact, the first visible line
supplies the name and primary route. The remaining lines appear in
`voipSipAccount`. Each favorite still dials its own route directly.

### Contact photos

**Incoming calls.** The PBX sends a link while the phone rings. This
works independently of LDAP. A contact photo must be visible to the
receiving account. For an incoming trunk call, the directory match must
agree with the admitted caller's name and number. Anonymous calls carry
no photo. For an internal call, the caller's assigned Home Assistant
person can supply the picture when there is no visible contact photo.

An admitted SIP trunk or a verified, authenticated phone can offer an
image using [Call-Info with purpose=icon](https://www.rfc-editor.org/rfc/rfc3261.html#section-20.9).
For example, to accept your provider's avatar directory, add its exact URL
prefix to Home Assistant's existing `homeassistant` configuration and restart
Home Assistant. Prefer a dedicated HTTPS image directory.

```yaml
homeassistant:
  allowlist_external_urls:
    - "https://pbx.example.org/avatars/"
```

When a caller offers multiple images, VoIP Stack selects the first valid
icon in the message that Home Assistant allows. It ignores other purposes,
such as an automatic answer instruction. A blocked URL cannot hide a later
permitted icon. The PBX never passes an external image URL to a phone.

The SIP card, Dashboard and supported phones request a local Home Assistant
image URL. The PBX fetches the provider image on demand with a two-second
timeout, without following redirects. It accepts JPEG, PNG and WebP images
up to 1 MiB and four million pixels. The provider picture takes priority
during the call. If unavailable, the PBX uses the visible local match, even
when the incoming mobile number is a secondary number. A hidden caller
keeps the generic icon. A phone may ignore the SIP image hint.

Registered SIP softphones and ESP screens advertising images receive a JPEG link through
`Call-Info` with `purpose=icon`. A managed desk phone whose profile
requests `caller_image_png_96` receives a single `Caller-Image` link
instead. This requires a verified local registration for that device.
The phone must be able to reach the Home Assistant HTTP server. If the
link would make a UDP request too large, the call continues without it.

**Outgoing calls.** When a registered phone calls another account, the
visible picture of the person being called can travel back to the caller
in `180 Ringing`, `183 Session Progress` and `200 OK`. The usual format is a
JPEG link in `Call-Info` with `purpose=icon`. A verified profile that needs
`Caller-Image` gets its PNG link instead. A connected identity UPDATE can
carry the new party's photo if the caller supports it. A group has no single
photo while several members ring. The PBX checks the registration and
the viewer's access before offering the image.

For a direct call through an outside line, the PBX looks up the dialed
number in the caller's directory. One visible match supplies both the
display name and the photo, even if the number is a secondary phone number
of a contact linked to a SIP account. The linked extension does not have
to ring. A private number or an ambiguous match supplies neither. The
phone may initially show just the number until the provider signals call
progress. The PBX does not send the local portrait to the provider.

**Checking a phone.** During a call, check whether the phone receives the
link, requests it over HTTP and displays the returned image. Each step is
independent. In the lab, bareSIP 4.6.0 received the link but made no image
request by default. The [Fanvil X3U Pro](PHONE_DISCOVERY_MATRIX.md) looked
up a picture via LDAP but showed its built-in icon on the call screen.

Home Assistant produces the 96 by 96 PNG only when the phone requests
it. Up to 16 recent conversions stay in memory. The original JPEG remains
the only file. Replacing the photo changes the link. If the original
was transparent, the stored JPEG already has a white background.

**Optional directory photos.** Enable `contact_photos` on a supported ESP
screen to use pictures from the LDAP directory as well. This includes
uploaded contact photos, embedded vCard photos and local folder matches.
See [ESP display setup](ESP_REGISTRATION.md#show-a-caller-photo-on-an-esp-screen).

A shared contact or SIP account with a photo has a second `labeledURI` value.
The SIP URI still dials the same destination. The label `photo` identifies
the image link. Select a person in the SIP account editor or set up a
[local photo folder](CONTACT_SOURCES.md#contact-photos) for extensions.

```text
http://192.0.2.10:8123/api/voip_stack/contact_photo/<token>/<photo id>.jpg photo
```

- The host is the address phones already use for SIP. The port and scheme are
  those of Home Assistant's own web server, so with a certificate configured in
  Home Assistant the link uses `https`, and the phone must accept that
  certificate.
- The image is a 256 × 256 JPEG. The link changes when the photo changes, so a
  phone may cache an image as long as it likes.
- Phones cannot log in to Home Assistant, so the link needs no login. It
  contains a token scoped to one image. Treat the URL as private. It stops
  working once the last contact or account stops using that photo. Invalid links
  return `404`.
- The link points to a copy in VoIP Stack. Phones receive neither the person's
  Home Assistant entity ID nor the original file path or login credentials.
- A client that reads only `sip:` and `sips:` values from `labeledURI`, such
  as older ESP firmware, ignores the link.

Phones that use the link need access to Home Assistant's HTTP server.
The directory stays usable when a phone cannot fetch that URL.

**JPEG in the LDAP response.** A desk phone that accepts JPEG bytes can
request `thumbnailPhoto` or [`jpegPhoto`](https://www.rfc-editor.org/rfc/rfc2798.html#section-2.6)
by name after binding with a SIP account. For example, a lookup can ask for
`cn`, `telephoneNumber` and `thumbnailPhoto`. The response carries the stored
256 × 256 JPEG directly, so the phone can use it without an HTTP request.
Select one picture attribute to avoid transmitting the same image twice.

The same visibility rules apply to photographs and contact details. A SIP
account can use its linked Home Assistant person's picture. The server reads
only the pictures for matching rows in the returned page. Missing, invalid
or oversized images are omitted and the contact remains available. Each
JPEG is limited to 64 KiB. No additional image is stored.

An empty attribute list, `*` alone, anonymous access and the ESP quick list
return no inline image. A types-only search reads no JPEG data. The existing
`labeledURI` link remains available to clients that use it. Changing a photo
or withdrawing access affects future searches. A phone may still have a
local copy of a picture it previously downloaded.

### Limits for ESP phones

The managed quick list uses `uid=<username>,ou=espbooks,<directory base>`
when a separate quick list is needed. It has up to 64 slots, including
static contacts and internal entries. Account-specific contacts appear
only for the bound account.

For shared favorites the server keeps its existing capacity rules and
sends no position. With account-specific choices or a saved order,
the server sends one entry per selected number in
the account's order, up to the available capacity. Updated firmware requests
`voipQuickDialPosition` for that list. Each outside number gets a separate
directory ID. An internal phone retains its exact SIP username in `uid`.
Older firmware can still sort the names locally.

Updated ESP displays can open **Phonebook** to query the ordinary
`ou=accounts` directory with the selected line's credentials. The display
borrows the existing receive buffer for one page of up to 32 entries.
Quick dialing is still available after browsing. Phones sharing a device
use the selected managed line on the same PBX, without merging directories.

Desk phones using LDAP simple paged results can browse beyond 256 entries.
Other clients get up to 256 results per search. A smaller requested total
limit is respected. See [the ESP contact limit](CONTACT_SOURCES.md#the-esp-contact-limit).

## Compatibility and troubleshooting

The server implements read-only LDAPv3 Bind and Search, standard filter
combinations, subtree/one-level/base searches, attribute selection, abandon,
paged results, and StartTLS when configured. Unsupported writes return an LDAP
error. SASL authentication is not implemented. Searches and connections have
bounded limits; the default result limit is 256, with standard paged results
available to clients that support them. The protocol comes from
[RFC 4511](https://www.rfc-editor.org/rfc/rfc4511.html); the actual supported
behavior is implemented in [the listener](../custom_components/voip_stack/ha/device/ldap_server.py)
and [its configuration owner](../custom_components/voip_stack/ha/device/phone_services.py).

Check these independently:

1. Confirm that the HA listener started and its configured port is reachable.
2. Confirm LDAPv3 and the correct implicit TLS or StartTLS mode.
3. Verify Bind with the configured SIP account and its current password.
4. Check the Base DN, subtree scope and a literal `(cn=*)` search.
5. Inspect returned `cn`, `telephoneNumber` and `labeledURI` attributes before
   debugging a phone's search-text substitution or dialing behavior.

The automated tests exercise the listener with independent LDAP clients,
including authentication, TLS and account revocation. They do not establish
compatibility for every desktop or mobile softphone, or the UI of a particular
firmware. Check the exact client's LDAP feature and attribute mapping in its
own documentation; SIP account support alone does not imply LDAP support.
