# Contact sources and contact management

VoIP Stack keeps your address book in its own contact store. You can add
contacts by hand, import a `.vcf` or `.csv` file, or copy contacts one way from
a CardDAV address book such as Radicale, Nextcloud, Baïkal or iCloud. The
**Contacts** panel in the Home Assistant sidebar manages all of it.

Contacts from an address book name callers and can be dialed. They never become
phones, devices, entities or saved destinations. This page explains how they
are added, shared and limited. For the wire formats, see the
[phonebook contract](PHONEBOOK_PROTOCOL.md) and [LDAP phone directory](LDAP_PHONES.md).

## What a contact can be

| Kind | Where it lives | Edited in |
| --- | --- | --- |
| Manual contact | The contact store | The Contacts panel, **Add contact**, or the `add_contact` action |
| Synced contact | The contact store, one partition per address book | The server it came from; read-only here |
| SIP device contact | A subentry of the integration | The integration page |
| Automation contact | A subentry of the integration | The integration page |

Plain address-book contacts (a name with a number, an extension or a SIP URI)
no longer appear as rows on the integration page. SIP device contacts (anything
with an address, port, transport, a SIP profile other than automatic, media
profile, HA bridging or group membership) and
Automation contacts keep their subentries, because each is a real device. The
panel lists all four kinds. The last two are read-only there and link to the
integration page.

A manual contact keeps its name, extension and number as routes. You can use it
in ring groups, forwarding and phone keys, and it follows the usual name rules.
A synced contact does not. It is never a routing alias, so its name and number
cannot shadow a phone, an extension or a short number, and it is not offered in
the destination pickers. A rename or delete on the server therefore cannot break
saved routing.

## Add an address book

1. Open **Settings > Devices & services > VoIP Stack**.
2. Choose **Add address book**. The Contacts panel's **Sources** tab has a link
   to the same place.
3. Enter the server address, username and password.
4. If the server has several address books, select the ones to sync.
5. Choose the sync interval and how the contacts are shared, then submit.

The address book appears as one **Address book** row on the integration page.
Each row syncs the address books you selected. The first sync starts a few
seconds after you save.

### Server address

Enter either the server's address or the address book's own URL. For a server
address, VoIP Stack looks for the address books itself: it tries the standard
`/.well-known/carddav` location, then asks the server for your user principal
and its address book home. A direct collection URL is also accepted. Do not put
the username or password in the URL.

| Server | Typical address | Login |
| --- | --- | --- |
| Radicale | `https://radicale.example.org` or the collection URL it shows | Your Radicale user |
| Nextcloud | `https://cloud.example.org/remote.php/dav` | Your user, preferably with an app password |
| Baïkal | `https://baikal.example.org/dav.php` | Your Baïkal user |
| iCloud | `https://contacts.icloud.com` | Your Apple ID with an app-specific password |

Use an app password wherever the service offers one. For iCloud an
app-specific password is required, because the normal Apple ID password does not
work for CardDAV. Create it in your Apple account settings. The addresses above
are examples. Check your server's documentation if discovery does not find your
address books.

### Security

- Credentials are sent only to origins VoIP Stack has verified as part of your
  server: the address you entered, and the address book URLs found from it over
  HTTPS. A redirect to another host, or from HTTPS to HTTP, is refused instead
  of followed with your password.
- HTTPS is the default and the certificate is verified. Turn off
  **Verify the server certificate** only for a server with a self-signed
  certificate.
- An `http://` address is refused unless you turn on **Allow unencrypted HTTP**.
  Credentials then travel without encryption.
- The password is stored in the integration's configuration, like trunk
  credentials. It never appears in diagnostics, exports, the LDAP directory, the
  phonebook sensor or logs.
- When you edit an address book and change its server (host) or username, you
  must enter the password again. A blank password keeps the saved one only for
  the same server and username.

### Sync behavior

- The sync is one way. The server is the master, and VoIP Stack never writes
  back. Edit a synced contact on the server.
- The default interval is 60 minutes. It can be 5 minutes to 24 hours. **Sync
  now** in the panel starts one immediately.
- VoIP Stack uses the server's change report when it supports one, and
  otherwise compares each contact's entity tag and fetches only what changed.
- A failed sync keeps the last good copy of that address book. It reports the
  kind of error and retries with a growing delay, up to your sync interval. A
  working sync clears the error.
- Disabling or removing an address book drops its synced contacts. Manual
  contacts, accounts, groups, services, SIP device contacts and Automation
  contacts are never touched by a sync.
- Synced contacts do not create devices, entities or Repairs issues, even when a
  name matches a phone or another contact. The panel marks duplicates for
  information only.

VoIP Stack reads vCard 3.0 and 4.0: the name, organization, telephone numbers
with their type and preferred flag, SIP addresses from `IMPP` or `X-SIP`, and
categories. Group cards in the Apple style give their members a category. Photos
and other properties are ignored.

## Dialing a synced contact

A synced contact is dialed by its **preferred number**: the number marked as
preferred, else its first mobile number, else its first number. A contact with
no number is dialed by its SIP address. The call then follows normal number
routing, normally through your trunk, exactly as if you had typed the number.

Only the dial string is cleaned up: it keeps digits, `*`, `#` and a leading `+`.
Normalization to E.164 is used for matching and never changes what is dialed.

## Share contacts with phones

Each address book decides how its contacts are shared with desk phones and ESP
phones, in the **Share with phones** option:

| Mode | Result |
| --- | --- |
| **Caller ID only** (default for address books) | Contacts name callers but are not published |
| **All** | Every contact is published |
| **Categories** | A contact is published when it has any of the listed categories, for example `Intercom` or `Favorites` |

Manual contacts are shared by default. In the panel, any contact, including a
synced one, can be set to **Inherit**, **Share** or **Hide**, which overrides
its source. An override on a synced contact survives the next sync.

The shared set is the same everywhere a person can see it:

- the LDAP directory on desk phones and ESP phones;
- the `sensor.voip_phonebook` attributes, which the dashboard cards read.

Any Home Assistant user can read sensor state, so a hidden or caller-ID-only
contact never appears there. The whole address book is visible only to
administrators in the Contacts panel. Caller ID and Assist use every enabled
contact, shared or not.

### Precedence

When two contacts share a number, the more specific source names the caller.
The order is: internal entries (accounts, phones, groups, services), then manual
contacts, then address books in the order shown on the **Sources** tab. Use the
arrow buttons to change that order. If two different contacts in the same tier
have the same number, no name is shown, and the next tier is not consulted.

A display name sent by the caller's own phone is still preferred.

## Phone numbers and the home region

Numbers are compared in international form. The **home region** tells VoIP Stack
how to read a number written without a country code, such as `06 5550 0100` for
Italy. It defaults to your Home Assistant country and is a setting at the bottom
of the panel's **Sources** tab. Enter a two-letter region code such as `IT` or
`US`. Changing it takes effect at once without a new sync.

A number that cannot be read keeps only literal matching. Caller lookup also
tries the digits of an incoming caller as an international number when the
caller has no leading zero.

## The ESP contact limit

ESP firmware keeps at most 64 directory entries in total, including its static
contacts, and keeps the first 64 sorted by identifier. Without a limit on the
Home Assistant side, a large shared address book would push accounts, groups and
services out of a phone's directory.

For a **managed ESP phone**, VoIP Stack therefore sends every internal entry and
trims the shared contacts to a budget:

```text
budget = 64 - internal entries - static contact reserve
```

- Internal entries are accounts, ESP phones, browser clients, groups, services,
  SIP device contacts and Automation contacts. The phone's own row is not
  counted, because the firmware skips it.
- The reserve keeps room for the phone's own static contacts. The default is 8
  and it can be 0 to 56. Change it in the panel's **Sources** tab, as **ESP
  static contact reserve**.
- Search filters apply first. The budget then keeps the highest-priority shared
  contacts: manual contacts, then address books in precedence order, then by
  name.
- If the internal entries alone use all the space after the reserve, no shared
  contacts are sent, and the panel shows a warning.
- Desk phones, which are not managed ESP phones, and every other LDAP client get
  the full shared set. Up to 256 results are returned per search, and paging
  continues beyond that. The panel warns when more than 256 contacts are shared.

The **Sources** tab shows how many of the shared contacts ESP phones show and
how many are left out. In the contact list, a shared contact that does not fit
is marked **Not on ESP handsets**. The panel's internal count does not subtract
any one phone's own row, so a given phone may have one more slot than shown.

To show specific contacts on every ESP phone, share fewer contacts, for example
by sharing by category, or lower the reserve.

## Manage contacts in the panel

The panel is in the sidebar for administrators. It has three tabs.

**Contacts**

- Search by name, number or category, and filter by source and by shared or not
  shared. Results load in pages.
- **Add contact** and **Edit** work on manual contacts: name, numbers with a
  label and a preferred flag, extension, SIP address, categories, enabled, and
  the share override.
- Select several manual contacts and use **Delete selected**.
- Synced, SIP device and Automation contacts are read-only. **Add SIP device
  contact** and the **Edit** link on those rows open the integration page.
- Badges show the source, whether the contact is shared, disabled contacts, and
  duplicates.

**Import**

1. Choose a `.vcf` file (one or many cards) or a `.csv` file exported from
   Google Contacts or Outlook.
2. Choose **Merge** or **Replace manual contacts**.
3. Review the preview, then import.

Photos, logos, sounds and keys inside a vCard are removed in the browser before
upload. The file must be under 3 MiB after that. Split larger files.

The preview lists the contacts it found, those that match an existing manual
contact, and any problems in the file. **Merge** updates a contact that matches
by id, by the card's UID, or by name plus a shared number, and adds the rest.
Your share override and enabled setting on an existing contact are kept.
**Replace manual contacts** removes every manual contact first after you confirm.
Synced contacts, SIP device contacts and Automation contacts are not touched.
The import is one write.

An imported contact must not use a name, extension or number that a phone,
group, service or another contact already routes. The preview marks such
contacts as **Conflict** and says what they conflict with. Choose **Import
without N conflicting contacts** to import the rest, and the skipped names are
listed afterwards.

**Sources**

- Each address book with its server, address books, state, contact count, last
  sync and last error.
- **Sync now** runs a sync here. **Edit**, **Enable** and **Disable** open the
  integration page. Arrows change precedence.
- The ESP summary, the number of contacts shared with desk phones, and the
  settings for the home region and the ESP reserve.

## Existing services

The services `add_contact`, `remove_contact`, `set_contacts`, `clear_contacts`,
`export_phonebook` and `push_phonebook` keep their names and inputs. See
[services](SERVICES.md#phonebook-services). Address books are managed in the
panel, not through a service, and these services never touch a synced contact.
