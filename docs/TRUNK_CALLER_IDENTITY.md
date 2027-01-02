# Caller identity and calls between PBX systems

VoIP Stack keeps the SIP caller, the credentials used to authenticate a trunk,
the dialog's Contact and the called destination separate. A trunk can therefore
authenticate as `link-a` while carrying a call from extension `101` to `202`.
No private SIP header or separate Home Assistant signaling channel is involved.

## Choose the caller presented by a trunk

Edit the named SIP trunk and select **Outgoing caller identity**. The available
policies are:

| Policy | Local SIP account | Caller already admitted through an incoming trunk |
| --- | --- | --- |
| `trunk` | Use the configured trunk caller number and name. If the number is empty, use the trunk username. | Use the same trunk identity. |
| `direct` | Use the account's outgoing caller number when this trunk's number plan contains it. Otherwise use the configured trunk identity. | Use the same trunk identity. |
| `caller` | Use the account's optional outgoing caller number and name; otherwise use its SIP username and calling name. | Preserve the original From URI and calling name. |
| `account` | Use the account's SIP username, even when the account has a public outgoing number. | Preserve the original From URI and calling name. |

Existing trunks keep `trunk` until an administrator explicitly changes the
policy. This preserves the identity they presented before this option existed.
New trunk forms also show that choice explicitly. Use `caller` for an outside
line that accepts any caller number, `direct` for a line with
[direct numbers](#show-each-persons-direct-number), or `account` for a private
extension plan shared by two PBXs.

A legacy static trunk with neither a caller number nor a trunk username keeps
the supplied caller as its last compatibility fallback. Configure a trunk
caller number when this otherwise anonymous static line must present a fixed
generic identity.

For example, account `101` can have public outgoing number `+39061234101`, while
the outside trunk has generic caller number `+3906123400`:

| Selection on the outgoing trunk | From user |
| --- | --- |
| Caller identity (`caller`) | `+39061234101` |
| SIP account (`account`) | `101` |
| Trunk identity (`trunk`) | `+3906123400` |

The account's username, device identity, entity IDs and saved automation targets
do not change when its public caller number changes. Digest still uses the
trunk's configured authentication username and password. Contact remains a
reachable address of the owning HA dialog. Request-URI still identifies the
called destination. An incoming peer account authenticates the other PBX; it
does not replace that PBX's individual callers in the phone registry.

The common caller resolver is used by SIP phone calls, the dashboard phone,
Automation contacts, forwarding and explicit trunk selection. Media continues
through the existing SIP/SDP/RTP owners and negotiation engine.

A forced identity also stays with an established outgoing leg if a transfer
retains that leg. Connected-party updates cannot replace its From with a local
extension; its subsequent BYE uses the same forced presentation. The other
policies retain ordinary negotiated connected-identity updates.

## Show each person's direct number

A line with a block of direct numbers can show each person's own number on
outgoing calls. Accounts without one show the line's main number.

1. In the trunk, add the [direct dial number block](INBOUND_NUMBERS.md), for
   example prefix `0612345`, two digits, extensions starting with `1`.
2. In the same trunk, set **Outgoing caller identity** to **Direct number of each
   account, otherwise the trunk**.
3. In the account, enter its **Outgoing caller number**, for example `061234501`.
   Write it as the provider expects it. Some providers accept only the national
   form and replace a number with `+39` by the main number.

Only a number inside the trunk's own plan is shown. A caller from outside whose
call is forwarded out again also shows the main number.

### Choose when to show it

If this trunk is the default line, or the **Outgoing SIP trunk** of the account,
every normal call shows the direct number. There is nothing to press.

If another trunk is the default, switch whenever you need it:

| Where | What to do |
| --- | --- |
| Desk phone | Add a key with the function **Use direct number**. Press it to turn the direct number on, press it again to turn it off. The lamp is lit while it is on. |
| Any other SIP phone | Call `directnumber`, or save it as a contact. The call answers and ends at once. |
| Home Assistant | Use the switch **Use direct number** on the account's device, also from an automation. |
| Card, one call only | Open **Advanced** under **Call**, choose the line and leave **Use my direct number** selected. The next call is normal again. |

<img src="images/call-advanced-direct-number.png" alt="Card keypad with Advanced open: outgoing line Direct numbers and Use my direct number selected" width="360">

The key, the address and the switch change the account's **Outgoing SIP trunk**,
so all its phones follow. Calls already in progress do not change. They are
unavailable when the account has no direct number on another line.

## What this option does not imply

A network operator decides which caller numbers it accepts and may reject or
replace a number outside the customer's assigned range. Setting an account's
public caller number does not grant the operator's permission to use it.

This feature controls the SIP **From** identity. It does not add or trust
`P-Asserted-Identity`, `P-Preferred-Identity` or `Remote-Party-ID`. A provider
that requires a fixed From account with the original caller carried separately
in P-Asserted-Identity needs that separate interoperability feature; do not
interpret `trunk` as enabling it. Incoming caller identity is admitted through
the configured SIP trust policy, not arbitrary asserted headers.

PBXs use different names for these choices. FreePBX's **Force Trunk CID**
corresponds to forcing the generic identity, while FreeSWITCH's
`caller-id-in-from=true` selects the opposite behavior. Yeastar's DOD maps a
public outgoing number to an extension. Asterisk separates `outbound_auth`,
`from_user`, `callerid` and `send_pai`. These names are not interchangeable.
In particular, 3CX's `EnforcedOutboundCallerId` is not simply a synonym for
forcing a generic trunk number: its documented purpose includes bypassing
anonymous-call suppression when resolving the outbound caller ID.

## Connect two Home Assistant instances directly

Example extension plan:

- Main home: local extensions `100` to `199`, including `101`.
- Sea home: local extensions `200` to `299`, including `202`.

Create ordinary SIP accounts on the receiving instances and bind them to the
existing named trunks. The crossed layout is:

| Setting | Main home | Sea home |
| --- | --- | --- |
| Local SIP account for the remote PBX | `link-b` | `link-a` |
| Outgoing trunk server | Sea home's reachable SIP address | Main home's reachable SIP address |
| Outgoing trunk username / auth username | `link-a` | `link-b` |
| Outgoing trunk password | Password of Sea home's `link-a` | Password of Main home's `link-b` |
| **Incoming calls > Incoming peer SIP account** | Main home's `link-b` | Sea home's `link-a` |
| Outgoing caller identity | `account` | `account` |
| Incoming default destination | Empty | Empty |

Each enabled incoming binding belongs to one enabled trunk. A disabled
replacement can retain the setting without taking over the active binding.
The selected local account must exist and be enabled. Ordinary phones keep
their normal rule that the authenticated account and From user agree; only
the explicitly bound peer can authenticate on behalf of different callers.

REGISTER is optional for a static, routed deployment. With a bound incoming
account, a static trunk authenticates the incoming INVITE with SIP Digest and
does not require an incoming source-IP allowlist. Turning off REGISTER does
not turn off outbound INVITE authentication. Both UDP and TCP are supported.
When REGISTER is enabled, the registered flow and the listener that actually
owns an incoming dialog keep their respective Contacts; an incoming peer call
on the main listener must not acquire a different trunk socket's GRUU.

Use a routed private network or VPN with reachable signaling and negotiated
media addresses. This does not add an Internet traversal service, SRTP or a
proprietary HA tunnel. Existing SIP/SDP advertised-address settings still apply.

### Route extension ranges with native HA automations

On Main home, use the native **VoIP call destination requested** trigger for
extension destinations `200` through `299`. Then add the action **VoIP Stack:
Advanced: Apply route decision** and select the Sea home trunk in **Outgoing SIP
trunk**. The YAML equivalent is:

```yaml
alias: Route sea home extensions
triggers:
  - trigger: voip_stack.route_requested
    options:
      ingress: extension
      destination: "200"
      destination_match: range
      destination_range_end: "299"
actions:
  - action: voip_stack.route
    data:
      action: forward
      destination: "{{ trigger.call.dialed_target }}"
      trunk_id: REPLACE_WITH_SEA_HOME_TRUNK_DEVICE_ID
mode: parallel
```

Choose the real trunk with the action editor's device selector. The placeholder
above is not a new configuration key or a literal trunk name. On Sea home,
use range `100` through `199` and select the Main home trunk. The incoming trunk
uses direct routing and resolves the requested local account normally.

The route may optionally supply `ringing_timeout`; omitting it inherits the
account or integration setting, while explicit `0` means unlimited. The global
value is initially stored as `120` seconds by setup or migration. Existing
explicit group, queue and parking settings retain their values.

No second prefix routing table is introduced. These native automations are
the range-routing rules, and disabling one disables that rule. For an extension
plan that must never fall through to a provider, leave the default outgoing
trunk unset and select trunks explicitly in the relevant automations. A
trunk's native configuration exposes **Default outgoing connection**,
including for a sole trunk; uncheck the currently selected line. The existing
missing-default warning is still shown, but does not block explicit named
routes or select another line automatically. A
disabled automation does not reserve its former range. Incoming calls follow
ordinary routing on every trunk. The initial incoming destination is the SIP
account created with the Home Assistant instance name, so a one-phone setup
can receive calls without additional rules. Select another incoming destination
or clear it when native routing rules should decide instead. An explicit empty
value stays empty when the trunk is saved or reconfigured.

A routing action selects the actual destination, including a complete SIP URI
that is not in the local directory. Its result is returned to the caller: a
missing route, an unavailable account, a busy phone and a peer rejection retain
their respective SIP statuses and reason phrases. A failed selected route does
not silently retry the initial Home Assistant account. Only a configured
alternative may redirect the call. An unanswered automation decision keeps the
ordinary route's result; it does not introduce a separate blanket 504 policy.

### Put another PBX between the two instances

The same identities and routing rules work through a conventional SIP PBX:
HA A sends range `2xx` to that PBX, which routes it to HA B; the reverse route
handles `1xx`. Configure each receiving HA's local peer account on the upstream
PBX's outgoing leg, and bind that account to the appropriate HA trunk.

On each intermediate leg, choose whether that PBX preserves the caller or
replaces it with a generic identity. Once an intermediate PBX replaces From,
VoIP Stack cannot reconstruct the original caller from the new From alone.
Preserve From on the intermediate PBX when extension identity must survive.
The PBX's outgoing Digest credentials may still differ from that From user.

The qualification suite includes two independent HA cores with production SIP
endpoints, direct crossed trunks with and without REGISTER, and two HA cores
connected through Asterisk. It checks both directions, UDP/TCP, preserved and
replaced callers, negotiated G.711, bidirectional RTP, BYE and owner cleanup.
It is not a claim that every provider's identity policy has been tested.

## Standards and vendor references

- [RFC 3261](https://www.rfc-editor.org/rfc/rfc3261.html), especially section 22.1: authentication and the identity a gateway represents are separate concerns.
- [RFC 3325](https://www.rfc-editor.org/rfc/rfc3325.html) and [RFC 5876](https://www.rfc-editor.org/rfc/rfc5876.html): asserted identity belongs to a defined trust model.
- [FreePBX trunk options](https://sangomakb.atlassian.net/wiki/spaces/PG/pages/25690439): Allow Any CID, Block Foreign CIDs and Force Trunk CID.
- [Yeastar SIP trunk settings](https://help.yeastar.com/en/p-series-appliance-edition/administrator-guide/sip-trunk-settings.html): From fields, authentication and outgoing number choices.
- [3CX outbound calls](https://www.3cx.com/docs/sip-trunk-outbound-calls/): outbound caller ID precedence and the EnforcedOutboundCallerId source.
- [FreeSWITCH gateways](https://developer.signalwire.com/freeswitch/users-and-endpoints/gateways/): caller-id-in-from and gateway credentials.
- [Asterisk PJSIP endpoint options](https://docs.asterisk.org/Asterisk_20_Documentation/API_Documentation/Module_Configuration/res_pjsip/): from_user, outbound_auth and identity headers.
