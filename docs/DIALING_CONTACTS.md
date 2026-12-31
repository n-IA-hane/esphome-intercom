# Dial a contact

You can keep 900 numbers in the shared phonebook and give just a few people
their own buttons. Open **Phonebook** to find anyone else. VoIP Stack shows up
to 50 contacts at a time.

## One person with several numbers

When you can see both a contact and their SIP accounts, the phonebook
shows one row. For example, Alex can have an office line, a softphone
without an extension and a mobile number. Tap Alex to choose a line or
number. The SIP accounts come first. The card calls the SIP username
even if a shorter extension is displayed.

If only one destination is visible, tapping Alex calls it directly. A
private mobile number never appears in this menu. A favorite always calls
the specific line or number you starred. An offline account can still
forward calls or take a message.

When a shared contact has several visible SIP lines but no public number
or address, look for the name of the first visible line. Search by either
line to find the group. A hidden contact leaves its visible lines separate.

### What a name calls

The same rule applies on phones, in automations and by voice.

| The person has | Their name calls |
| --- | --- |
| A linked SIP account | The account |
| A linked SIP account and a **Preferred** outside number | The preferred number |
| Two linked accounts | The first one in the contact |
| No account and one number | That number |
| No account, several numbers and a **Preferred** one | The preferred number |
| No account, several numbers and no choice | Nothing. Assist asks which one, a phone or an automation is refused |

To choose, put the type before the name. `mobile+Alex` calls the mobile and
`home+Alex` calls home. You can also use `work`, `fax`, `other` and
`extension`. If Alex has no number of that type, the call is refused. Two
numbers of the same type are refused too, because either could be wrong.
[The list of readable addresses](FEATURE_ADDRESSES.md) has more examples.

A name never reaches a private number. Hiding a contact only removes it from
the caller's lists: whoever knows its name or number can still dial it. If two
people share a name, give one of them a different name or dial the number. A
linked or saved contact comes before an imported one with the same name, also
after `mobile+`. An account name, extension or group with the same text always
comes first.

The standalone **VoIP phonebook** card displays SIP lines with their
extensions or logins. Its telephone links open the device's dialer.
Use the SIP account card or Dashboard to place a VoIP call.

### On an ESP phone

Suppose Home has one SIP account and two mobile numbers. Other lines start
with one Home button with a busy lamp (BLF). Tap it to call the SIP account.
Hold it to choose the extension or either visible mobile. Releasing the
button after a hold never places a call. Home skips its own extension in
Favorites. Follow Me can still use the mobile.

Star a mobile to give it a button of its own. **Preferred** decides what the
name Home calls. A button always calls the number you starred. The
**VoIP Dashboard Card** also supports a long press with a finger or mouse.
If the destination has voicemail enabled, hold the Dashboard tile and
choose **Leave a message** to record a message without ringing the phone.
For a contact with several lines, each mailbox shows its account name.

Desk phones following the account layout get a BLF key for a SIP line
or a speed dial for a number. Their key gestures depend on the model.

In **Phonebook**, a linked SIP line keeps the desk phone icon you see in
**Quick dial**. A speaker identifies a media player. Only quick dial tracks
live BLF status and offers pickup. Hold a name to see its visible routes.
Icons distinguish SIP, mobile, work, home and fax. The star on the right
marks the default route in the full phonebook's number picker.

In the full ESP phonebook, a tap calls the only visible destination.
With several choices, a visible preferred number takes priority, followed
by a single linked SIP account. Otherwise a tap opens the choices.
With physical controls, use next, previous and call to choose from the list.
Update both the ESP firmware and VoIP Stack in Home Assistant.

Standard [LDAP desk phones](LDAP_PHONES.md) keep separate rows for the
account and the contact so that both remain reachable on a single-number
display.

## Call from the dashboard

1. Set **Calling phone** to the phone you want to use.
2. Open **Phonebook** under **Favorites** while that phone is idle. Search by
   name, number, organization or category. The arrows below the list move
   between pages.
3. Tap a row with a handset to call immediately. A chevron opens a list
   of numbers. Tap the number you want to call. The star changes your
   favorites without starting a call.

<img src="images/phonebook-picker.png" width="410" alt="The Dashboard phonebook shows the first page of 900 shared contacts with a search field and page controls">

For example, searching for the library finds everyone who works there.
Choose Paige Turner to see her two numbers, then tap the one you need.

<img src="images/phonebook-numbers.png" width="410" alt="A search for Harbour shows four contacts at Harbour Library with Paige's two numbers expanded">

## Call or transfer from a phone card

On a **SIP account** card, open **Favorites** and select
**Phonebook…**. Choose a contact and, if asked, a number.
The check mark selects a destination. Check the name and number on the
card, then press **Call**. The choice is temporary. It leaves your saved
favorite unchanged.

During a call, press **Transfer call** and use **Phonebook…** in the
destination menu. The arrow selects a destination for the transfer.
Press **Transfer** to send the call to that number.
You can still use **Keypad** to enter a destination yourself.

In **ESP mirror** mode the arrows follow the contact selected on the ESP
phone. The phone's directory size and the card's favorites are
independent.

## Choose which contacts get shortcuts

Suppose you call Paige at the library every morning and on a mobile during
weekends. You can put both numbers on the same screen. Every phone and service
you can call is already there. Contacts from an imported or synced address
book wait for your star.

1. Open **Phonebook** on the card or Dashboard. Check the account name.
   Tap the star beside a number to add or remove it immediately. The
   contact stays in the phonebook. Tap **Undo** within 20 seconds to
   reverse the change. **Undo** disappears if someone else changes
   the favorites.
2. Open the settings gear and expand **Favorites**. Drag the numbers
   into order or use the up and down arrows. Select **Save** once when you
   are done. **Cancel** restores the saved order. An administrator can also edit
   this list in **SIP account > Favorites**.
3. Look at the Dashboard. The first entry is the first tile. Your other cards
   on this account use the same order, subject to their display filters. So do
   its ESP phones and the [desk phones that follow it](PHONE_PROVISIONING.md#follow-an-accounts-favorites).

<picture>
  <source media="(max-width: 700px)" srcset="images/quick-contacts-dashboard-mobile.png">
  <img src="images/quick-contacts-dashboard.png" width="760" alt="The first two favorites on Studio's Dashboard are Raven and n-IA-hane, followed by Kitchen, Open Gate and Announcements.">
</picture>

On Studio's SIP card, open **Favorites**. Raven and n-IA-hane appear first
here too. Choose Raven to see the selected extension, then press **Call**.
Browsers that support pictures in menus show the same contact photos.
Other browsers list the names and numbers as text.

<img src="images/phone-cards/sip-favorites.png" width="350" alt="The SIP card with Raven selected and the same five favorites in order.">

**Who sees my changes?** Everyone sharing this SIP account sees your
stars and their order. Removing Paige's mobile leaves her work number
alone. Other accounts keep their stars.

**What appears by itself?** A new phone or service joins your list in
extension order, or at the end if you arranged the list yourself. A contact
that an administrator types by hand goes last. Remove an entry once and it
stays out. See [who starts with a star](CONTACT_SOURCES.md#who-starts-with-a-star).

**What if I remove every number?** Favorites stays empty until you add
a number or someone adds a phone, a service or a contact.
A number that is hidden for a while returns to its place.

**Who can see a number?** Administrators set that in
[Contacts](CONTACT_SOURCES.md#give-two-extensions-a-shortcut).
Adding a shortcut never grants access to a hidden number.

An imported file never fills the Dashboard. Its contacts go to the phonebook
and wait for a star. For contacts that should only identify incoming callers,
see [contact sharing](CONTACT_SOURCES.md).

### Choose an icon

Want a stove for Kitchen and a gate for Open Gate? Open the device in
Home Assistant, select its **Call** entity, open the entity's settings and
choose an **Icon**. Favorites, Dashboard tiles and the list of forwarding
destinations show it. A contact's photo comes first.

## Browse from an ESP display

On an updated ESP display with LDAP enabled, select **Phonebook** at the
top of the quick list. Use **Next page** and **Previous page** to browse
the directory for the selected account. Hold a name to see its other
numbers. Going back returns to the quick list. Changing the managed line
closes the old page and loads that account's shortcuts.

For example, an account can have two shortcuts and still browse 900 contacts.
See [how to choose the accounts](CONTACT_SOURCES.md#give-two-extensions-a-shortcut).

## Browse without starting a VoIP call

Add a **VoIP Stack Card** in **VoIP phonebook** mode. This view includes
internal extensions as well as shared contacts. Use the search field to
filter the selected phonebook. A telephone link opens the number in your
device's telephone app. To make the call through VoIP Stack, use a SIP
account card or VoIP Dashboard.

<details>
<summary>Moving from an earlier preview of Favorites</summary>

Earlier versions had **Include in shared favorites** on every contact and a
separate list for each account you edited. Now there is one list per account
and the star is the only switch. The update keeps the favorites every account
had, in the same order. A linked person with a **Preferred** mobile keeps that
button too.

</details>
