# Phone routing defaults

A phone's routing settings live in Home Assistant. They apply even when its
card is closed, and the ESP mirror card edits the same backend settings as a
SIP account card. Direct SIP calls sent to an ESP's IP bypass the HA dial plan.
Use its HA phonebook route when the backend must apply these rules.

An enabled account is callable with a valid SIP registration, a live associated
HA page, or an enabled popup receiving association saved in HA. The popup
association remains a receiver while its app or dashboard is closed; a saved
card alone does not. Without any of these receivers, the unavailable rule applies.
A call offered to an enabled popup receiver keeps its original no-answer deadline
while a native HA notification opens the frontend and prepares its media. See
[accounts and clients](ACCOUNTS_AND_CLIENTS.md).

In the SIP account configuration, open **Incoming calls**. Each rule has one
menu: **No rule**, **Voicemail**, **End the call**, or a directory destination.
Selecting a destination forwards the call there; you can also enter a number
or SIP address. The four rules cover all incoming calls, busy, unavailable and
unanswered calls. Existing saved rules keep their meaning when reopened.

Open the phone card's **Options > Call routing**, or choose the native action
**VoIP Stack: Configure phone routing** and select the phone in the device picker.

| Setting | Behavior |
| --- | --- |
| Always forward to | Route new calls to another phonebook destination. |
| When busy or Do not disturb | Use the alternate destination when the phone is already busy, has DND enabled, or returns SIP `486 Busy Here`. |
| When unavailable | Use the alternate destination when the phone is offline or the SIP attempt reports temporary unavailability. |
| Ringing timeout | Optional number of seconds to wait for an answer. |
| After timeout | Hang up, forward, or enter an enabled voicemail mailbox. |
| Preferred outgoing SIP trunk | Choose this phone's default provider for external calls. |

A phone can lose its network connection while its registration is still
valid. If no device reports ringing or other call progress by the SIP
invitation deadline, **When unavailable** applies. A `100 Trying` alone
only acknowledges the request. If a device reports ringing (`180`) or
session progress (`183`), its unanswered call follows **After timeout**.
The PBX can start the next destination while it closes the earlier attempt.

An account without its own ringing number inherits the PBX value from
**Reconfigure > General settings**, initially filled with 120 seconds. An
explicit zero means unlimited. The no-answer destination is independent of
that number: it can run on an inherited deadline. With no fallback, expiration
ends with `no_answer`. Existing positive values remain unchanged. See the
[ringing policy guide](RINGING_POLICY.md) for overrides and migration details.

![Optional ringing timeout and its three outcomes](images/phone-no-answer-policy.svg)

## Forward direct calls to a linked mobile

In [Contacts](CONTACT_SOURCES.md#link-sip-accounts-to-one-contact), link the
person's SIP account and give one of their numbers the **Mobile** label.
Choose **Save and configure SIP account** beside the account, or **Configure
SIP account** if nothing changed. Open **Incoming calls**.
Under **If unavailable**, choose **Mobile** followed by the number. To forward
missed calls too, select the same mobile under **If unanswered**. Use **Always**
only to bypass ringing.

Here Alex wants calls to go straight to the mobile when the extension is
unavailable. Otherwise, the extension can ring for **20 seconds** before
forwarding an unanswered call. Turn off **Use system ringing time** to set
that time for this account.

<img src="images/phone-mobile-routing.png" width="430" alt="Incoming calls with Alex's mobile selected for If unavailable and If unanswered and a ringing time of 20 seconds">

All four menus accept a mobile. Each selection follows that specific number
through edits. A work number marked as preferred has no effect on it. If the
contact is disabled, unlinked or a number is deleted, select a new number
explicitly. A missing choice never silently forwards to a different person.
The [outgoing line and external call permissions](SIP_TRUNK.md) still apply.
The mobile network handles any unanswered forwarded call, including carrier
voicemail. A forwarded call can incur the provider's normal charges.

You can keep the number private. The public phonebook and cards only need to
know that the destination is a mobile. Edit the number from the account's
Contacts link. Each account keeps its own policy, even when two accounts
belong to one person. Individual forwarding rules apply to direct calls.
Queues and ring groups have their own exits.

## Choose a simple default first

For a kitchen phone, enable a 20-second ringing timeout and choose **voicemail**.
Leave the destination empty to use the kitchen's mailbox. Enable that mailbox
separately in the phone configuration. To ring another phone instead, choose
**forward** and enter its name or extension.

To set the same policy in an automation, add **VoIP Stack: Configure phone
routing**, select Kitchen in **Phone**, set **Ringing timeout** to 20 and choose
**Voicemail** in **When nobody answers**. The picker saves the phone reference;
no device-ID lookup is required.

Omitted fields keep their current settings. Set the timeout to zero to disable
it, or clear a forwarding destination to remove that rule. The
[action reference](SERVICES.md) retains the advanced field names.

## Let an automation decide

Use a native VoIP call trigger and its normal call-control actions when the
choice depends on time, presence or another HA condition. The trigger binds
that execution to the call. An accepted `forward`, `tts_say`, voicemail or
hangup action controls that call and supersedes its default route.

An automation that only sends a notification does not claim the call. The
configured default remains available. This keeps a notification-only rule from
leaving callers waiting forever. The unanswered trigger also offers a bounded
decision window before the phone's default timeout action runs.

For example, a native unanswered-call automation can speak a greeting and then
use **Send to voicemail**. Once voicemail takes ownership, do not append a
hangup: it owns recording and termination. See the
[automation cookbook](AUTOMATION_DIALPLAN.md) and [voicemail guide](VOICEMAIL.md).

A ring group controls its own attempts and fallback. Individual members do not
apply personal no-answer forwarding while other group phones are still ringing.
Explicit forwarding actions retain their configured failure policy. Routing
loops are rejected rather than creating an unbounded chain of new calls.

<details>
<summary>Advanced: answers, cancellation and failed destinations</summary>

A SIP final answer ends the ringing period. Early media or a provisional `183`
does not count as answering. An already-connected caller can still be waiting
for a different phone, for example during a parking return. The deadline follows
that destination leg, not the caller's answered state. If a phone answers while its audio bridge is being
prepared, the no-answer rule cannot take the call away.

The caller remains on the same call when a failed or unanswered destination is
replaced. Its old SIP transaction is retired by the existing call owner. A slow
CANCEL exchange cannot delay audio to the replacement. Busy fallback does not
convert a `603 Decline` into another call, and authentication/permission errors
are not treated as temporary unavailability.

</details>

<details>
<summary>Advanced: SIP 302 forwarding from a local account</summary>

A registered local phone can return `302 Moved Temporarily` with one or more
`Contact` destinations. VoIP Stack acknowledges that transaction and resolves
those destinations through the normal dial plan, including account routing,
HA receive adapters, registered SIP Contacts and the original caller's external
call permissions. An external SIP URI remains an ordinary SIP URI; a redirect
does not grant new access rights.

The caller keeps its original call identity. Other original Contacts remain
eligible to answer, and the normal first-answer arbiter closes losing branches,
including a late SIP answer after cancellation. Contact preferences retain their
priority. A phone that has fully left the offer releases its account claim.

The saved **Local redirect maximum hops** setting in the PBX advanced SIP
configuration starts at 5 and accepts 1 through 32. Revisited destinations fail
with `482 Loop Detected`; exceeding the configured bound fails with `483 Too Many
Hops`. A `302` received from an outgoing trunk is never followed. Local application
destinations are handled through the existing automation and call-routing actions,
rather than this transport redirect adapter.

</details>

## Multiple providers

Use **Add SIP trunk** on the integration page to create another named line.
Choose the global default in the main integration configuration. A call action
can select another trunk explicitly; otherwise the phone preference wins over
the global default. An unavailable selected line fails visibly instead of
quietly using a different provider. See [SIP trunk configuration](SIP_TRUNK.md).
