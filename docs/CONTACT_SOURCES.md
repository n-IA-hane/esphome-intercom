# Contact sources and contact management

VoIP Stack adds **Contacts** to the Home Assistant sidebar for administrators.
On mobile, open the menu at the top left.

<img src="images/contacts-sidebar.png" width="100%" alt="Open Contacts in the left sidebar to manage people, extensions and services">

Use **Contacts** to edit the directory. On your phone or card, open **Phonebook**
to find someone to call. **Favorites** keeps the numbers you use most on hand.

- **People and numbers** is your address book. Choose **Add contact**, enter
  a name and number and save. You can now recognize that person when they
  call. An outside caller needs no account.
- **Extensions and services** lists the destinations on your phone system.
  Choose **Set up a phone or service** to open VoIP Stack settings. This is
  where you register phones and set up forwarding and groups. You can also
  [manage voicemail delivery](VOICEMAIL.md#receive-voicemail-by-email)
  from the linked contact.

If Alex also has an extension, [link it to the contact](#link-sip-accounts-to-one-contact).
Change Alex's mobile number here. Decide when to call it in the SIP account.

Choose **Phonebook**, **Extensions** or **Services** to narrow
the list. The totals cover every matching page. Open **Filters** to narrow
the results by type, source or visibility.

Read each row from left to right. **Phonebook** shows who can find the
number. **Favorites** shows how many of those accounts starred it. For
example, **Everyone** and **1 of 5** beside Courier means that all five
accounts can look up the courier, and one has it in its favorites. Half a star
says that only some accounts have it. An account never needs a shortcut to
itself. For a contact with several numbers, each account counts once. Select
the star to check each number.

<img src="images/contacts-overview.png" width="760" alt="Everyone can find Courier and one of five accounts has it in Favorites. People come first, extensions and services follow.">

For example, enter `613` to find the kitchen speaker. Select **Edit in VoIP
Stack** to open the integration page filtered to that destination. Use the
gear beside the matching row to edit it. Assist uses the integration settings.

<img src="images/contacts-search.png" width="360" alt="Searching for 613 finds the kitchen speaker and its Media player label">

Contacts from an address book name callers and can be dialed. They never become
phones or saved destinations. You can [show them as Home Assistant
devices](#show-people-as-home-assistant-devices). This page explains how they
are added, shared and limited. For the wire formats, see the
[phonebook contract](PHONEBOOK_PROTOCOL.md) and [LDAP phone directory](LDAP_PHONES.md).

## What a contact can be

| Kind | Where it lives | Edited in |
| --- | --- | --- |
| SIP account | One identity for the phones and apps using it | The SIP account editor |
| Ring group, conference, paging group or queue | Its group configuration | The group or queue editor |
| Assist | The configured Assist destination | VoIP Stack settings |
| Call destination | A native contact subentry | The integration page or `add_contact` |
| Media player | A native destination for a media player | The integration page |
| Panel contact | Private store | The Contacts panel, including imported contacts |
| Synced contact | A cache per source | Your CardDAV server |
| Automation contact | A native contact subentry with a service device | The integration page |

In the Contacts panel, **Add contact** opens the address book editor.
**Set up a phone or service** opens the integration page, where you can create
a contact, an automation or a media player destination. The panel lists those
destinations as read-only and links back to their editor.

A contact added by hand keeps its name, extension and number as routes. You can use it
in ring groups, forwarding and phone keys, and it follows the usual name rules.
You can also [call a synced contact by name](DIALING_CONTACTS.md#what-a-name-calls),
but a phone, an extension, a group or a saved destination with the same name or
number always comes first. Group and forwarding editors do not offer the name of
a synced contact, because a rename on the server would break the saved choice.

One person can have several contact records. A vCard carries the details
selected for transfer. CardDAV keeps each server's records separate and LDAP
gives each phone a read-only view. Linking an account to a local contact
keeps its SIP login, extension and forwarding rules on that account.

## Keep favorites short

Every SIP account has one list of favorites. Its cards, ESP phones and desk
phone keys show that list in the same order. A star puts a number in the list
of one account. Clearing the star takes it out. There is no second setting.

You have 900 customers. You want to see their names when they call, look up
any of them from a desk phone, and keep only the courier within one tap.

1. In **Contacts > Import**, choose your file and check the preview. Keep
   **List the new contacts in everyone's phonebook** on and complete the
   import. Imported contacts start without a star.
2. Select the star beside the courier in **Contacts**. Choose the number if
   there are several, then select the star beside the account that needs it
   and save.
3. On [VoIP Dashboard or the phone card](DIALING_CONTACTS.md), that account
   now has the courier in **Favorites**. Open **Phonebook** for any other customer.

<img src="images/contact-import-visibility.png" width="390" alt="The preview counts 888 new contacts. List the new contacts in everyone's phonebook is on. Imported contacts are not favorites.">

<img src="images/quick-contacts-assign.png" width="390" alt="Under Favorite for, only Reception has a star for Courier. The other four accounts can find Courier in Phonebook.">

### Who starts with a star

| You add | It starts in the favorites of |
| --- | --- |
| A phone, queue, group, automation or another destination in VoIP Stack, or a contact with `voip_stack.add_contact` | Every account that can find it, including accounts you create later |
| A contact typed by hand in **Contacts** | Every account you already have |
| A contact linked to a SIP account | The other accounts, with its extension |
| Contacts from a file or a synced address book | Nobody |

A new SIP account starts with every phone and service it can find. You can
change the list [before you save the account](ACCOUNTS_AND_CLIENTS.md#choose-the-favorites-of-an-account).
New phones and services join every list in extension order. If you arranged
a list yourself, they go last and your order stays as it is.

## Give two extensions a shortcut

Only Alex and Sam should find **Announcements (7998)**. Select the eye
beside Announcements. Under **Who can find this in Phonebook?**, choose
**Only selected accounts**, then add Alex and Sam. Save. Both accounts keep
Announcements in their favorites, and it disappears from everyone else's.

- **Everyone** adds the entry to the common phonebook.
- **Only selected accounts** limits it to the accounts you choose. To
  remove the last account, choose **Nobody**.
- **Nobody** leaves the entry in the administration panel. It can still
  identify an incoming caller. Someone who knows the number can still dial it.

A hidden entry is in nobody's favorites. Its stars return when you show it
again.

### Give just one extension a button

The eye and the star open the same window. Under **Favorite for**, a filled
star means that the account has the number in its list. Clear the star of
Kitchen and save. If all five accounts had this number, the row in Contacts
now shows **4 of 5**. When someone changes the same star on Kitchen's card,
the open Contacts panel updates the count automatically.

**All accounts** fills or clears every star at once. It shows half a star
while only some accounts have the number. Every star changes only the number
shown beside it. The contact's other numbers and phonebook visibility stay
as they are.

You can also select all matching results, including pages you haven't opened.
Use the selection to change visibility, add or remove the stars of a group of
numbers for the accounts you choose, or set a ringtone. Review the
affected count and exclusions before applying a change. When
editing an entire address book, **Also apply to new contacts in this address
book** changes the default visibility of future entries in that source.

The selected account sees the common phonebook plus its own entries.
A person using a shared phone can see the directory of the line they
select. This setting controls listings, not permission to call a number.
A number hidden from Phonebook and exports stays out of directory listings
even if the contact's other numbers are visible.

The same choices apply to people, synced contacts and configurable call
destinations including queues, groups and paging. The PBX's account
monitor is separate. A synced contact can also follow its address book's
settings. Change synced names and numbers on the CardDAV server.
Visibility, favorites and [ringtone](DISTINCTIVE_RINGING.md) choices stay
local and survive a sync of the same contact.

New entries imported through the panel without an extension are dialed by
number or SIP address. The import does not reserve their names as PBX
destinations. An explicit extension still goes through route validation.
When merging, existing contacts retain their local visibility, shortcuts
and account links. Hidden records in a VoIP Stack export stay hidden.

## Link SIP accounts to one contact

Alex answers **Office (201)** during the day and **Home (302)** in the
evening. Keep both accounts and put Alex's mobile number in one place. A
change to that number then follows every rule that uses it.

Open **Contacts** as an administrator. Choose **Add contact**, or select
**Edit** on a manual contact. Under **SIP accounts**, choose how people
will reach this person.

| Choice | What happens |
| --- | --- |
| **Address book only** | Save the contact's details. You can add a phone account later. |
| **Use an existing SIP account** | Choose Office, then link Home as well if needed. Both accounts keep their existing settings. |
| **Create a new SIP account** | Enter an unused number, such as **201**. People will dial **201** to call Alex. |

Select **Review phone login**. The account editor fills in **201** as the
username and generates a password to use on the phone. You can edit either
credential. **Home Assistant person** belongs to the contact. Choosing a
different person changes the identity for every linked SIP account. The
line names, phone logins and forwarding rules stay separate. If the person
on an account differs from the contact, review the choice before linking.
Unlinking an account leaves it with its own assignment.

An account such as Kitchen works without a contact. Changing only its person leaves it that way. Add a phone number, an email
address or a custom photo to save contact details alongside the account.

<img src="images/contacts-new-account.png" width="390" alt="The three extension choices for Alex with Create a new SIP account selected and 201 as the number to dial">

You can also start on an existing SIP account. Choose **Contact details**
beside the account. Expand **SIP accounts** to link an existing contact or
choose **New contact**. Use **Add number** for an additional number. A single
account can belong to one contact at a time. Use **Unlink from this contact** and save before
moving it. Changing the account's username keeps the link. Deleting and
recreating an account with the same login does not restore it.

If a contact has just a linked account and no other number, look under
**Extensions and services** for **Linked SIP account**. The account owns the
extension. An additional number on the contact has its own visibility.

Suppose Alex has extensions **205** and **206**. An imported file also lists
**205** as a work number. Once you link those accounts, the phonebook and
Assist offer **205** once, as an extension. Hiding that line also hides its
duplicate number. Both the original file details and your private forwarding
numbers stay on the contact. Standard LDAP phones still get separate rows for
the available accounts and the contact's other public numbers.

The contact and its account are one person. The contact's name calls the SIP
account unless you mark an outside number as **Preferred**. With two accounts,
the first one in the list answers. [See the complete rule](DIALING_CONTACTS.md#what-a-name-calls).

**Unlink from this contact** leaves the phone, extension and mailbox intact.
Save to confirm. If that would leave an empty contact, add a number or link
a different account first. Check any forwarding rules that used its mobile.

Deleting the **SIP account** is a separate operation. It removes its mailbox,
messages and transcripts along with its directory access. Other selected
accounts keep their access. If the last selected account is deleted,
visibility becomes **Nobody**. A new account using the same number does not
inherit the previous account's choices. An empty label that existed only
to link that account also disappears. A contact with its own phone numbers
or personal details stays in the address book.

The combined list shows Alex once. Search for either extension to find the
same contact. Select **SIP account** in the type filter to see individual
accounts. Keep the contact's own **Extension** and **SIP URI** empty unless
you need a separate address book route. Linking an account alone adds no
extra dialable name or extension.

### Email and voicemail

You can add an **Email address** to a contact and search for it in Contacts.
This address stays out of the phonebook on desk phones and ESP devices.
**Find contacts** and the email sensor show it inside Home Assistant.
An administrator can import or export email addresses with contact files.

To email messages from **SalesMail (3000)**, open **Contact details** for
the extension, enter the team address, enable **Voicemail** and **Send recordings
by email**, then save. **Transcribe new messages** works independently.

Changing the email in this editor updates every linked mailbox with delivery
enabled. Clearing it stops email delivery. Importing addresses never redirects
recordings. [Set up SMTP and manage delivery](VOICEMAIL.md#receive-voicemail-by-email).

### Use a mobile number for forwarding

1. Choose **Add number**, enter the number and select **Mobile**. Mark
   **Preferred** only if you want it to be the contact's usual number.
2. Leave **Hide this number from Phonebook and exports** checked. The
   number stays out of the phonebook sensor, contact devices, desk phone and
   ESP directories, and exported files. Administrators can still see it in Contacts. If Alex
   calls from this number, the phone can still show Alex's name. This setting
   does not hide caller ID. New mobile numbers on linked contacts start hidden.
   Linking an existing contact keeps the visibility of its saved numbers.
3. Expand **SIP accounts** and select **Save and configure SIP account**
   beside Office. If nothing changed, the button reads **Configure SIP account**.
   In the account's
   [incoming call settings](PHONE_ROUTING.md), choose the mobile number for
   the desired rule. Configure the ringing time, physical phones, groups
   and queues there too. Home has its own settings.

Office can now forward unavailable and unanswered calls to Alex's mobile.
Home keeps its own rules. The count below the mobile number shows that
two forwarding rules use it.

<img src="images/contacts-linked-accounts.png" width="390" alt="Alex's contact links Office 201 and Home 302, with a hidden mobile number used by two forwarding rules">

Edit the same number field to keep its forwarding rules. The editor shows
how many rules use each number. Changing its label keeps the rules. Removing
the number, disabling the contact or unlinking the account can leave a rule
without its destination. Choose a replacement in that account's settings.
Adding a number with the same digits does not repair the previous rule.
Deleting a contact keeps the SIP accounts.

## Show people as Home Assistant devices

Suppose Alex has extension 205, a mobile and a work number. Alex's account
device shows them next to the call state, with the photo and email address. An
automation can read `sensor.alex_mobile`, a dashboard can show
`image.alex_photo`, and **Default number** changes what calling Alex by name
does.

People with a linked SIP account need no setup. When several accounts are
linked, everything stays on the first one, even while that account is disabled.

To add everyone else, open **Settings > Devices & services**, select **Add
integration** and choose **VoIP Stack** again, or accept the entry Home Assistant
proposes. It creates one device per shared contact below the PBX in the same
page. It has no phones, lines or settings of its own.

<img src="images/contact-device.png" width="512" alt="The device of Alex Example with a photo, email address, home, mobile and work numbers, and Mobile as the default number">

| Entity | Shown when |
| --- | --- |
| **Photo** | The contact has a picture |
| **Mobile**, **Work**, **Home**, **Fax**, **Other** | The contact has a visible number of that type. A second one adds **Mobile 2** |
| **Email** | An address is saved |
| **Default number** | [The name alone calls](DIALING_CONTACTS.md#what-a-name-calls) one of these. Only an administrator can change it. With several numbers and no choice it is absent: mark one as **Preferred** in Contacts or use **Update contact** |

What you do on a contact device changes the contact:

- **Rename the device** to rename the contact.
- **Delete the device** to delete the contact. A synced contact must be deleted
  on its server.
- **Link the contact to a SIP account** and its device disappears. The same
  entities, with the same entity IDs, move to the account device. Unlinking
  brings the device back.
- **Remove the second entry** to remove the devices. The contacts stay.

Private numbers, contacts hidden from the phonebook and contacts limited to
selected accounts never become entities. Everything shown can be read by any
Home Assistant user who can open these entities, so keep a sensitive number
private.

You do not need to expose these entities to Assist. Your assistant
[searches the phonebook with one tool](ASSIST_INTENTS.md#ask-for-a-number).
For automations, prefer [**Find contacts**](SERVICES.md#voip_stackfind_contacts)
when you do not know in advance who you are looking for.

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

- Credentials are sent only to the configured scheme, host and port.
  If discovery points to a different server, check the collection URL with
  your provider and enter that URL directly. Some provider discovery flows,
  including hosted services with redirects, may require this extra step.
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
  the same server and username with no reduction in TLS verification.

### Sync behavior

- The sync is one way. The server is the master, and VoIP Stack never writes
  back. Edit a synced contact on the server.
- The default interval is 60 minutes. It can be 5 minutes to 24 hours. **Sync
  now** in the panel starts one immediately.
- VoIP Stack uses the server's change report when it supports one, and
  otherwise compares each contact's entity tag and fetches only what changed.
- Changing the server URL, username or selected collections removes the
  previous copy and its sharing overrides before the next sync.
- A card that the server lists but cannot deliver in a readable form keeps its
  last good copy. All other contacts are updated, and every sync tries that
  card again.
- A failed sync for the same source keeps its last good copy. It reports the
  kind of error and retries with a growing delay, up to your sync interval. A
  working sync clears the error.
- Disabling or removing an address book drops its synced contacts. Manual
  contacts, accounts, groups, services, SIP device contacts and Automation
  contacts are never touched by a sync.
- Synced contacts never create phones or Repairs issues, even when a name
  matches a phone or another contact. The panel marks duplicates for
  information only.

VoIP Stack reads vCard 3.0 and 4.0: the name, organization, telephone numbers
with their type and preferred flag, SIP addresses from `IMPP` or `X-SIP`, and
categories and the embedded photo. Group cards in the Apple style give their
members a category. A photo given as a URL is never fetched. Other properties
are ignored. See [Contact photos](#contact-photos).

## Dialing a synced contact

A phone that shows one number per contact lists the number marked as
preferred, else the first mobile, else the first number. A contact with
no number is dialed by its SIP address. The call then follows normal number
routing, normally through your trunk, exactly as if you had typed the number.
Dialing the name instead [never guesses between several numbers](DIALING_CONTACTS.md#what-a-name-calls).

Only the dial string is cleaned up: it keeps digits, `*`, `#` and a leading `+`.
Normalization to E.164 is used for matching and never changes what is dialed.

## Share contacts with phones

Each address book decides how its contacts are shared with desk phones and ESP
phones, in the **Share with phones** option:

| Mode | Result |
| --- | --- |
| **Caller ID only** (default for address books) | Contacts name callers but are not published |
| **All contacts** | Every contact is published |
| **Selected categories** | A contact is published when it has any of the categories listed in **Shared categories**, for example `Intercom` or `Family` |

Choose **Use address book settings** on a synced contact to follow its
source. A [choice for an individual contact](#give-two-extensions-a-shortcut)
overrides that source and survives the next sync.

The common list is available to Home Assistant users through the
`sensor.voip_phonebook` attributes and the standalone phonebook card.
Account-specific entries are requested separately by the phone using that
account. They are excluded from the common sensor. Assist can offer the
caller's own entries when it knows which account is calling. Otherwise it
uses the common directory. Administrators manage all entries in **Contacts**.

### Precedence

Exact SIP accounts and extensions take priority. For a matching phone number,
caller identification checks panel contacts first, then address books in
the order shown on the **Sources** tab. Use the
arrow buttons to change that order. If two different contacts in the same tier
have the same number, the lookup stops without selecting either contact.

For an incoming trunk call, a unique match takes precedence over the name
supplied by the provider, even when the match is private. Without a match,
you see the original SIP display name or, if absent, the original number.
Withheld numbers remain private. Local authenticated phones keep their own
explicit display names.

The caller's photo and ringtone follow the contact identified when the call
arrived. A refresh during ringing cannot give that call another person's
photo, even if the name and number are identical. The answering account must
still have permission to see the picture. For an outgoing call, the name
and photo require one visible match for the number you dialed.

## Phone numbers and the home region

Numbers are compared in international form. The **home region** tells VoIP Stack
how to read a number written without a country code, such as `06 5550 0100` for
Italy. It defaults to your Home Assistant country and is a setting at the bottom
of the panel's **Sources** tab. Enter a two-letter region code such as `IT` or
`US`. Changing it takes effect at once without a new sync.

With **IT** selected, a saved Italian mobile beginning with **327** takes
priority over a Belgian number starting with **+32** and the same remaining
digits. An explicit international prefix selects the country directly.
Only when the national form has no match does VoIP Stack try a bare string
of digits without a leading zero as an international number. A hidden or
ambiguous national match prevents that fallback.

Matching uses the complete number. Searching by the last few digits can
find contacts, but those digits alone never identify a longer number.
Service codes and post-dial digits are excluded from international number
matching. Comparing numbers leaves the dialed form unchanged.

## The ESP contact limit

A managed ESP keeps up to **64 local entries**, including static contacts,
internal phones and Favorites. The **Phonebook** row on supported
displays opens the full directory in pages of up to 32 entries. Rebuild the
display firmware to use the new row. See [using a phone](DIALING_CONTACTS.md)
and [LDAP setup](LDAP_PHONES.md#limits-for-esp-phones).

An ESP phone shows the favorites of its account, in the account's order. With
the default reserve of 8 slots for contacts in the firmware, 56 favorites fit.
Each selected number takes one place. If an account has more, its ESP phones
leave out the end of the list, and **Sources** tells you which account it is.
Move the entries you need up the list, or remove the ones you do not use.
Everyone else stays in **Phonebook**.

Change **ESP static contact reserve** in **Sources** if you need more or
less room for contacts in the firmware. You can choose from 0 to 56 slots.
Local contacts and a smaller firmware `max_entries` can change what fits.
The central directory can hold many more contacts.

## Manage contacts in the panel

The panel is in the sidebar for administrators. It has three tabs.

**Contacts**

- Use **All**, **Phonebook**, **Extensions** or **Services** to narrow the list.
  Open **Filters** for the type, source and sharing options.
- Open a contact to see the picture, person and numbers together. Under
  **SIP accounts**, open the settings for a specific line to change its
  phones, forwarding or voicemail. **More contact details** holds the
  organization and labels.
- Select several contacts for bulk actions. Edit synced contacts on their
  source server. Service settings open in the integration.

<img src="images/contacts-bulk-edit.png" width="760" alt="Three selected contacts with buttons to change visibility and to add or remove favorites">

### Export contacts

Set the filters you want and choose **Export**. Pick a format and choose
**Entries to include**. You can export the matching list, address book
contacts, SIP accounts or the remaining call destinations. Choose **Download**. This includes every matching page, even if you have only loaded
the first one. Clear the filters to export the shared phonebook. To include
private or disabled contacts, explicitly select **Include contacts that are
not shared** for that download.

In a CSV, **Extension** is the short number to dial. For a PBX entry,
**SIP URI 1** is an address on the SIP service. For example, a desk with
extension `201` may appear as `sip:office@192.0.2.10:5060`. The host
comes from the advertised SIP address, detected automatically unless
overridden. The hostname you open in a browser may point to a web proxy
that does not handle phone calls. Keep the SIP address unless the phones
can reach your PBX at the replacement host and SIP port.

**Hide this number from Phonebook and exports** applies to each number
individually. Hidden numbers and the local links to SIP accounts stay in Home
Assistant, including when you export unshared contacts. A profile containing
only hidden numbers and account links has no separate address book row to
download. The managed SIP accounts still appear as references.

CSV, vCard and JSON files can include one email address per address book
contact. Importing 900 addresses creates zero SMTP recipients. For
vCard and CardDAV, VoIP Stack reads the preferred valid email address.
The first sync after this update rereads existing cards to pick up their
email addresses. Later syncs resume normal incremental updates.

<img src="images/contacts-export.png" width="390" alt="JSON export with extension suggestions, all matching rows and unshared contacts excluded">

| Format | When to use it |
| --- | --- |
| CSV | Edit several contacts in a spreadsheet. Keep the ID and VoIP Stack columns when editing an export. |
| vCard (.vcf) | Transfer names, numbers, labels and SIP addresses to a compatible phone or contacts app. |
| VoIP Stack JSON | Move manual contacts between installations and compare the managed destinations. The file retains destination types, extensions, selected group members and supported media and automation settings. |

For destinations without an extension, the phone needs to support dialing
SIP addresses. VoIP Stack uses the PBX address when available. For a live,
automatically updated directory, use [LDAP](LDAP_PHONES.md).

To transfer a directory to another Home Assistant, choose **VoIP Stack JSON
with extension suggestions** and **All matching entries**. Include both the
person and the SIP account in the export. For example, Alex's previous
extension was 201. In the import results, choose **Review account** to
open Alex's contact. If 201 is free, the editor suggests creating it. If
201 already exists, check the current owner and choose an account explicitly.
You can cancel and keep just the person. A suggestion never attaches an
account or enables a forwarding rule on its own.

When a contact has only a private number and an account, explicitly including
unshared contacts lets the migration file suggest the name and extension.
Re-enter the private number yourself. An ordinary export omits the suggestion.
A synced contact remains a reference to its address book.

The files omit credentials, photo links, photos and physical device bindings.
Keep files containing private contacts in a private location. Other apps can
discard the extra fields that distinguish internal destinations and store
sharing preferences. Review the preview before importing a file they rewrote.
Use a Home Assistant backup to move the full PBX configuration.

### Import contacts

1. Select **Import** and choose a vCard, a CSV from VoIP Stack, Google
   Contacts or Outlook, or a VoIP Stack JSON file from this panel.
2. Leave **Merge** selected to update matching contacts and add new ones.
3. Check the names, dial targets, updates, duplicates and conflicts in the
   preview. If another edit changes the proposed import, review it again.
4. Choose **Import** or skip the conflicting rows. A file with no importable
   rows cannot clear the list.

**Merge** preserves links and private numbers on matching contacts.
**Replace manual contacts** removes the old profiles and their local links.
Review forwarding rules before replacing the list. An import never creates
a SIP account or links one by matching a name, username or extension.

Before upload, the browser turns the first embedded photo of each card into a
small square JPEG, and removes logos, sounds, keys and photos given as a URL.
Files can contain up to 5,000 entries and 3 MiB of data. When only the photos make the file larger,
they are left out and the panel says so. Split the file to keep them.

**Merge** uses the contact ID or card UID first. Without a matching identifier,
the name and a common phone number must point to a single contact. If two
people named Alex share an office number, the preview reports a conflict.
Use the intended contact's identifier to update that record. **Merge**
keeps the existing sharing preference, enabled setting, photo and person link
when the file supplies no replacement photo. An unchanged row is a duplicate.

**Replace manual contacts** removes the previous list of panel contacts
after confirmation, including rows omitted from the file or skipped due to
conflicts. This can also remove their photo and person links. Native and
synced destinations stay with their original editors.

An imported contact must not use a name, extension or number that a phone,
group, service or another contact already routes. The preview marks such
contacts as **Conflict** and says what they conflict with. Choose **Import
without N conflicting contacts** to import the rest, and the skipped names are
listed afterwards.

<img src="images/contacts-import.png" width="640" alt="Import preview with a new extension and a conflict with the kitchen speaker on 613">

### Review managed destinations

All three formats mark the rows managed elsewhere. An import can show them
as **Matched**, **Changed** or **Missing** without creating a second manual
contact. Existing SIP accounts, group memberships, Assist and CardDAV sources
stay under their own editors.

With **VoIP Stack JSON**, a compatible missing media or automation destination
offers **Add call destination**. Confirm that row separately. The media player
must already exist in Home Assistant. For an automation, include its internal
fallback destination in the export and configure that destination first on
the receiving system. The contact keeps its timeout. Create or relink the
Home Assistant automation separately.

For example, the file below contains the kitchen speaker and a welcome
menu. Both are missing. Choose **Add call destination** beside the speaker
to restore extension **613** without changing the menu. Add **Welcome**
separately when you are ready to connect the automation.

<img src="images/contacts-restore.png" width="680" alt="Two missing JSON destinations can be added separately, a media player on 613 and an automation with a 30 second timeout">

The panel JSON file has its own format. The administrator action
[`export_phonebook`](SERVICES.md#voip_stackexport_phonebook) returns a different
document for service calls.

**Sources**

- Each address book with its server, address books, state, contact count, last
  sync and last error.
- **Sync now** runs a sync here. **Edit**, **Enable** and **Disable** open the
  integration page. Arrows change precedence.
- The ESP summary, the number of contacts shared with desk phones, and the
  settings for the home region, the ESP reserve and the local photo folder.

## Contact photos

On an incoming call, a supported ESP display can receive a picture link
with the SIP call, even without LDAP or the optional `contact_photos`
feature. An internal caller can use the picture of the **person linked to
the calling SIP account**. Choose **Home Assistant person** in the account's
editor. Only an explicit link assigns a person to that account.

An incoming trunk call can use the matching contact's picture if the
answering account can see it. Anonymous calls carry no picture. See
[Contact photos on phones](LDAP_PHONES.md#contact-photos) for SIP photos
and the checks that apply to images supplied by another phone or provider.

For the Contacts panel and the optional LDAP photos, the first available
picture wins.

1. **Custom** uses your uploaded file. Crop it in the preview and save.
   Switching back to **Automatic** removes the upload after confirmation.
   A synced contact uses the picture supplied by its source.
2. **Automatic** tries the linked Home Assistant person's local picture first.
   It can use an uploaded picture or a `/local/` image. If no picture is
   available in either source, the editor shows initials.
3. **Local photo folder.** In **Contacts > Sources > Settings**, enter a folder
   name such as `photos` to use `voip_stack/photos/` inside the Home Assistant
   configuration directory. Leave the field empty to disable it. Create the
   folder yourself and add JPEG, PNG or WebP files directly inside it.

<img src="images/contact-photo-editor.png" width="390" alt="A custom photo for Raven with no Home Assistant person linked">

For example, `292.jpg` matches extension `292` and `+3906123456.png` matches
that number. Keep leading zeros. Numbers take precedence over a name such as
`Reception.jpg`. Names are matched without regard to case. If a number or a
name belongs to several records, or two files have the same stem, that match
is skipped. Subfolders and symbolic links are ignored.

**Remove photo** clears an uploaded picture. A person or folder photo can then
take its place. Clear the person field to unlink it. Changes to the selected
person trigger a refresh. Local files are checked once a minute while in use.
Reopen the panel to see a change made outside the editor. Remote picture URLs
are never downloaded. An unreadable local file is skipped.

Home Assistant keeps each photo as a 256 × 256 JPEG without metadata, in
`.storage/voip_stack_contact_photos/<entry id>/`, so backups include them.
A photo that no contact uses any more is deleted after about an hour.
Removing the integration deletes all of them.

An incoming call can show the caller's photo on a supported screen.
The phone downloads it from Home Assistant while ringing. The same saved
photo works on different screens. You do not need to choose a file format
or create another copy. [See how the phone receives the image](LDAP_PHONES.md#contact-photos).

## Existing services

The services `add_contact`, `remove_contact`, `set_contacts`, `clear_contacts`,
`export_phonebook` and `push_phonebook` retain their existing inputs. To include private address books in an administrator export, set `include_contacts: true`. See
[services](SERVICES.md#phonebook-services). Address books are managed in the
panel, not through a service, and these services never touch a synced contact.
`find_contacts` also finds synced contacts. `update_contact` changes only
contacts saved here.
