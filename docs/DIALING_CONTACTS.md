# Dial a contact

You can keep 900 numbers in the shared phonebook and give just a few people
their own buttons. Open **Phonebook** to find anyone else. VoIP Stack shows up
to 50 contacts at a time.

## Call from the dashboard

1. Set **Calling phone** to the phone you want to use.
2. Open **Phonebook** under **Quick contacts** while that phone is idle. Search by
   name, number, organization or category. The arrows below the list move
   between pages.
3. Select a contact with a single number to call immediately. If the contact
   has several numbers, select the one you want to call.

<img src="images/phonebook-picker.png" width="410" alt="The Dashboard phonebook shows the first page of 900 shared contacts with a search field and page controls">

For example, searching for the library finds everyone who works there.
Choose Amina to see her two numbers, then tap the one you need.

<img src="images/phonebook-numbers.png" width="410" alt="A search for Harbour shows four contacts at Harbour Library with Amina's two numbers expanded">

## Call or transfer from a phone card

On a **SIP account** card, open **Quick contacts** and select
**Phonebook…** at the top. Choose a contact and, if asked, a number.
Check the destination on the card, then press **Call**. The choice is
temporary. It leaves your saved quick dial selection unchanged.

During a call, press **Transfer call** and use **Phonebook…** in the
destination menu. Press **Transfer** to send the call to that number.
You can still use **Keypad** to enter a destination yourself.

In **ESP mirror** mode the arrows follow the contact selected on the ESP
phone. The phone's directory size and the card's quick dial list are
independent.

## Choose which contacts get shortcuts

Open **Contacts** as an administrator. Turn on **Also add a quick dial button** for a
shared contact to add a Dashboard tile and a shortcut in the destination
menu for everyone who can see that contact. Turn it off to keep that person in the searchable
phonebook only. Existing shortcuts are preserved when you upgrade.

When importing a file, keep **List the new contacts in everyone's phonebook**
selected and leave **Also add a quick dial button** off to add the new contacts to
the phonebook without filling the Dashboard. For contacts that should
only identify incoming callers, see [contact sharing](CONTACT_SOURCES.md).

## Browse from an ESP display

On an updated ESP display with LDAP enabled, select **Phonebook** at the
top of the quick list. Use **Next page** and **Previous page** to browse
the directory for the selected account. Tap a name to call its preferred
number. Going back returns to the quick list. Changing the managed line
closes the old page and loads that account's shortcuts.

For example, an account can have two shortcuts and still browse 900 contacts.
See [how to choose the accounts](CONTACT_SOURCES.md#give-two-extensions-a-shortcut).

## Browse without starting a VoIP call

Add a **VoIP Stack Card** in **VoIP phonebook** mode. This view includes
internal extensions as well as shared contacts. Use the search field to
filter the selected phonebook. A telephone link opens the number in your
device's telephone app. To make the call through VoIP Stack, use a SIP
account card or VoIP Dashboard.
