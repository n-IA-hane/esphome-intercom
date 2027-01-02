# One account, SIP phones and Home Assistant cards

Dial **203** and every available phone on **Kitchen** rings. Answer on
the tablet and the other phones fall silent. They share the same number,
voicemail, forwarding rules and Do Not Disturb setting.

<img src="images/sip-account-clients.png" width="510" alt="Kitchen 203 is one SIP account shared by an ESPHome phone, a SIP desk phone, a laptop softphone, a dashboard card and Companion Phone on Android.">

Open **Settings > Devices & services > VoIP Stack** and choose the gear
beside **Kitchen**. To register a second phone or a softphone such as Zoiper,
select the eye beside **SIP password**. Enter the displayed username and
password on the new phone along with the server address and SIP port.
Choose **Cancel** when you finish reading. This keeps the first phone working.

Only an administrator can open the account editor. The saved password is
sent to that editor when it opens and stays masked until you select the eye.
Clearing the field during an edit keeps the current password. If you save
a different password, update every client that uses the account.

Repeated wrong passwords temporarily block new SIP sign-ins from that source
IP. An account that is already registered keeps working on its current
connection. Under **VoIP Stack > Banned IPs**, an administrator can see when
each block expires and choose **Unban** after correcting the password.
Restarting Home Assistant preserves the original deadline. Each new block
writes one line in the Home Assistant log and never sends a notification.

For addresses outside your local networks:

- Sign-ins and calls from a blocked source get no reply, so the phone reports
  a timeout instead of a wrong password. A phone on the local network is still
  told.
- Each time the same address goes back to guessing passwords, the next block
  lasts twice as long, up to 24 hours or your configured duration if that is
  longer. **Unban** or a quiet week starts from the configured duration again.
- Only an address that received a challenge from VoIP Stack can be blocked.
  Forged packets cannot block somebody else.

For a dashboard card, select Kitchen in **SIP account** mode.
For the Android app, see [Companion Phone](USER_GUIDE.md#android-incoming-calls).

An [ESPHome phone](USER_GUIDE.md#add-an-esphome-phone) starts with its own
account. You can [move the ESP to Kitchen](USER_GUIDE.md#move-an-esphome-phone-to-another-sip-account)
or [keep both accounts](USER_GUIDE.md#keep-two-sip-accounts-on-the-same-esp).
The handset uses its own microphone and speaker even when you control it
from an **ESP mirror** card.

The account device and the physical phone device have different purposes:

| Device | Configuration |
| --- | --- |
| SIP account | Extension, credentials, DND, routing, queues and mailbox |
| Physical phone | MAC/model, language, provisioning, lines and programmable keys |

In the account editor, open **Physical phones** and choose a desk phone and
line, such as **Desk phone (1)**. You can edit the same assignment in the
phone's **Lines, favorites and keys** menu in Home Assistant. For an ESP,
select the device itself to use its
[managed line](ESP_REGISTRATION.md#choose-a-sip-account).

### Choose the favorites of an account

You are adding an account for Reception. Open **Favorites** in the form. It
already lists every phone and service that Reception can find. Drag them into
order, remove what Reception does not need and use **Add** for a customer or
another number. Save the account once. Its cards, ESP phones and
[desk phone keys](PHONE_PROVISIONING.md#follow-an-accounts-favorites) show the
list from the top.

<img src="images/account-favorites.png" width="390" alt="The Favorites list of a new SIP account with handles to reorder, a pencil and a bin on every row">

Leave the section alone to accept the whole list. To change it later, open the
account again or use the [stars and handles on a card](DIALING_CONTACTS.md#choose-which-contacts-get-shortcuts).
It is the same list. **Restore the default list** brings back every phone and
service and takes the contacts out.

## Reading the integration page

Under **Hubs**, **VoIP Stack** is the PBX configuration. Home Assistant puts
the PBX device and its system-wide **Call** event in the expandable group
**Devices that don't belong to a sub-entry**. The devices in this group are
managed directly by the integration. Accounts, physical phones and trunks
appear under their own configurations.

Home Assistant translates menus with your profile language. Automatic entity
names such as **Call state** use the system language under
**Settings > System > General**. Different choices can produce a device page
with English menus and Italian entity names. A custom entity name takes
precedence.

Open the configuration gear beside a **SIP account** to edit the line name,
extension, SIP credentials and associated physical phones.
Each physical-phone row shows the phone's name and line, while retaining the
same saved binding. **Incoming calls**, **Groups and queues**, **Outgoing caller
ID**, **Account options**, **Favorites** and **Voicemail greeting and access**
start closed. While you create an account, **Favorites** is already open. For each
incoming-call rule choose **Action** for no rule, voicemail or ending the call,
**SIP accounts** or **Phonebook** for a destination, or **Type it** for a
number. An account with a linked contact also offers **My numbers**.
**Can call external numbers** belongs to **Outgoing caller ID** and applies to
all clients sharing the account. Audio formats are negotiated automatically
from each client's capabilities; the account has no codec preference list.

The separate **Physical SIP phone** entry opens hardware properties,
lines and keys. These translated editor types distinguish the two roles;
changing a display name does not create another account or phone.

<table>
  <tr>
    <td valign="top"><img src="images/sip-account-settings.png" width="340" alt="SIP account editor with the line name, extension, person, SIP username and password"/></td>
    <td valign="top"><img src="images/sip-account-routing.png" width="340" alt="Two incoming-call rules, each with the Action, SIP accounts, Phonebook and Type it choices"/></td>
  </tr>
</table>

## Upgrade existing HA phones

On upgrade from 2026.11 to 2026.12, existing HA/browser phone records are
converted to SIP accounts in place.
Their HA subentry IDs, device IDs, entity registry records and entity IDs,
extensions, names, routing rules and mailbox references are retained. Internal
phone keys and registry unique IDs can be mapped to the SIP account identity;
saved legacy references continue to identify that original account.
A legacy browser phone named `Casa` gets the SIP username `Casa`. A phone named
`Piano Terra` keeps its display name and gets the login `Piano Terra` if it
had no SIP credentials. VoIP Stack creates a password when one is
needed and keeps any existing credentials. The card signs in through HA.

The upgrade preserves every saved login, including values that
resemble retired generated names. A migration association does not prove who
chose the current login. Upgrades from older versions follow the same rule;
new accounts without an explicit login still derive it from their name.
An account routing conflict is reported in Home Assistant Repairs. Correct the
conflicting configuration, then confirm its retry action to ask HA to repeat
the migration. A retry does not invent replacement credentials.

Migration also handles an installation with empty legacy parent settings.
A blocked migration can be retried after correcting its reported problem; a
completed migration leaves no stale retry Repair. Repair guidance identifies the affected configuration
without including passwords or raw exception text. If a genuine conflict
remains, correct it before retrying; deleting and recreating an account would
discard the identity that migration is intended to preserve.

Account snapshots and updates contain only calls belonging to the selected
account. Global diagnostics require their administrative interface; enabling
debug logging does not broaden an account reader's permissions. A held call
remains active: its duration and permitted Hang up action stay available until
the call actually ends. Merely observing the account does not acquire browser
microphone or media ownership.

On upgrade from 2026.11, saved `mode: ha_softphone` is read automatically and
normalized to `mode: sip_account`; `card_mode` and `device_id` references keep
their meaning. ESP mirror and directory cards retain their own
roles. The integration and frontend update together; reload an already open HA
page to load the new frontend. Recreating accounts or rewriting dashboards is
not part of the upgrade.

An existing card continues to receive calls to the same device. For example,
calling `Casa` or its extension `101` rings the clients of the `Casa` account.
The upgrade preserves the account selected by an existing global popup or
dynamically generated dashboard. An enabled popup association keeps the account
callable while its app or dashboard is closed; audio starts only after the
answering frontend opens and prepares its media.

## Availability and live documents

An enabled account is callable when it has a valid SIP registration, a live
associated HA document, an enabled call popup or a configured
[Companion Phone receiver](#android-calls-with-companion).
An enabled popup keeps the account reachable after you close the dashboard.
Saving a card alone does not. A notification can open Home Assistant later.
When you answer, the browser prepares its microphone and audio before
connecting. Static SIP addresses and OPTIONS responses do not replace a SIP
registration. DND, busy state, queue login, pause and wrap-up still apply.

A document can contain a card, dashboard and popup for the same account. Those
views share one web contact, one snapshot store and one command/media runtime.
Separate tabs/windows have separate document identities. The same document can
be associated with several accounts while preserving each account's identity.
A generic HA page does not make every account online.

Online does not depend on CONTROL permission, microphone/camera permission,
HTTP/HTTPS, autoplay, AudioContext state or a call's audio READY. A limited HA
user's live document can contribute to presence; that grants no permission to
read protected call data, answer, control a call or attach its media. Those
operations keep the existing HA authorization and media ownership checks.
Browser APIs report their own capture/playback errors when media is requested.

The global document runtime retains presence and media while views are
unmounted, a popup is closed, or the user navigates between HA panels in the
same document. Background visibility alone does not withdraw presence. Closing
the HA connection withdraws its contacts; a connection that disappears without
an observed close expires on the server. An old connection or callback cannot
renew or remove a replacement's contact.

The document lease is **60 seconds**, renewed once per document every
**20 seconds** for all its associated accounts. An unobserved disappearance
expires 60 seconds after the last valid renewal. An observed connection close
withdraws its contacts immediately; it does not wait for that deadline. There
is no timer per card or popup. Presence expiry is separate from the audio
preparation deadline. When the server detects that an active browser's audio
WebSocket has closed, the browser has **five seconds** to reconnect. Reloading
in time keeps the call. Otherwise that participant leaves, so an abandoned
voicemail recording can finish. A silent network failure can take longer to
detect. Use **Hang up** to end the call immediately.

A suspended, frozen or discarded browser is not guaranteed to renew or respond.
When it cannot renew in time, its contact expires even if the underlying
connection has not yet been observed closing. A discarded document need not run
cleanup, so server expiry remains necessary. The shorter approved lease is not
a guarantee of background-mobile reachability or a browser scheduling allowance.
The runtime requests a renewal on the document's `resume` event. It does not
mark a hidden document offline or grant presence merely because it becomes
visible. See [Chrome's timer throttling explanation](https://developer.chrome.com/blog/timer-throttling-in-chrome-88)
and [Page Lifecycle API](https://developer.chrome.com/docs/web-platform/page-lifecycle-api).

The HA connection remains the primary observed-close owner. In the dependency
environment used for WEB tests (HA 2026.11.1 with aiohttp 3.14.5), HA requests WebSocket
heartbeat at 55 seconds; aiohttp's transport checks for the corresponding pong
within half that interval. Those transport pongs are not evidence that the
document's JavaScript is running, so they cannot replace the renewable document
lease. No private HA heartbeat implementation is patched. Alias selectors keep
separate cleanup handles to the same contact: closing one alias does not remove
a still-retained document, and an old connection's final handle cannot remove
the replacement.

Saved card/dashboard declarations and explicit popup preferences remain in the
configuration index. After changing a dashboard YAML file, use **VoIP Stack:
Reload card associations** to reread it. A failed dashboard read retains the
last configuration; it does not manufacture a live web contact.

## Call audio

VoIP Stack starts one local audio process when the integration loads.
All SIP phones and ESP clients share it. No separate app, extra management
port or router rule is required for the process. SIP signaling, account
permissions, call controls and the choice of destination stay in Home
Assistant. The phones still use their negotiated RTP ports.

Each phone keeps its own negotiated audio quality. The engine can forward
compatible sound unchanged, split or combine packets without decoding,
or convert the samples when the receiving phone needs a different format.
A recording can tap the audio without changing what the other phone hears.

### Choose the card audio codec

Before starting a call, open **Options** on the card and find **Audio codec**
under **Media devices**. The browser remembers the choice alongside its
microphone and speaker settings. Cards in the same browser profile share it.
The setting does not change any SIP phone or ESP account.

* **PCM 48 kHz** is the default. It keeps uncompressed mono samples on
  a WebRTC data channel. Each message contains 10 ms of audio. A missing
  message does not hold up the next one.
* **Opus 48 kHz** uses a WebRTC audio track. It saves bandwidth on mobile
  connections. Compatible Opus packets can cross between SIP and WebRTC
  without re-encoding. A different codec, packet size or receiver limit
  can require conversion.

For example, an ESP may receive L16 at 48 kHz and send microphone audio
at 16 kHz. With the card set to PCM, VoIP Stack sends the 48 kHz samples
to the ESP in RTP byte order and resamples the microphone audio to 48 kHz.
With the card set to Opus, the engine also decodes the card's audio and
encodes the microphone audio. The card keeps your bandwidth preference
even when the other phone uses PCM.

The card starts with its authenticated audio WebSocket and switches only
after the new connection is ready. If WebRTC cannot connect or drops, the
same call uses WebSocket PCM. The setting also applies to the dashboard
in the Companion app. A call answered through the native Android call
screen negotiates its own WebRTC audio track.

WebRTC uses the ICE servers configured in Home Assistant. A direct connection
needs network reachability or a usable relay. Video and controls do not
switch transports.

When Home Assistant is busy, existing SIP calls and buffered announcements
can continue. New actions, newly generated speech and audio sent over the
fallback WebSocket can still be delayed. Packet loss on Wi-Fi can still
cause short gaps.

### Checking startup and recovery

Set the log level of `custom_components.voip_stack` to `info`. The process
ID changes after a restart. The number in brackets identifies one call.

```text
PBX Audio engine ready | PID 2041
[042] Audio: WebRTC | Opus 48 kHz
[042] Audio: WebRTC disconnected -> WebSocket | PCM 48 kHz
```

If the process stops unexpectedly, affected calls end. Look for
`PBX Audio engine lost -> Restarting` followed by a new ready line.
Incoming SIP calls wait up to two seconds for recovery, then receive
SIP 503 if the engine is still unavailable. A second failure within ten
seconds defers another start until the next call. During a normal shutdown
you should see `PBX Audio engine stopped` without a restart attempt.
If the log reports a version mismatch after an update,
restart Home Assistant to load matching code. Reloading the integration
ends existing calls.

## Routing and notifications

Without a SIP registration, live browser client, enabled popup or Companion
Phone receiver, the account is offline and routing applies its `unavailable`
rule. To receive a call with the dashboard closed, enable and save popups
once on the receiving device. Saving a card or configuring a notification
alone does not enable popups.

An incoming call can then remain ringing while a native HA automation sends the
Companion notification, without any frontend open beforehand. Answer opens the
frontend for that account and Call-ID, prepares its media and connects only after
it is ready. The notification has only an Answer action; tapping its body opens
HA, while dismissing it removes only the notice. The original `no_answer`
deadline and configured fallback keep running, including throughout startup;
the deadline is not reset when a document joins.
A call that ends or is routed elsewhere cannot be resurrected by its old link.
An outgoing call does not open an incoming popup on its caller.

The card uses HA authentication and the account's existing access controls.
It neither performs SIP REGISTER nor exposes the account's SIP password.
Microphone preparation occurs for a browser originate/answer operation. If
required audio preparation fails before answer, only that document's candidate
is rejected. Other SIP/web candidates remain eligible. The document remains
online while its connection is live.

## Document commands and snapshots

Card and dashboard Call/Answer controls use the same document operation. The
runtime acquires the required audio, checks the current call and Dial occurrence
again after waits, and submits the command with its account/document identity.
Automatic answer uses the same operation and does not depend on mounting a
card. Receive-only paging does not acquire a microphone or camera. Optional
camera failure does not invalidate prepared audio.

A prepared, authorized media descriptor is observed before the service result,
so the browser can attach and send READY while the PBX waits to commit answer.
The UI uses committed server state; command progress and media-driver progress
are distinct. A later media failure follows active participation/resume
semantics and cannot turn an answered call back into an unanswered INVITE.

One document store orders subscription pushes and query replies before sending
them to views. An old query or retired connection cannot restore a terminated
call. Account snapshots expose `connected_documents`, the number of unexpired
account/document contacts, replacing `connected_cards` (the former count of
state subscriptions). Reading account state is passive and does not itself
create presence. The internal terminal subscription carries `document_id` and
`connection_epoch`; answer/candidate-failure commands also capture generation
and `dial_id` to fence late results from an earlier offer.

## Shared calls and media ownership

Registered SIP Contacts and live web documents are candidates of the same
account Dial. A normal call adopts the first valid committed answer; a click
alone does not select the winner. Losing candidates release their own resources.
Several views in one document share a candidate, while separate live documents
have distinct candidates. Account admission and answer statistics remain one
logical account event. Paging and conference keep their explicit multi-recipient
acceptance policy and use the same presence source.

Opening a card while a handset is talking displays the account's conversation
without opening browser audio or a camera. Closing that observing card does not
hang up the handset. The account remains the unit for DND, routing, queue login,
pause, voicemail and call activity.

To move audio explicitly between handset and card, park the conversation in an
existing PBX slot and retrieve it from the other client. This uses the same
parking, ownership and cleanup mechanism as other PBX calls.

For example, with the default parking configuration, transfer the handset's
current call to `700` or use **P** on the card that owns the media. HA reports a
slot such as `701`. Open the other client of that same account and call that
reported slot. Parking releases the old client while retaining the remote
party's call; retrieval attaches the new client. Merely opening a card is still
observation, not a request to move audio.

Programmable **Monitor/retrieve parking** (`park`) and **Park current call**
(`park_call`) are separate functions. The former watches a configured slot;
the latter requests the model's Call Park action for the current conversation.
Existing `park` keys retain their monitor behavior and target numbers. See
[the key examples](PHONE_PROVISIONING.md#parking-monitor-and-action).

The account device's activity records logical calling, answered and terminal
phases. When supplied by that same call occurrence, the result includes its
reason, SIP status and answering party. Several Contacts do not create several
copies of an account phase; unrelated trunk diagnostics are not its call result.

## DND and phone capabilities

DND belongs to the account. Compatible provisioned phones can synchronize their
native per-line DND with HA through authenticated feature-event subscriptions.
The server publishes the current state at subscription and after changes;
explicit ON/OFF operations are idempotent.

Support is declared by the selected model profile. A phone's local DND setting
remains local when its model/firmware does not implement the qualified feature
protocol. A rejected call (`486` or `603`) is never interpreted as a persistent
DND command. Software protocol qualification and a physical handset test are
separate evidence.

**Auto Answer** applies to all browser clients sharing the account. Each
browser needs microphone permission. Configure automatic answering on a
physical phone separately.

**Send Camera** controls only the local browser's camera. Other clients on
the same account keep their own choices. You can receive video with your
camera off. For a TTS or media announcement, use the
[`voip_stack.announce` action](USER_GUIDE.md#make-an-announcement-without-a-browser).

## Adopt a phone before assigning an account

With phone discovery enabled, HA shows announced phones for review, even
when provisioning is off. Enable provisioning before adopting one. Account assignment is optional during adoption: an
unassigned handset remains available for later association. DHCP addresses are
not the phone's stable identity. Its MAC/model and private provisioning
credential identify it; an optional network hint does not determine online
state.

Removing the last managed line invalidates old credential-bearing output and
generates the vendor revocation for the line that the integration owned. The
private provisioning URL remains usable for delivering that revocation. Unmanaged
slots and unrelated settings are preserved.

The unassigned profile contains no SIP or LDAP account passwords. Account
deletion, account password rotation and physical dissociation are different
operations: dissociating one handset does not disable a shared account on its
other clients. Delivery waits for calls on the old managed line to finish, and
download alone does not prove the handset applied a removal.

See [managed phones](PHONE_PROVISIONING.md), [routing](PHONE_ROUTING.md) and
[groups and queues](GROUPS_AND_QUEUES.md) for the respective controls.

<a id="companion-phone-on-android"></a>

## SIP phones over the internet

A desk phone can ring at home while a softphone on mobile data rings for
the same extension. Both use the same SIP account. Each registered phone
gets a return address for its own network.

Some UDP phones behind NAT repeat their local address and port when they
answer. If these match the Contact in the authenticated registration,
VoIP Stack sends the acknowledgement, call updates and hangup to the
address and port it observed at registration. This prevents a call from
dropping about 32 seconds after answer. If the phone supplies a different
host or port, VoIP Stack follows that change. An explicit SIP proxy route
still takes precedence.

1. Open **Reconfigure > General settings** and enable **SIP phones over the Internet**.
   By default the PBX takes the hostname from the external Home Assistant URL.
   The web port and URL path are ignored. Keep the local advertised address
   reachable on the LAN.
2. If the external URL points to a web proxy, use **Public address for external
   SIP phones** under **Advanced settings** to enter a DNS name that reaches the SIP router.
   A dynamic DNS name works. For one address family you can also use a public IP literal.
3. If that hostname resolves to a private address at home, choose a DNS
   server that gives the public answer for this lookup. The other Home
   Assistant lookups keep using the system resolver.
4. Private IPv4 networks and IPv6 unique local addresses are local by default. Add other routed
   local networks as IPv4 or IPv6 CIDRs if phones on them can reach the local address.
5. Check the router and firewall for the configured SIP transport and media
   ports. Keep port numbers unchanged. For example, with SIP 5060 and RTP
   base 40000, allow the required SIP transport on 5060 and UDP 40000 through
   40401 for the media base and relay pairs. A web proxy alone cannot carry
   these SIP calls. This setting never changes firewall rules or enables
   encryption. Prefer a VPN when direct access is unsuitable.

Test from mobile data with Wi-Fi off. Call in both directions, talk on both
ends, add video, then hang up and repeat. Registration alone tests signaling.
If the public DNS record expires during an outage, new external calls need
a valid answer again. LAN calls continue independently. A public IP change
can interrupt calls already in progress. Carrier-grade NAT may require a
VPN or a provider offering inbound connectivity.

This setting is initially off. Trunks retain their own media policies.
The Internet provisioning URL downloads phone settings separately.

### When strangers knock on the open port

Soon after you open a SIP port, unknown addresses try to call or sign in.
This is normal. It does not mean that somebody got in. Calls without a valid
account are refused, and repeated wrong passwords block the address for longer
each time. You see it only in the log and under **Banned IPs**. You do not need
to do anything, even with a basic home router.

A few choices keep the risk low:

- Open a port only if you need it. A VPN for your own phones needs no open SIP
  port, and a [registered trunk](SIP_TRUNK.md#do-you-need-to-open-a-port)
  normally needs none.
- Keep the long password that VoIP Stack generates. In the account settings, a
  new password must have at least 8 characters and differ from the name, login
  and extension. Older short passwords keep working, so replace them before you
  open the port.
- Turn off external calls on accounts that do not need them.
- Ask your phone provider for a spending limit and a block on premium and
  international numbers. This is the best protection if a password is ever stolen.

**SIP phones over the Internet** sets the address that remote phones use. It is
not a firewall. If your router forwards the port, strangers can knock even when
the setting is off. Public IPv4 addresses meet the same silence and the same
growing blocks.

### IPv6 for SIP phones

IPv6 support is experimental and disabled by default. Leave **Local IPv6 address for SIP (experimental)** blank in **Advanced settings** to run IPv4 only.
To add IPv6, enter a stable IPv6 address already assigned to the Home Assistant
host or container, such as `fd12:3456:789a::20`. Omit brackets, port and prefix.
The host manages addresses through static configuration, SLAAC or DHCPv6.
Check that the address is visible inside the container before saving.
An address starting with `fe80:` only works on its local link.

Both families use the same SIP port, accounts and media port range.
A phone on IPv6 can call an IPv4 extension. The PBX selects the address
family independently for each leg, including audio, video and RTCP.
A trunk can use a provider hostname with A and AAAA records. Use brackets
around an IPv6 literal in SIP URIs, for example `sip:305@[fd12:3456:789a::20]`.

For a globally routed IPv6 address, point the AAAA record at the PBX and
limit access in the IPv6 firewall. A router's own AAAA record reaches the
router. It only works for the PBX if that router also forwards the SIP and
media ports. With a unique local IPv6 address and Internet phones enabled,
the PBX looks up the public AAAA record independently of the IPv4 A record.
A missing or expired record affects only its own family.

Check **IPv6 SIP listener** in System Health. If the configured address is
missing, IPv4 remains available. Restore the address and reload VoIP Stack.
To turn IPv6 off again, clear the field and save. Schedule the change outside
active calls because it reloads the listener. Remove any obsolete AAAA record
or forwarding rule separately so phones stop attempting that route.

### Check a phone that cannot register

In **Settings > System > Logs**, search for `SIP registration authentication failed`.
The warning identifies the configured account and the source IP seen by the PBX.
Check the phone's SIP login and password. A normal first challenge or an expired
challenge does not trigger a warning. Repeated failures for one account produce
at most one warning per minute while its credentials stay unchanged.

If a registered phone can sign in but an incoming call fails with SIP 488,
check **Settings > System > Repairs**. VoIP Stack reports the last identified
phone or trunk whose offer lacked usable audio or contained an unsupported
media description. Check the audio transport, codec and packet duration.
An unsupported optional video codec in an initial answer can leave the call
connected with audio only.

### Switching networks

When Internet access for SIP phones is enabled, the PBX grants external
registrations up to 120 seconds, within the configured minimum and maximum.
A shorter valid request stays shorter. Local phones keep their normal leases.
The PBX classifies the connection by its source network, even during a DNS outage.

The phone must open a new connection and register when the network changes.
A new registration can be used immediately. SIP Outbound clients that supply
both an instance ID and a registration ID can replace the matching flow while
other phones on the same extension stay registered. Ordinary SIP contacts
remain independent until removed, disconnected or expired.

A smartphone can wake up too late to renew its registration in time. Over
TCP the phone stays reachable while its connection is open, for up to the
time it originally asked for plus one minute. Closing the connection removes
the phone at once. Use TCP for a softphone on a mobile network.

On Linux, TCP keepalives start after 30 seconds of inactivity. A connection
that stops acknowledging traffic normally closes in about a minute. UDP has
no equivalent connection state. A phone that disappears without unregistering
can remain listed until its lease expires.

For a roaming test, leave a second phone registered on the same extension.
Switch Wi-Fi off, place a call in each direction and check both audio paths.
Repeat after Wi-Fi reconnects. If your network uses different DNS answers
inside and outside the LAN, check that the phone resolves the hostname again.
An active call can drop during the switch.

## Android calls with Companion

Sign in to the same Home Assistant server in [Companion Phone](https://github.com/n-IA-hane/companion-phone).
In **Settings > Companion app > your server > Security**, check **Incoming calls**.
Allow microphone access and notifications. Set **Persistent connection** to
**Always** for Local Push. Reopen the SIP account editor and select the handset
under **Companion phones**. The phone uses its Home Assistant login. SIP
credentials stay with the PBX.

The phone rings through Local Push and starts WebRTC audio after a manual answer.
A phone can reach Home Assistant over HTTPS and still have no working media path.
Experimental builds with remote audio support read the current [Home Assistant WebRTC settings](https://www.home-assistant.io/integrations/web_rtc/)
for each offer. Companion Phone test.2 also reads the server list through the
authenticated WebSocket. The initial test.1 app has no client-side lookup.

STUN helps find a direct route. Some mobile networks require a TURN relay.
The experimental PBX uses the first supported STUN and TURN endpoints in the list. Put a
reachable relay first if you configure several. Check both directions after
answering. A call over a VPN tests the VPN route, so test separately over
cellular with Wi-Fi and the VPN off before relying on remote access.
