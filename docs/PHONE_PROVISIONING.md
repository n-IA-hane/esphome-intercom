# Managed SIP phones

VoIP Stack can keep an inventory of physical SIP phones and generate their
configuration from an optional, separately distributed profile catalog.
ESPHome provisioning remains independent and does not require this feature.

## Choose discovery and provisioning separately

Open **Settings > Devices & services > VoIP Stack > Reconfigure > Phone discovery and provisioning**.
Discovery listens for SIP PnP announcements by default and offers each new
phone in Home Assistant. It needs no profile catalog. To hide these suggestions,
turn off phone discovery. You can still manage an adopted phone manually.

Provisioning is off by default. Enabling provisioning downloads the catalog index from
[`voip-stack-phone-profiles`](https://github.com/n-IA-hane/voip-stack-phone-profiles).
A model bundle is downloaded only when that model is selected. Each phone keeps
an immutable catalog commit, with schema and SHA256 checks. Editing an existing
phone keeps its selected profile. To update it, open **Phone settings and
model** and select **Update setup instructions for this phone model**.

While the feature is off, ordinary account edits do not construct a catalog or
download model assets. Existing physical associations can be preserved without
enabling provisioning; changing those associations requires enabling it first.

Disabling provisioning stops configuration updates, releases generated files
and removes downloaded catalog assets. The discovery setting controls whether
new phones appear in the Discovered list. It preserves phone inventory,
line associations and ordinary SIP operation. The integration distribution
contains no imported template archive.

### Additional profiles from an installed integration

An optional local integration can add models to the same **Phone settings and
model** picker. Enable phone provisioning as usual. The public catalog keeps
its default source and takes precedence when a model ID already exists.
Local models keep their provider and exact catalog revision. To adopt a newer
revision, select **Update setup instructions for this phone model**. Removing
the provider withdraws its prepared files while keeping the SIP accounts,
line assignments and other phones. Reinstall the provider before changing
those assignments. Existing settings on a handset survive removal.

Some phones have different kinds of programmable keys. If a local profile
names every position, choose the actual button in the editor. A profile can
refuse to clear a particular position if its reset command is unknown.
Ordinary profiles retain their existing key order and controls.

For integration authors, register a local data loader from `async_setup_entry`
and pass the returned callback to `entry.async_on_unload`:

```python
from custom_components.voip_stack.ha.runtime.phone_profiles import async_register_phone_profiles

entry.async_on_unload(async_register_phone_profiles(hass, DOMAIN, load_profiles))
```

The synchronous loader runs in the executor on first use. It returns a
version-1 catalog manifest and a mapping from each declared bundle path to
its ZIP bytes. Include `NOTICE` and `LICENSE` in every local bundle, plus
`profile.json` and the Jinja templates. Model ID, vendor, model, capabilities,
outputs, SHA256 and size must match. Use original or appropriately licensed
material. The public bundles keep their existing license checks. The loader
receives no SIP account or handset credentials. Only the existing restricted
renderer receives the configured line data. Install local integrations only
from a trusted source.

An integration may supply non-secret `options` for its templates as
`profile_options` and per-model `presentation` flags for SIP dialog indicators.
`explicit_idle` sends a terminated dialog with an empty remote party on idle.
`login_available` lights the login key only while a queue member is available.
`hold_as_busy` keeps a monitored line busy while it is on hold. Use this
for handsets that cannot display the optional SIP rendering parameter.
These flags apply only to the matching registered handset. They leave call
state, queue membership and the other clients on the account unchanged.

For managed handsets that read the connected name from a response header,
`connected_pai` adds P-Asserted-Identity on eligible calls from a verified
registration. A direct trunk call needs one visible directory match. For an
internal call the requested account must be the current visible party. A
different registration on the same account keeps its own capabilities.
The directory name stays on the calling side.

The public profile for the Fanvil X3U Pro also requests this header. For an
already provisioned phone, update its pinned profile in VoIP Stack to get
the new setting. The PBX sends the name during ringing or early media and
again at answer. The phone's local directory and caller ID priority can
affect what appears on its display.

Some handsets read the caller's picture from a header of their own instead of
`Call-Info`. The profile can name it with `picture_header:<Header-Name>`, at
most one per model. The PBX then sends a bare link to a 96 pixel PNG, no longer
than 127 characters. Check the name and picture together, both on an incoming
INVITE with From alone and on responses to an outgoing call. A handset set to
read only asserted names may display an unknown caller when an INVITE
identifies the caller in From.

## Physical phone, line and extension

Choose **Add physical phone**, or **Configure** on its native HA discovery card.
The adoption form asks for its name, MAC, model profile and an optional first SIP
account. Discovery fills the known identity fields. Leave the account empty to
adopt an unassigned phone, then configure its lines and keys later.

The collapsed **Administration and preferences** section contains the fixed
hostname or IP address, the login of the phone's own web interface, the area,
**Follow Home Assistant language** and **Enabled**. A Home Assistant person belongs
to the SIP account or the contact, not to the handset.
If the profile cannot represent the HA language, select a supported override.

A physical phone and a SIP account have separate native HA devices. The account
owns the extension, credentials, DND, routing, queues and calls. The physical
device owns its model, managed line positions and programmable keys. Its lines
refer to accounts; an account may also be used by another handset or an HA card.
These clients share the account's call and busy state.

The account editor's **Physical phones** list shows each handset and its line
by name. That list and the physical phone's line editor change the same saved
association. The native integration labels account and physical-phone
configurations separately, even when their chosen names match.

On the integration page, the upper row is labelled as configuration and its
gear opens the corresponding editor. The device row underneath opens its state
and controls. These are two views of the same configured item; custom names are
preserved. The central VoIP Stack device is identified as the PBX.

To assign an existing handset, edit the [SIP account](ACCOUNTS_AND_CLIENTS.md)
and choose the phone and line under **Physical phones**, for example
**Desk phone (1)**. The list shows positions supported by the phone's profile
and excludes lines assigned to another account.

Removing the last line keeps the phone and its private URL. VoIP Stack
withdraws the previous configuration, removes the user's SIP and LDAP
credentials from the new file and disables the released line. The account
remains available to other phones. Profiles must support clearing the affected
settings before you can save the change.

For a regular profile, reassign or remove the keys that use the line first.
A managed single-line phone with standby registration clears those keys when
you detach the account. This also applies if you later assign the same user.
When switching users directly, remove or reassign the previous user's keys
before saving.

To edit assignments from the handset's configuration, choose **Lines,
favorites and keys**. Edit **SIP lines** to assign an account or unlink it.
You can also create a SIP account here.
It stays a draft until you confirm the assignment. Cancelling discards the
draft. Managed line transports match the PBX UDP/TCP listeners. Removing a
physical phone preserves its shared accounts.

<table>
  <tr>
    <td><img src="images/physical-phone-properties.png" width="340" alt="Native physical-phone properties with a named model profile"/></td>
    <td><img src="images/physical-phone-lines-keys.png" width="340" alt="A phone with its own keys: a busy lamp for Office and speed dial for Plumber and Gate"/></td>
  </tr>
</table>

_Actual Home Assistant forms with demonstration data. The line summary shows
the selected account. Renaming the account does not create another one or
change the assignment._

**Follow Home Assistant language** uses the instance language. Otherwise select
one of the model profile's supported languages. Profiles without a verified
language parameter leave that setting untouched. An unsupported instance locale
does not block unrelated line/key updates; an already supported language is kept
when available.

Profiles with a verified `time_zones` mapping also inherit the instance's IANA
time zone when generating their configuration. The X3U Pro mapping supports
`Europe/Rome`, `UTC` and `Etc/UTC`. Rome uses the standard UTC+1 base with the
phone's automatic daylight-saving mode for Italy, rather than fixing today's
summer or winter offset. Language and time-zone changes schedule preparation
through the existing HA configuration events. Delivery and application follow
the rules below; changing an HA setting does not itself prove that the phone
adopted it. Unsupported zones or profiles leave the
phone's clock configuration untouched. NTP servers, synchronization settings and
date/time display formats remain independently configured on the phone.

## Keys and directory

The native key editor provides functions supported by the selected profile:
line, speed dial, internal BLF, queue login/logout, queue pause, parking and
[direct number](TRUNK_CALLER_IDENTITY.md#show-each-persons-direct-number).
Key destinations use stable endpoint, queue or directory-contact references.
External contacts are available for speed dial, not BLF. Their keys follow the
contact's canonical directory route after renaming or changing its number,
without copying another address book into the phone configuration. A contact
with a SIP destination keeps that same routing priority. Free dial numbers
remain available. Leave the key label empty to use the destination name. On a
phone that shows the favorites of its account, the form fills in that name for
you to read. HA shortens this display text to fit the selected key's UTF-8
byte limit. Editing the destination name updates its automatic label. A custom
label or a dial target that exceeds the profile limit is rejected.

### Parking monitor and action

Choose the function and target independently in the physical phone's key editor:

| Function | Example target with default PBX settings | Purpose |
| --- | --- | --- |
| **Monitor/retrieve parking** (`park`) | `701` | Monitor an existing parking slot and call that slot to retrieve its conversation. |
| **Park current call** (`park_call`) | `park` | Ask the phone to park its established conversation. The configured parking number, `700` by default, also works. |

If parking numbers were changed, use those configured values. A key target is
never automatically rewritten between an access number and a slot. A monitor
key is not an instruction to transfer the current conversation. Existing saved
`park` keys retain their original monitor/retrieve semantics.

For Fanvil source profiles, both are Memory Key Type1 on the selected line, but
their configuration values differ: `701@1/bc` is BLF New Call for the slot on
line1; `park@1/c` is the explicit Call Park action. These are generated profile
values, not new SIP URIs to type into an automation. Other models expose the
action only when their profile declares it. Model/firmware keypress behavior
requires separate physical qualification.

To move a handset conversation to its associated HA card, park it and dial the
reported slot from that card using the same account. See
[parking and pickup](USER_GUIDE.md#parking-and-picking-up-calls).

<a id="follow-an-accounts-quick-contacts"></a>

### Follow an account's favorites

Reception has Office, Laptop and Sales in its favorites. Its desk phone can
show them on its keys in the same order. Move Sales to the top of the account's
list and it moves to the first key.

1. Open the phone in VoIP Stack and choose **Lines, favorites and keys**.
2. Turn on **Use the account's favorites**. If the phone has several lines,
   choose the account in **Account for favorites and phonebook**.
3. The first time, check the positions that will change and confirm. VoIP
   Stack cannot see the keys you programmed on the handset. It may overwrite
   them in those positions. Later changes to the favorites don't ask again.

<img src="images/phone-keys-favorites.png" width="390" alt="Use the account's favorites is on. The keys list Workshop, Office, Laptop, Kitchen, Sales, On call and Jordan Lee with their numbers, then Plumber, marked This phone only, and Courier.">

A phone shows an extension on a busy lamp (BLF) key where the model supports
it. Outside numbers get speed dial. If the account has more favorites than the
phone has keys, the first ones win and the page names the others. Page controls
are skipped. With seven available positions per page the eighth favorite starts
page two.

You can turn this on while adding a phone. If Alex and Sam share one desk phone,
choose which account supplies the keys. Picking a different outgoing line on the
handset leaves them in place. Moving the account to another line slot keeps it
selected. On a phone with an LDAP phonebook, the account also decides which
contacts you can browse.

### Change the keys of one phone

Suppose Reception never calls Sales from the desk phone and wants a key for the
gate. Use the bin beside Sales, then **Add** a key named Gate with its number.
Everything you do in this list stays on this phone. Reception's favorites on
the card, on ESP phones and on other desk phones do not change.

| In the list | On this phone |
| --- | --- |
| Drag a favorite | It stays on that key, whatever the account's order |
| Remove a favorite | It leaves this phone. The next ones move up |
| Add a key | It goes after the last one, marked **This phone only** |
| Change a favorite with the pencil | It keeps your name, destination or function |

The favorites you don't touch keep following the account. Your own keys keep
their place. On a full phone they take the place of the last favorites. Leave
**Function** empty for a busy lamp on a phone and speed dial on everything
else. Queue login, pause and parking are always keys of this phone.

<p>
  <img src="images/phone-keys-add.png" width="340" alt="Adding a key named Gate with its number. Function is empty. A note says that the key stays on this phone.">
  <img src="images/phone-keys-own.png" width="340" alt="Sales is listed under Favorites removed from this phone, with a switch to restore the account's favorites. Plumber and Gate are marked This phone only.">
</p>

**Restore the account's favorites** appears after you remove or move one. It
brings back every favorite in the account's order and keeps the keys you added.
Turn off **Use the account's favorites** to go back to manual keys. The keys
that show favorites are cleared and your own stay.

Saving queues the latest configuration for each linked phone. A phone without
automatic refresh needs to fetch it through provisioning. A disconnected phone
can keep an earlier layout until it downloads the update.

A model that can write keys but cannot safely clear them one by one offers
**Copy the account's favorites once** instead. Later changes, including hiding
a number, do not remove a copy from that phone. Remove it by hand.

Local profile providers can declare `sparse_keys: true` together with
`clear_keys: true` only if their template updates exclusively the requested
positions, including when retiring a key. Mark a slot `clearable: false`
when its reset command is unavailable.

### Voicemail on a provisioned line

Profiles with per-line message waiting support receive `mailbox`, the PBX's
own-mailbox address, for enabled mailboxes. The handset shows this name when
it calls and keeps working if you change the keypad codes. Select the line on the phone and use its message
key to listen. A waiting-message count does not provide transcripts or a list
of recordings. No mailbox PIN is sent to the phone.

### Managed positions and queue keys

On a phone that does not follow an account's favorites, open **Lines,
favorites and keys** and drag an existing programmable key to change
which assignment occupies each selected position. For example, if positions
2 and 7 are managed, moving the second row above the first swaps the two
assignments. Positions 3 through 6 stay untouched. Each key keeps its label,
function, target and associated SIP line.

VoIP Stack assigns positions to new keys automatically. Drag the rows to
change the order. Positions outside the managed set stay untouched.

With one configured SIP line, a key uses it automatically. When the phone has
several lines, choose the account by name. A speed-dial key can call any enabled
destination in the PBX directory: phones, contacts, ring groups, queues,
conferences, paging, Assist or automations. Ordinary BLF monitors phone status;
queue-agent controls and parking use their dedicated key functions.

**Update setup instructions for this phone model** loads a newer verified
profile for the selected model. This controls the lines, keys, functions and
configuration-delivery methods VoIP Stack can use. It does not install telephone
firmware. The existing configuration is validated before a profile is replaced.

Removing a managed key means clearing it on the phone, not just omitting it
from the next file. Successfully prepared configurations claim only their
declared key/line positions. Those positions are recorded persistently before
files become available. A removed position stays managed and empty until it is
assigned again through HA. Positions never managed by this integration are
omitted and preserved. Managed line retirement waits for calls on the former
binding as well as calls on the current bindings.

Clearing requires the selected profile's explicit `clear_keys` or
`disable_lines` capability. If absent, the editor refuses the removal before
saving; update the profile when a supported revision becomes available. No
global overwrite or reset is used. During upgrade, existing declared positions
form the initial managed set; previously deleted positions cannot be inferred.
Replacing a physical MAC requires a separate adoption, and changing profiles
cannot silently discard positions already managed. Removing the entire physical
inventory device stops management; it does not reset that phone or delete its
logical SIP accounts.

Queue keys require that their selected line is already a queue member. Logging
out preserves membership. For queue login BLF, idle/green means logged in,
including a paused member; confirmed/red means logged out. A separate pause key
is confirmed/red while paused. Other BLF resources keep their usual meanings.

When LDAP phone services are enabled, the same directory and account
authentication are used. See [LDAP on desk phones](LDAP_PHONES.md).
No separate address-book database is created.

Current LDAP model projections declare plain LDAP. If the server uses implicit
TLS and the selected profile has no verified LDAPS mapping, preparation reports
`phone_ldap_mode_unsupported` and refuses to publish a plain configuration for
that listener. StartTLS is not advertised as a managed phone-profile mode.
The integration never silently downgrades a requested secure mode.

## Account DND synchronization

DND is one account policy shared by its handsets and HA cards. Profiles declaring
`dnd_sync` enable the phone's per-line feature synchronization. The current X3U
Pro source projection enables `FeatureSync`; the PBX handles authenticated
`as-feature-event` subscriptions, explicit DND ON/OFF requests and state NOTIFY
updates through the existing SIP event owner. A request for another account or
an unauthenticated source cannot change that policy.

An existing phone may be pinned to a profile revision that predates this
capability. Updating the integration or refreshing the catalog does not change
that pin. In **Phone settings and model**, select **Update setup instructions
for this phone model**. Deliver and apply the generated configuration before
expecting the handset's DND button to sync.

Support is limited to the declared model/protocol subset. On the Fanvil X3U Pro
with firmware 2.12.20, both phone-to-HA and HA-to-phone changes have been verified
against the native DND indication with a current SIP subscription. Automatic
subscription recovery after a PBX restart is not qualified. A `486` or `603`
call response never changes persistent account DND. Profiles without this capability preserve
the handset's local behavior. **Auto Answer** applies to the account's browser
clients. The handset's auto-answer setting and individual announcement requests
work independently.

## Discovery and delivery

With discovery enabled, compatible SIP PnP phones announce `Event: ua-profile`
on multicast `224.0.1.75:5060`. They appear in Home Assistant's **Discovered** list
with Configure and Ignore. A discovery announcement is an untrusted inventory
candidate. It does not create accounts, grant permissions, adopt a logical phone
or expose its configuration before an administrator confirms the binding.
Home Assistant can also suggest 62 Fanvil, 72 Yealink and 27 Snom models,
and the Gigaset A540 IP, from DHCP records. VoIP Stack checks the manufacturer's MAC prefix and the
model hostname, such as `snomD785_123456`, `SIP-T46U`, `SIP-CP925` or `AX83H`. It checks
existing DHCP records when discovery starts and new records as HA sees them.
A later SIP announcement joins the same proposal by MAC. See the model list
and the delivery methods available for each family in the
[phone discovery matrix](PHONE_DISCOVERY_MATRIX.md).

Accept the proposal, choose the model and optionally assign the first SIP account.
If DHCP shows **Fanvil X3U / X3U Pro** or **Yealink T58A / T58V**, check
the exact model on the handset before choosing a profile.
A later SIP announcement can identify it while setup is open. Reopening
the same form suggests a profile only when the vendor and model match
one available profile, including its declared model aliases. An explicit
profile selection or a name you entered takes precedence.
When you select a SIP account, review the proposed keys before confirming.
A phone that already has a physical device entry will not be proposed again
after a factory reset. Removing a line keeps that device. Use **Configure
phone** on the existing device to request a fresh delivery. To remove an
individual phone, select the device entry named after the handset. Deleting
the parent VoIP Stack entry removes the whole PBX, even if you keep the
integration files when prompted afterwards.
If the phone has already sent a direct SIP Plug and Play request, VoIP Stack
can deliver the address as soon as the first line is ready. This requires
a live subscription with the exact model and a matching DHCP address on
the same LAN. If you save a new Fanvil without a line, a matching live
subscription can wait for the first assignment. Removing a previously
managed line still sends the update that clears its credentials.
A restart of Home Assistant closes the live subscription.
If the phone was discovered only through DHCP, VoIP Stack waits for
its first matching SIP Plug and Play request. Leave the URL
field on the handset alone. For a phone already saved, press **Configure
phone** on its Home Assistant device page to retry without removing its line.

On a directly connected, trusted phone LAN, confirmation of a matching native
DHCP discovery opens a one-hour window for that handset's SIP PnP request.
HA verifies its current DHCP address, MAC and model. The next eligible request
receives an address for a configuration that is already available for download.
The window survives an HA restart and closes on the first file download.
On an existing physical device, **Configure phone** can open a new window.
Phones that announce only at boot may need an ordinary restart after adoption.

**File ready, waiting for the phone** means HA has prepared the file. **File
downloaded** means HA has served it. **Lines registered on this phone**
requires an authenticated registration attributed to this physical handset
for each assigned line. Other clients on the same account can register independently.

### Phone discovered but still waiting for its file after boot

On a managed switch, the link light can come on before Spanning Tree starts
forwarding traffic. This startup delay can occur even on a loop-free network.
A phone that sends its only SIP Plug and Play request during that interval can
miss provisioning for the rest of that boot. HA may already show the phone from DHCP.

Check the switch port **during boot**. Compare the time of the phone's SIP
`SUBSCRIBE` with the port's transition from *Discarding* to *Forwarding*.
In a test with a Snom 360 (firmware 8.7.3.25.9), the request came about
2.4 seconds before the first *Forwarding* reading. Switching that port from
*Auto* to **Edge Port** let the phone download its XML and register its SIP
line on the next boot, using the existing DHCP configuration.

Keep Spanning Tree enabled. Use **Admin Edge Port** (called **PortFast** on
Cisco switches) only on an access port connected directly to a single endpoint.
Switch-to-switch uplinks need their normal Spanning Tree behavior.
[Ubiquiti EdgeSwitch guide](https://dl.ubnt.com/guides/edgemax/EdgeSwitch_AdminGuide.pdf) · [Cisco PortFast guide](https://www.cisco.com/c/en/us/support/docs/lan-switching/spanning-tree-protocol/10586-65.html)

### DHCP and manual provisioning

Select **Open provisioning** after saving a desk phone or **Visit** on its
device page. When both links are available, you can copy either one without
editing the phone in Home Assistant. Set an HTTPS Internet URL in
**Settings > System > Network** for the private link. PnP and DHCP use the
shared phone address or Home Assistant's local address.

The examples below use a profile that requests a MAC address followed by
`.cfg`. Your model may request an XML file, a different filename or a
directory. Copy the address shown for each delivery method, including any
filename or trailing slash. For example, the Fanvil X3U Pro appends
its own MAC filename. Leave the final slash on the server URL.

* **Copy local URL** gives the phone a path such as `/api/voip/<mac>.cfg`
  without a token. The handset must connect directly to Home Assistant on
  the same LAN. The source IP must match the phone's configured **Host** or,
  if left blank, a unique DHCP match for its MAC address. A proxy or a
  browser on another computer cannot perform this check for the handset.
  Use HTTPS when possible. Older phones need **Allow HTTP on a trusted local
  network** to use an internal HTTP address.
* **Copy Internet URL** gives the phone a private HTTPS link such as
  `https://pbx.example.org/api/voip/<token>/<mac>.cfg`. This link includes the phone's
  43-character token. The token grants access to configuration files and must
  remain private. It is separate from Home Assistant access tokens.

The same Internet link works on the LAN and over the Internet if the phone
can resolve the hostname, reach the port, validate the certificate and
request the complete path on both networks. On the LAN, use split DNS to
point the same name at an internal server or hairpin NAT to reach the
public address through the router. If a reverse proxy terminates TLS,
preserve the full path and forward the original HTTPS scheme. Configure
Home Assistant's `use_x_forwarded_for` and `trusted_proxies` for the actual
proxy so Home Assistant sees a secure request. Exclude provisioning URLs
from access logs and disable caching of configuration files.

If a private link leaks, select **Regenerate token** in the provisioning
admin panel and replace the saved URL on the handset or DHCP server.
Previously issued `/api/voip/<phone_id>/<token>/` links remain supported
with a valid token and the phone's delivery restrictions. Replace any
retired `/api/voip_stack/phone_provisioning/` address with the current URL.

If multicast does not reach HA, use the handset's supported provisioning
option on the existing DHCP server. Limit a device-specific URL to the
corresponding phone. HA does not change the router.

Paste the copied URL directly into the phone's provisioning server field. For Snom 360 the link already includes the XML filename.
When the model needs a different URL for DHCP, the same page also shows that
address. Neither link appears in the device registry or entity history.

Automations with administrative access can read the same addresses through
`voip_stack.get_phone_provisioning_state` with `include_url: true`.
The response includes each available link in `local_provisioning_url` and
`internet_provisioning_url`. Existing automations can keep using `provisioning_url`.
SIP registration and audio still require separate network connectivity.

`voip_stack.provision_phone` queues preparation and can explicitly retry an
eligible application request. Preparation and application wait while current or
retired bound lines own a call. The HTTP route serves only declared generated
outputs, never templates, original sources or bundle archives.

`voip_stack.refresh_phone_profiles` refreshes the index. It does not move the
revision pinned to existing phones. `voip_stack.rotate_phone_provisioning_token`
invalidates every link that uses the old token. Copy the new link afterward.

### Shared desks with standby registration

A compatible single-line profile from an installed integration can keep a
phone reachable while no user is assigned. The phone registers with a private
device identity. This identity can receive an instruction to fetch its settings.
It has no extension, call privileges, directory access or voicemail.

Leave **Host** empty when Home Assistant sees a unique DHCP match for the
phone's MAC and IPv4 address. A manual address takes precedence over DHCP.
Clear it when moving a phone from a fixed address to a DHCP network.
**Host** identifies the handset. The provisioning URL tells the handset
where to find Home Assistant.

A managed handset may register before fetching its file at startup. When
DHCP, the MAC, model, line, transport and active registration agree, the
PBX can match that download immediately. After a DHCP address change the
phone must register and download from the new address, in either order.
A change of account or a standby enrollment still requires a fresh
registration after delivery. A remote download link alone cannot prove
which phone is registered.

When you assign the phone to another user, VoIP Stack sends a SIP `check-sync`
request to the verified handset while it is idle. Only the previous registration
of that handset is retired after the new line registers. Other clients on the
same extension keep their registrations. Check the physical keys and lights
on the phone separately.

### Automatic application

Saving managed settings schedules the existing provisioning worker. A new
revision can request application automatically when the profile declares a
qualified method, the target identity is verified and the phone is idle.
SIP refresh uses the registered phone. The Fanvil HTTP method also requires
the phone's administrator credentials. Administrative credentials stay private and never enter
the rendered phone file, public entity attributes or diagnostics.
The password field is never prefilled. Leave it blank to retain the stored
password, or clear the administrator username to remove both credentials.

The catalog qualifies automatic application for **Fanvil X3U Pro firmware
2.12.20**. Saving the physical key positions has been verified to trigger a
phone download and update its native BLF positions without a manual provisioning
command or reboot. Existing phones must update their pinned profile to receive
this capability. Profiles without a qualified method continue to use the phone's
configured download mechanism or its native manual provisioning control.

For a qualified method, repeated changes are coalesced to the latest revision.
A stale revision cannot issue the configuration command. An authentication or
transport failure is surfaced without a repeated login loop; correct the
credentials or explicitly retry preparation. A host hint or a reachable IP is
not proof of registration or device identity. The adapter checks the expected
MAC, model and firmware before sending its native command and can follow a
previously paired SIP registration instance when its address changes.

The Fanvil native method uses its documented Active URI command
`GET /cgi-bin/ConfigManApp.com?key=AutoP`, authenticated with the configured
administrator credentials after the MAC, model and firmware have been checked.
The native read pages may require GUI login; that session does not authorize the
command, which uses separate HTTP authentication on the same phone origin.
Call-count and provisioning-server checks remain in place, with an idle check
immediately before dispatch. Native read compatibility stays local to this
adapter and does not relax HA's HTTP parser or TLS settings.

Although the vendor command uses GET, it changes device state. The adapter
therefore suppresses both application retries and aiohttp's normal connection
retry for GET. A command whose response is lost remains uncertain and requires
an explicit administrative decision. No alternate GUI POST is attempted.
Fanvil documents AutoP separately from its reboot and factory-reset commands.
See [Active URI specification, sections 3.3 and 3.4](https://www.fanvil.com/Uploads/Temp/download/20200717/5f1124d378924.pdf).
Actual download, setting readback and uptime continuity are still required to
qualify a model and firmware; command acceptance alone does not establish them.

### Yealink updates on save

**Request Yealink updates on save** is off by default. It appears for the
25 supported desk phones and the W70B base in the built-in catalog.
Other models can appear through [DHCP discovery](PHONE_DISCOVERY_MATRIX.md)
without offering this setting. First confirm **on that phone** that
`sip.notify_reboot_enable = 0`. The default value `1` can reboot the phone
on receipt of a notification. VoIP Stack cannot read this setting from a SIP
registration. Leave the option off if you cannot verify it. Disable it before
a factory reset and check again after a firmware change. Changing the MAC or
model clears confirmation.

After the phone has downloaded its own configuration on the LAN, a saved
revision can trigger one SIP `NOTIFY` with `Event: check-sync;reboot=false`.
The assigned line must be idle and its registered client must match the
download address, current DHCP record and model. A custom SIP User-Agent
may prevent a match. A successful response means the request was accepted.
Check for a new download and verify the settings on the phone. This path has
software tests only. See the [Yealink desk phone guide](https://support.yealink.com/docs/sip-t46u/trigger-the-ip-phone-to-perform-auto-provisioning/1a90d9040f38425eb59021e2b6e3911d)
and [W70B guide](https://support.yealink.com/docs/w70b/trigger-the-ip-phone-to-perform-auto-provisioning/8e81964bcb1b44abbcf8a924ef309095).

## State and evidence

The physical phone device exposes provisioning state and administrative buttons.
Prepared files are tied to the current phone, account lifetimes, model bundle,
effective language, provisioning origin, SIP/LDAP settings and resolved keys.
Changing a shared setting schedules only affected configurations and prevents
delivery of the old bytes; it does not reload the SIP transport. A render that
finishes after its dependencies change cannot replace the current files.
The phone's **Provisioning** sensor follows the current file:

| State | Meaning |
| --- | --- |
| `ready` | The file is available and the phone has not been asked to fetch it. Phones that check on their own schedule stay here until they do. |
| `requested` | The phone was asked to fetch it. |
| `waiting_idle` | An associated line is in use. The request follows when the call ends. |
| `unconfirmed` | The request may have reached the phone, but nothing confirmed it. It is not repeated automatically: check the phone, then press **Configure phone** to ask again. |
| `downloaded` | The file was served. This does not prove every setting was applied. |
| `registered` | The file was served and every line is registered on this phone. |
| `error` | The file could not be prepared or the phone refused the request. The `error` and `apply_error` attributes say which. |

The sensor's `apply_status` attribute gives more detail for standby-capable
profiles. `waiting_registration` means the phone has downloaded the file and the
PBX is waiting for a matching SIP registration. `registered` means the PBX matched
the expected line to the handset. `offline` means there is no longer a unique
matching registration.

Application metadata is separate: `apply_status: requested` means the native request was
accepted, not that the phone applied the revision. `apply_status: uncertain` means
that the command may already have reached the phone but its acceptance could not
be confirmed. The attempted revision is retained and is not sent automatically
again; check the phone and use the existing application action to retry explicitly.
An acknowledged or uncertain older request never marks a newer revision applied. Changing only the
administrator username or password does not alter the rendered revision or
prevent an already-sent request from settling. An explicit retry consults the
worker's actual active attempt; a stored requesting label alone cannot keep an
inactive operation locked. Requests with an uncertain result still require
an explicit retry.

A pending command waits for all managed lines to become idle. HA call events
wake the existing worker immediately. If the phone reports a call on another
line, one shared 60-second timer rechecks only unsent pending updates until the
phone becomes idle. Requests are coalesced to the latest revision. The timer is
cancelled when no such requests remain, on phone removal and on integration
unload. It does not poll language, time zone or idle phone configurations, and
it does not repeat commands with uncertain outcomes.

A file request made by a diagnostic client is also a download, so it is not independent physical evidence.
Actual key/LCD readback and an appropriate uptime observation establish adoption
and whether a particular application occurred without rebooting.

An account may have several live SIP Contacts. Account registration is shown
separately and is not claimed as proof that a specific physical phone registered.
Model profiles distinguish imported source from software validation and actual
protocol or hardware qualification. Generic profile limits describe the subset
that can be generated, not the manufacturer's hardware maximum.

The five catalog families are Fanvil, Yealink, Snom, Grandstream and Gigaset. Unsupported
source constructs remain listed as imported with a reason, without a usable
bundle. Imported and derived sources retain their MPL 1.1 license, originals,
notices and provenance. The integration never downloads or executes PHP, Smarty
or Python from a profile bundle.

## Call control

An existing PBX-owned call can be declined or hung up through the existing
VoIP Stack phone services using the physical device. Select `line_id` explicitly
when more than one logical account is possible, or provide the exact `call_id`.
A source/connected phone closes its call. An unanswered recipient closes only its
own offer, preserving other group or queue recipients. Ending an already ended
owned call is idempotent. Hardware answer/originate actions are not inferred from
an HTTP success response and are not provided as generic SIP-device controls.
