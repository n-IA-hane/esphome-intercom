# SIP trunks

Home Assistant can connect named SIP trunks to providers or PBXs, either with
registration or as a static trunk authorized by source IP or a bound SIP
account. ESP devices can keep
using SIP through HA. Coordinated firmware can also configure
independent registered accounts for another PBX; those accounts are separate
from HA's trunk settings. See [ESP registration](ESP_REGISTRATION.md) for the
required firmware channel.

Each trunk has its own connection, credentials and incoming routing settings.
Disabled trunks do not register or accept new external calls. Local calls work
without any trunk configured.

## Who can call Home Assistant?

A handset or managed ESP with a VoIP Stack SIP account uses its existing login
and password. When the initial INVITE needs credentials, HA responds with
**401 Unauthorized** and the phone resends it with SIP Digest credentials. Only the authenticated call
rings or enters a PBX service. This applies to calls that send their audio or
video offer later, too.

To accept incoming calls from a local device that cannot use a SIP account,
add a [static trunk](#static-trunk-without-register) for that device. For
example, choose **Add SIP trunk**, clear **Register with the provider** and press
**Next**. Set **Provider server** to the door station's address and choose its
**Connection type** in **Connection**. In **Incoming calls > Trusted incoming
addresses**, enter the door station's single IP, such as `192.0.2.45/32`.
Choose its **Incoming call destination**. Use an IPv6 `/128` for one IPv6 device, or a restricted subnet
only when all its signaling peers should share that trunk's routing policy.
This works with a local device without a provider subscription. The first
trunk proposes becoming the outgoing default. On the first page, clear **Default
outgoing connection** to keep calls on explicitly selected routes instead. Turn it
on when you add a provider later.

A directory contact remains a destination you can dial. Its address or
display name does not authorize incoming calls. Existing configured trunks
continue to use their own source and routing settings.

The local registrar challenges REGISTER and initial account INVITEs with
Digest MD5 and `qop="auth"`. Phones must return that protection parameter and
its nonce count. As a client to a provider, VoIP Stack supports SHA-256 and
SHA-512-256 as well as MD5. A provider challenge that omits `qop` selects
the legacy Digest response for compatibility. Modern SIP Digest requires
clients to send `qop` even when its default is `auth`.
See [RFC 8760 §2.6](https://www.rfc-editor.org/rfc/rfc8760.html#section-2.6).

### Calls between PBX systems

Use [Caller identity and calls between PBXs](TRUNK_CALLER_IDENTITY.md) for the
explicit caller-versus-trunk policy, crossed SIP accounts, native extension
range routes and a deployment with another PBX in the middle.

When HA sends an identified incoming trunk caller to a local SIP destination,
the new leg preserves the caller's complete `From` URI, including its domain.
The new leg still owns its own dialog tag and reachable HA `Contact`. An
explicit identity configured for an outgoing trunk takes precedence when the
call is sent through that trunk. Retaining a local browser in a transfer keeps
that browser's identity; it does not reuse a previous participant's identity
from the call history.

## Which phones may use the trunk?

Every account is allowed by default. In the account configuration, open
**Outgoing caller ID** and change **Can call external numbers**. The account setting
applies to its browsers, SIP phones and ESP clients. The native action
**VoIP Stack: Set external call access** remains available from automations and
Developer tools and changes the same saved permission. The permission persists
through restart and rename.
It controls new outgoing trunk legs routed through HA, including forwarding and
transfers. Incoming and internal calls continue; changing the permission does
not hang up a call already established.

See [the editor walkthrough](AUTOMATION_DIALPLAN.md#control-external-calls-per-phone)
and [permission scope](SERVICES.md#external-call-permissions). This per-phone
permission is separate from the source-IP list that authenticates a static
trunk's incoming traffic.

## Setup flow

The first VoIP Stack setup step configures HA's local SIP
endpoint identity and media ports:

- SIP port
- RTP base port
- advertised host/IP
- optional Assist intents and callable Assist endpoint
- optional SIP/RTP diagnostics
- optional browser SIP video
- optional local SIP registrar

After setting up the integration, open **Settings > Devices & services >
VoIP Stack**, then **three-dot menu > Add SIP trunk**. The integration page also
has an **Add SIP trunk** shortcut. Each line is a separate configuration subentry
with its own device and readiness entity. Use its configuration control to edit
it; the main integration's Reconfigure flow no longer contains provider settings.

![Integration menu: Add SIP trunk](images/pbx-add-trunk-menu-dark.png)

![Add a named SIP trunk](images/pbx-add-trunk-dark.png)

The screenshot shows adding an additional line to an existing installation.
Give the line a name, such as Home or Work, and choose **Register with the provider** if
the provider requires account registration. **Default outgoing connection**
is initially checked for the first trunk and is editable for every
line. Unchecking the current default clears that selection; editing a different
line unchecked leaves the selected default alone. Press **Next** to enter
**Provider server**, **SIP username**, **SIP password** and **Incoming call
destination**. These common fields remain visible. Other settings start closed:

| Section | Settings |
| --- | --- |
| Connection | UDP/TCP, or TLS for registered trunks, remote SIP port, local SIP port for UDP registration, domain, authentication username, registration duration and outbound proxy. |
| Incoming calls | Called-number rules, [direct dial number blocks and exact numbers](INBOUND_NUMBERS.md), trusted incoming addresses, an incoming peer SIP account, a [ringtone](DISTINCTIVE_RINGING.md) for this line and the switch that lets automations route calls. |
| Caller identity | Keep the caller's identity or use the trunk's outgoing number and name. |
| Media | Network address handling and permitted audio/video formats. |
| Advanced | Connection checks and known path-size constraints. |

UDP and remote port 5060 are the starting defaults. Leave domain and authentication
username empty to use the provider server and SIP username. Change them only
when the provider requires it. When editing a saved trunk, the password field
starts blank: leave it blank to keep the existing password, including any
spaces. A new registered trunk still needs a password. A validation error opens
the affected section so it can be corrected before saving.

**Moving from another PBX?** Choose **Save settings without connecting** on a new
or disabled line. Enter the server, credentials, local port and incoming routes.
Saving checks the form and keeps the line off. It sends no REGISTER or OPTIONS
and leaves the outgoing default alone. When you are ready, reopen the line,
enable it and save to test registration.

Turning **Enable this connection** off by itself keeps the previous settings
and stops the connection without opening the details page.

<img src="images/pbx-trunk-details.png" width="580" alt="Native trunk draft with provider credentials and incoming destination above five closed settings sections"/>

_Actual native Home Assistant LAB draft. Provider credentials are empty and the
incoming destination is a LAB account. The draft was closed without saving or
starting a provider connection._

Registered trunks are tested before saving. A failed registration leaves the
previous saved configuration and working connection intact. A successful edit
adopts the validated connection; it does not send a second concurrent REGISTER.
Finish active calls before changing a trunk's connection settings. Renaming a
line or editing incoming routing does not replace its connection.

An existing single trunk is migrated to a named **SIP trunk** entry, retaining
its credentials, incoming routing and default selection.

A disabled legacy line remains disabled. When another provider is already
configured, it remains a separate line with its own settings. Migration retains
an explicit default, including an explicit no-default choice, rather than
silently selecting or overwriting another provider.

For UDP registrations whose SIP response reports an address or port translated
by NAT, the trunk sends periodic SIP OPTIONS on the registered socket. This
maintains the signaling mapping between REGISTER refreshes without changing
the registration status or creating phone calls. Home Assistant shutdown also
closes the owned registrations before releasing their transports.

### Find the provider server through DNS

Some providers publish their servers only as DNS SRV records, so the server
name has no address of its own. Set **Remote SIP port** to **0** for these
providers and enter the name they supply as **Provider server**, for example
`tel.t-online.de` for Deutsche Telekom.

Home Assistant then looks up the SRV records for the selected transport and
tries the servers in the published order. If one reports `503`, registration
moves to the next at once. A server that does not answer over UDP is given up
after about half a minute. A published server without an address is skipped.
Refreshes stay on the registered server while DNS still lists it. Without SRV
records, the trunk uses the server name with port 5060, or 5061 for TLS.

Any other port connects directly to that port without an SRV lookup. An
**Outbound proxy** entered without a port follows the same setting.

### Register two UDP lines with the same server

If a provider removes the `line` parameter from its incoming requests, give
each registration a separate UDP port on Home Assistant. Open **Connection**
on each trunk. Keep **Remote SIP port** at the value supplied by the provider
and change **Local SIP port** on each line. For example, both lines can use
the same registrar while phones keep calling Home Assistant on port 5060.

| Line | Provider server | Remote SIP port | Local SIP port |
| --- | --- | --- | --- |
| Accounts | 192.0.2.10 | 5060 | 5070 |
| Sales | 192.0.2.10 | 5060 | 5072 |

<img src="images/trunk-local-sip-port.png" alt="Sales trunk using remote SIP port 5060 and local SIP port 5072" width="410">

Home Assistant registers from each selected port and advertises it in the
SIP Contact. An incoming call on that socket must come from the expected
peer. The socket identifies the line even when the provider omits `line`.
The PBX then applies that line's [called-number rules](INBOUND_NUMBERS.md).
The `To` header cannot select a trunk. An ambiguous call to the shared phone
port is rejected.

Leave **Local SIP port** at **0** for automatic assignment and the existing
shared listener Contact. A fixed port must be free, between 1 and 65535,
and distinct from the phone listener and other enabled trunks. A disabled
line retains its setting and releases the port. Use automatic assignment
for TCP, TLS or a trunk bound to an incoming SIP account. Static trunks
continue to use the shared listener.

For a public IPv4 provider over UDP, VoIP Stack learns the public SIP
address and port from `received` and `rport` in the matching REGISTER
response. It uses that Contact for this line's registration and dialogs
while the mapping is valid. Two lines behind the same router can have
different public ports. Direct routing keeps the local Contact.

Test one incoming call on each number. Check the actual UDP destination
at Home Assistant. Calls to Accounts should arrive on 5070 and calls to
Sales on 5072, even if the router uses different ports on the public side.
If both arrive on 5060 without a valid `line` parameter, registration can
still look healthy while incoming calls are rejected as ambiguous.

### Do you need to open a port?

A registered trunk normally works without forwarding the SIP port. VoIP Stack
contacts the provider first and the router keeps that path open. If you added a
forwarding rule for the trunk, remove it and test an incoming call with audio in
both directions.

Keep a rule only for phones outside your home, for a static trunk or if that
test fails. Limit it to your provider's addresses if the router allows it. That
limit also stops phones on mobile networks. See [what to expect when a port is
open](ACCOUNTS_AND_CLIENTS.md#when-strangers-knock-on-the-open-port).

The person at the other end of a trunk can ask to be transferred to one of your
extensions. A transfer they request never dials an outside number on your line.
Your own phones can still transfer to outside numbers.

### Choose codecs for each trunk

Open the named trunk's configuration, expand **Media** and edit **Allowed audio
formats** and **Allowed video formats**. These selections apply to incoming and outgoing calls on that line.
Each trunk has independent settings; local ESP and browser calls keep their
own capabilities.

VoIP Stack automatically negotiates the best common format for each leg from
the peer's declared capabilities. Global and per-account codec preference lists
are not needed. Current Contact OPTIONS can narrow a phone's initial offer;
phones without usable OPTIONS still negotiate through ordinary SDP offer/answer.

The trunk selections are filters, not a preference order. Their order never
forces a lower-quality codec. For example, a voice-only provider may require
only PCMA and PCMU with video disabled. Only selected codecs are permitted on
that trunk, including later media updates and any fallback attempt. The default
initial trunk offer contains the available Opus, G.722, PCMA and PCMU codecs.

- At least one audio codec must be selected. A call also needs an actual
  codec in common with the peer and the local media path. Selecting a codec
  does not install a decoder or enable a new transcoder.
- An empty video selection disables video on this trunk. Selecting video
  codecs does not enable the integration's video option or the caller's camera.
- On video-capable calls, **Send Camera** controls transmission. With the
  camera off, the phone can still negotiate video reception (`recvonly`).
  Enabling the camera during the call updates its sending direction.
- The selections are allowlists. RTP payload mappings, clock rates, supported
  H.264 profiles and the peer's declared capabilities determine the offer.
- DTMF telephone events are negotiated separately from the audio codec list.
- PCM refers to the existing Dahua PCM compatibility format. L16 and L24 are
  separate RTP encodings; their names are not interchangeable.

An established call keeps the policy with which it was negotiated, including
later media updates. Finish active calls before editing the trunk. Calls
without a compatible audio format fail cleanly instead of sending a different,
unselected codec.

### Large SIP invitations

Restricting the codec list to the peer's actual capabilities keeps SDP offers
smaller. Authentication headers and video descriptions can still make an
INVITE too large to fit one IP packet.

The PBX starts compacting the complete trunk INVITE at 1300 bytes, or earlier
if it exceeds the capacity of one packet on a smaller configured path MTU.
Until then it keeps the extended form. Compaction
preserves caller names, routing, media directions, codec order and video sections.
Authentication is calculated over the final body, including `auth-int` retries.
For Opus, an oversized offer can omit the two explicit mono defaults while
retaining its bitrate limit and any stereo preference. [RFC 7587, section 6.1](https://www.rfc-editor.org/rfc/rfc7587.html#section-6.1)

When UDP is selected, the PBX sends the entire SIP message as one UDP
datagram. IP can fragment it to cross a smaller link and the receiving host
reassembles it. This also applies when a 401 or 407 challenge makes the
second INVITE larger than the first. If the UDP INVITE is still at or above
the compaction threshold, the PBX logs a warning once for that transaction
with its final byte count, CSeq and Call-ID. In the trunk's **Advanced** section,
set **Known path MTU** to the IP MTU, or leave it at `0` when unknown.

By default a registered UDP trunk sends the initial INVITE and its
authenticated retry on the registration socket. **Allow TCP for large call setup
messages** lets the PBX choose a separate TCP connection before the first
INVITE is sent, even with an ordinary UDP registration. The registration
continues on UDP. Enable this setting only for a provider that accepts calls
over TCP. After compaction the TCP threshold is 1300 bytes, or the known
path MTU minus 200 bytes if that is smaller.

When registration used Digest authentication, the PBX estimates the size of
a challenged INVITE before sending the first one. It uses the byte count of
the registration credentials on the wire, adjusted for the called URI and
the longer proxy header name. This estimate stores only lengths. If the
compacted retry would still reach the threshold, the call starts on TCP.
The audio and video formats keep their negotiated preference order.
A provider can use different challenges for registration and calls, so the
actual retry size can differ from the estimate.

An RFC 5626 Outbound flow stays pinned. Once an INVITE has been sent, its
authenticated retry uses the same transport. Each SIP request still has
to fit in one UDP datagram. Explicit TCP
and TLS trunks keep their configured transport. [Transport diagnostics](troubleshooting.md#a-call-fails-before-an-outbound-invite-appears) · [RFC 3261, section 18.1.1](https://www.rfc-editor.org/rfc/rfc3261.html#section-18.1.1)

### Route incoming calls to a particular phone

Select the receiving phone under **Incoming call destination**, for example
`Bedroom`. The selector lists callable accounts, contacts and groups once,
using their names. Phone settings such as DND switches are not destinations.
An Automation contact such as `Welcome` is a callable destination too.
You can also enter a group,
extension, account name or SIP URI manually. Select the actual Home Assistant
account by its displayed name, rather than entering the legacy `HA` alias. A
new trunk proposes the preferred HA account when one is configured. Keep that
selection for ordinary incoming calls to HA, or choose another destination.
Existing saved destinations, including an explicitly empty one, are preserved.
This is independent of the outgoing default trunk. A called destination that already
matches the phonebook takes precedence over this fallback target. If a
provider sends its own registration username as the unchanged Request-URI,
the configured incoming destination handles that technical address, even
if a local phone shares the login. Explicit DID mappings still take priority.

Deleting the default trunk clears that selection immediately and does not
choose another provider, even when only one line remains. The integration also
cleans up a stale selection at startup. Home Assistant Repairs explains how to
choose a new default; selecting one clears the notice. Phone-specific or
per-call selections of existing lines continue to work.

### Choose an outgoing line

The selection order is:

1. **Outgoing SIP trunk** in the call or forward action.
2. The calling phone's **Outgoing SIP trunk** preference under its card options,
   also configurable with `voip_stack.set_phone_settings`.
3. The integration's default trunk.

In the card, **Advanced** under **Call** chooses the line of the next call only.
It appears with more than one line, or when the account has a direct number. See
[show each person's direct number](TRUNK_CALLER_IDENTITY.md#show-each-persons-direct-number).

The action editor uses HA's device picker, showing trunk names. It stores a
stable reference. An unavailable selected line produces an error; a working
default or another provider is never substituted silently. Internal calls do
not require a working external line.

Backend announcements can select a trunk as well. Create an Automation contact
named `Wakeup-Caller` and an external phonebook contact named `Delivery phone`,
then use:

```yaml
actions:
  - action: voip_stack.call
    data:
      source_automation: Wakeup-Caller
      destination: Delivery phone
      trunk_id: Work
      answer_timeout: 30
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      language: en_US
      message: "A parcel has arrived."
  - action: voip_stack.hangup
```

`Work` is the configured trunk name in this readable example; choose the device
in HA's editor to retain the selection across renames. Replace `tts.piper` with
your TTS entity. No browser or ESP caller is needed. The call action waits for
the remote answer, and the following actions control that execution's call.

### Select a line for one ESP call

The same **Outgoing SIP trunk** selector works when the calling phone is an
ESPHome device. This requires firmware exposing the native actions
`start_call_on_line(dest, line, send_video, receive_video)` and
`hangup_call_if_id` from matching rebuilt firmware. ESP creates the SIP Call-ID;
HA selects routing after the actual INVITE arrives.
Older firmware can still make ordinary calls and use its persistent phone
preference; choosing a line for one action returns an explicit upgrade message.

In **VoIP Stack: Call**, select the ESP in **Calling phone**, select the named
line in **Outgoing SIP trunk**, and enter the contact or number in **Destination**.
The [action-picker screenshots](USER_GUIDE.md#choose-the-calling-phone-in-the-editor)
show how to choose the phone by name.

Choose the phone and trunk through HA's device pickers. Names are shown in the
editor; the stored device references survive renames. HA allocates a unique
Call-ID, passes it to that ESP through its existing native API connection and
accepts the line selection only on the matching SIP INVITE from that phone for
that destination. The eight-second command deadline waits for this INVITE, not
for the called person to answer. No line preference is written back to the ESP
or saved for its next call.

Cancellation targets that exact Call-ID. A late INVITE from a cancelled action
is rejected, and a missing or unavailable selected line never falls back to
another provider. Persistent phone preferences apply to calls routed through
HA; calls made directly to another device IP bypass these rules.

### Static trunk without REGISTER

Disable **Register with the provider** when the other PBX or provider routes calls to a
fixed SIP address instead of accepting account registrations. In this mode (UDP or TCP):

1. Set **Provider server** to the destination for outbound calls. Its port is
   **Remote SIP port** under **Connection**.
2. Under **Incoming calls > Trusted incoming addresses**, add each IP address or
   CIDR network supplied by the provider.
   These are the source addresses of its SIP signaling, which may differ from the
   outbound server. Use literal IPv4/IPv6 addresses or restricted networks; `/0`
   entries are rejected. Alternatively, select an existing local SIP account as
   the authenticated incoming account; this uses SIP Digest instead of an IP
   allowlist. The list is required only for a static trunk without that binding.
3. Configure the other system to send inbound calls to HA's reachable SIP address
   and listening port. Without REGISTER, HA does not publish this destination to it.
4. Select the incoming destination or routing automation as usual.

For example, a local gateway at `192.168.1.50:5060` can be both the outbound server
and the allowed incoming address `192.168.1.50`. A provider with several signaling
servers needs each permitted source address or network listed separately.

Username and password are optional in static mode. Keep credentials if the peer
challenges outbound INVITEs; disabling REGISTER does not disable SIP digest support.
The username supplies the outbound SIP identity when the caller policy is
`trunk` and no separate trunk caller number is configured. Other policies keep
the original caller or select the local account's public outgoing number.

HA sends no REGISTER, registration refresh or unregister in this mode. In the
trunk form's **Advanced** section, **Connection check interval** configures
periodic signaling checks, initially every 30 seconds. A positive interval
keeps the outgoing line unavailable until that peer returns a successful
`2xx` OPTIONS response. A later failure or timeout makes it unavailable again.
The interval accepts whole seconds from `0` through `86400`.

Set the interval to `0` to disable periodic probes. This leaves the configured
static route available for outgoing attempts without claiming that the remote
peer was reached. It does not disable the trunk. Disabling the trunk itself
removes its usable line and incoming trust, independently of this setting.
Even a successful OPTIONS response establishes signaling reachability, not an
answered call or working RTP audio/video. Calls still report their own failures.

Incoming source authorization is independent of outgoing probe health. The
configured IP allowlist or authenticated account still governs incoming calls;
an OPTIONS result does not grant incoming access. The allowed IP list applies
to SIP signaling, not the RTP media addresses negotiated in SDP.

Calls from a matching source use the existing trunk routing rules. Other sources
do not acquire trunk privileges; registered phones and ESP endpoints keep their
existing call paths. Local phonebook destinations, DTMF and automation routing
continue to use the shared call implementation. Static trunks using the same
transport must have non-overlapping incoming source networks, so a request
cannot accidentally be attributed to two lines.

Registered trunks carry a unique `line` parameter in their Contact URI, as used
by PJSIP, to distinguish incoming calls when a provider preserves that Contact.
The source still has to pass its trust checks. If a request matches multiple
lines and cannot be identified unambiguously, it is rejected. Registration flow
identity, incoming line identity and the selected outgoing line remain separate.

### Registered trunk

The REGISTER Request-URI identifies the registrar domain, for example
`sip:example.invalid`. The account address of record remains in `To` and
`From`, for example `sip:alice@example.invalid`. Keeping the username out of
the Request-URI is required by FRITZBox and remains valid for ordinary SIP
registrars. Digest authentication still uses the configured auth username and
realm.

REGISTER runs as a background SIP client transaction. Home Assistant setup
does not block while an unreachable registrar consumes the RFC non-INVITE
deadline. UDP retransmissions retain the same transaction identity, while an
authenticated retry after `401` or `407` uses a new CSeq and Via branch.

## Outbound routing

Local targets still resolve through the phonebook first.

- `sip:name@host:port` routes direct.
- A known phonebook name routes direct or via HA according to the roster.
- A logical name can be bridged by HA.
- A contact `number` or unresolved external-looking number can route through
  the available trunk. Local/internal digits should be modeled as
  `extension`.

In registration mode, the trunk must be registered before routing unresolved
outbound targets. Static mode needs no registration; the selected line must
pass its configured OPTIONS check, or have periodic probes explicitly disabled.
There is no proprietary intercom compatibility route.

## Inbound routing

Provider inbound calls arrive at HA's SIP endpoint and use the shared phonebook
as their default dial plan. **Incoming call destination** accepts a phonebook name,
extension, group, registered SIP phone, Assist extension, SIP URI or routable
number. Select the actual SIP account by its displayed name.

Incoming calls use the existing DID and called-address matching rules, then
resolve the configured inbound destination when no called destination matches.
The destination can be a SIP account, group, queue, Assist destination or
Automation contact. Applicable routing automations can override the selected
route through the normal bounded decision window. Unknown-destination and
unavailable-target policies still apply; a blank configured destination is not
replaced with an invented phone or menu.

HA does not answer every incoming trunk call to collect an extension. For a
spoken menu, create an Automation contact named `Welcome`, select it as this
trunk's incoming destination, and add the [complete keypad-menu automation](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu).
Its greeting answers that call, its input action collects the extension, and
its forward action chooses the destination. Ordinary direct calls have no
menu or digit-collection delay.

The trunk and its Automation contact are separate native HA service devices.
Choose the destination in the trunk form, then handle that contact's call in
an automation if needed. Connection, incoming-number and media settings have
their own collapsed sections. Call-handling actions put manual call selection
under **Specific call**; a native VoIP trigger supplies its call automatically.

Routing events distinguish the incoming number identities from the current
destination. `caller_number` retains the incoming SIP From user.
`called_number_raw` retains the called number extracted from the trunk's
configured identity source, before prefix replacement. `called_number` retains
that incoming number after the configured prefix rule. Forwarding preserves
these fields. `callee` and `dialed_target` can follow the current routing
destination, while `connected_party` describes the connected peer in that
observation. Use the incoming number fields when a later action needs the
original caller or called number.

In native automation filters, **Called telephone number** matches
`called_number`; **Destination extension** also accepts the preserved original
called address, in addition to the configured destination extension. Use the
number filter when matching a rewritten DID.

### Route a GNR range with an HA template

An HA automation can route an incoming range such as `055xxx` to the existing
internal extension `xxx`. Use the native destination-requested trigger and a
template in the existing **Forward call** action. The matching extensions must
already exist in the phonebook.

```yaml
alias: GNR 055xxx to xxx
mode: parallel
triggers:
  - trigger: voip_stack.route_requested
    options:
      ingress: trunk
conditions:
  - condition: template
    value_template: "{{ (trigger.call.called_number_raw | default('', true)) is match('^055[0-9]{3}$') }}"
actions:
  - action: voip_stack.forward
    data:
      destination: "{{ trigger.call.called_number_raw[3:] }}"
```

The condition accepts only `055` followed by three digits. The destination
template removes those first three characters: `055123` routes to `123`, and
`055007` routes to `007`. Keep the result as text; an integer conversion would
discard leading zeros. Using `called_number_raw` also avoids applying the
prefix removal twice when the trunk already has a DID prefix rule.

The native trigger supplies the call context automatically. This action chooses
the initial destination before it rings; it does not change `caller_number`,
`called_number` or `called_number_raw`. A later forward can choose another
destination while those incoming identities remain available. No separate
number-stripping service is needed.

An explicit menu accepts negotiated RTP `telephone-event` and compatible SIP
INFO digits through the call's existing DTMF owner. Acoustic in-band tones are
not decoded. The [menu recipe](AUTOMATION_DIALPLAN.md#build-a-small-keypad-menu)
sets its own total wait and time between digits, with no end key required.
An end key is optional. These belong to the Automation input action; ordinary
incoming trunk calls have no keypad wait.

## Experimental automation override

For a new rule, use the native **VoIP call destination requested** trigger. A matching
native trigger opens the bounded decision window automatically; its
**Select inbound call destination** action uses that execution's call.

**Let automations route incoming calls**, in the trunk's **Incoming calls** section,
is the separate opt-in for legacy Event Entity rules and is disabled by default. Both use the same bounded
`route_requested` decision point:

The decision point precedes the configured destination when the applicable
routing policy admits an override. Collecting digits is an explicit Automation
contact action after routing, not a second trunk ingress mode.

If no matching automation acts within 1.5 seconds, the original phonebook route
continues under the fallback policy. A bound peer configured to reject unknown
targets instead returns 504 when an active matching decision window expires
unanswered. This makes time, presence and other HA state useful for contextual
routing without replacing the normal dial plan. See
[Automation Dial Plan](AUTOMATION_DIALPLAN.md) for native UI-compatible
examples.

The release removes the retired trunk menu settings while preserving the named
trunk, credentials, configured inbound destination and unrelated policies. A
previously enabled menu raises a Home Assistant Repair explaining how to
create the explicit `Welcome` automation. Migration does not create an
automation or a contact on your behalf. See the [migration notes](BREAKING_CHANGES.md#retired-trunk-extension-menu).

## Media

The provider leg and local leg are separate SIP dialogs. HA bridges RTP between
them with the same relay/resampler used for local HA bridge calls. ESP firmware
uses PCM or compile-time Opus according to its profile. HA trunk and browser client
legs may accept common SIP codecs such as Opus, G.722, PCMA or PCMU, then convert
toward the negotiated ESP format when the route requires it. Unsupported media
is rejected with standard SIP errors.

RTP packet duration is treated as a negotiated target, not an assumption about
every received datagram. When the codec, sample rate, channel count and PCM
layout already match, shorter aligned packets are accumulated and emitted at
the destination frame size. This supports peers that advertise 16 or 20 ms but
send 10 ms PCMA/PCMU packets without hiding malformed or unaligned payloads.

## Observability

Start with each named trunk's readiness entity. For detailed diagnostics,
the SIP account debug snapshot exposes `sip_trunks`, keyed by line identity,
and the legacy `sip_trunk` snapshot for the default line. These details are not
populated in the ordinary non-debug snapshot. Fields within each line include:

- `sip_trunk.trunk_enabled`
- `sip_trunk.trunk_registered`
- `sip_trunk.trunk_status_code`
- `sip_trunk.trunk_status_reason`
- `sip_trunk.trunk_last_sip_event`
- `sip_trunk.trunk_transport`
- `sip_trunk.trunk_server`

For another line, inspect these same fields under its `sip_trunks` entry rather
than assuming the default line's status applies to all providers.

INFO logs describe normal call progress. DEBUG logs should be used when tracing
REGISTER, INVITE, Automation menu input and RTP relay behavior.

<a id="outgoing-media-through-nat"></a>

### Incoming and outgoing media through NAT

With [IPv6 enabled for SIP](ACCOUNTS_AND_CLIENTS.md#ipv6-for-sip-phones),
a provider hostname may resolve to both IPv4 and IPv6 destinations. The
signaling and media addresses follow the selected family. Automatic media
discovery uses STUN for IPv4 and direct routing for IPv6.

The line's media setting applies when you place a call, answer an incoming
call and renegotiate media during the call. SIP registration and voice use
different ports, so the public port learned during registration only tells
the provider where to send SIP messages.

- **Automatic** uses the STUN servers configured in Home Assistant to check
  the public address and port of each media socket for a public IPv4 peer.
  A private destination on your LAN or VPN needs no STUN server.
  If STUN times out on one port of an RTP/RTCP pair, the PBX uses the
  address it learned on the other port. If neither query succeeds, it
  tries the public IPv4 address from the line's active UDP registration.
  It keeps each verified port and uses the local port for each missing
  mapping. A warning identifies the affected sockets. Without a public
  address for RTP, the PBX cannot set up that stream.
- **Manual** uses **Manual audio and video address** for the public IPv4 or
  IPv6 address and keeps the local RTP and RTCP port numbers. Forward those
  ports unchanged and update the setting if your public address changes.
- **Direct** advertises the local address. Use it when the provider can
  reach the PBX directly, for example on a routed LAN or VPN.

The fallback can keep calls working during a STUN outage if your router
preserves the media ports. If the router translates those ports or SIP and
media use different public addresses, check audio in both directions and
restore STUN connectivity or set a reachable manual media address.

**Check a mobile diversion behind NAT**

Call a direct number from outside while its extension is offline and
**When unavailable** points to a mobile. Answer on the mobile and speak
in both directions. Also try hold, resume and hangup. A successful call to
voicemail alone can hide a problem because the greeting sends audio first.

When the PBX connects two SIP calls, each quiet trunk behind NAT starts
the path to its provider with silence in the agreed codec. The audio
engine uses the same UDP port, sequence and clock as the voice. If the
first packet gets lost, it tries again after one audio frame. It stops
sending startup silence as soon as traffic flows on that leg.

At hangup, an INFO message identifies the local UDP port if the PBX sent
media on a two-way trunk and received no RTP at all. Compare the public
address and port in the SDP with the source of outgoing RTP at the router.
A router may assign a different port for the provider than for STUN, even when both
use the same local socket. In that case use a consistent mapping for the
PBX media range on the public IP used for RTP. The SIP registration can
use a different address. VoIP Stack never changes router rules.

Why this matters for video: some cameras send their H.264 decoding parameters
only at call startup. A PBX that first sends video to an unreachable private
address and then learns the public address from RTP may lose those parameters.
Audio can work while the video remains undecodable. Advertising the correct
media destination avoids relying on that late address correction.

For audio/video negotiation and re-INVITE propagation through a FreeSWITCH-based
PBX, see [FreeSWITCH and FusionPBX interoperability](FREESWITCH.md).
