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
Both require a matching registration address, port and transport. Use the
configured **Host** IP or, for the managed profiles described below, a verified
DHCP address. These flags leave the PBX call state, queue membership,
pause keys and other clients unchanged.

Configure an HTTPS origin reachable by the phones. A local network deployment
may explicitly allow HTTP for older models. Its private provisioning URL contains
a dedicated device credential. It does not contain a Home Assistant access token.
Keep the URL private and rotate its credential if it is disclosed.

## Physical phone, line and extension

Choose **Add physical phone**, or **Configure** on its native HA discovery card.
The adoption form asks for its name, MAC, model profile and an optional first SIP
account. Discovery fills the known identity fields. Leave the account empty to
adopt an unassigned phone, then configure its lines and keys later.

The collapsed **Administration and preferences** section contains area, person, language preferences,
the management host hint and optional administrative credentials. A person is
descriptive; it does not grant SIP or queue permissions or affect presence.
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

To edit assignments from the handset's configuration, choose **Lines and key
properties**. In the **Lines and programmable keys** form, edit **SIP lines**
to assign an account or unlink it. You can also create a SIP account here.
It stays a draft until you confirm the assignment. Cancelling discards the
draft. Managed line transports match the PBX UDP/TCP listeners. Removing a
physical phone preserves its shared accounts.

<table>
  <tr>
    <td><img src="images/physical-phone-properties.png" width="340" alt="Native physical-phone properties with a named model profile"/></td>
    <td><img src="images/physical-phone-lines-keys.png" width="340" alt="Native line and key editor showing the associated SIP account by name and extension"/></td>
  </tr>
</table>

_Actual Home Assistant forms with demonstration data. The line summary shows
the selected account's name and extension. Changing its label does not create
another account or change the stored association._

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
line, speed dial, internal BLF, queue login/logout, queue pause and parking.
Key destinations use stable endpoint, queue or directory-contact references.
External contacts are available for speed dial, not BLF. Their keys follow the
contact's canonical directory route after renaming or changing its number,
without copying another address book into the phone configuration. A contact
with a SIP destination keeps that same routing priority. Free dial numbers
remain available. Leave the key label empty to use the destination name. HA
shortens this display text to fit the selected key's UTF-8 byte limit. Editing
the destination name updates its automatic label. A custom label or a dial
target that exceeds the profile limit is rejected.

### Parking monitor and action

Choose the function and target independently in the physical phone's key editor:

| Function | Example target with default PBX settings | Purpose |
| --- | --- | --- |
| **Monitor/retrieve parking** (`park`) | `701` | Monitor an existing parking slot and call that slot to retrieve its conversation. |
| **Park current call** (`park_call`) | `700` | Ask the phone to park its established conversation through the configured parking access number. |

If parking numbers were changed, use those configured values. A key target is
never automatically rewritten between an access number and a slot. A monitor
key is not an instruction to transfer the current conversation. Existing saved
`park` keys retain their original monitor/retrieve semantics.

For Fanvil source profiles, both are Memory Key Type1 on the selected line, but
their configuration values differ: `701@1/bc` is BLF New Call for the slot on
line1; `700@1/c` is the explicit Call Park action. These are generated profile
values, not new SIP URIs to type into an automation. Other models expose the
action only when their profile declares it. Model/firmware keypress behavior
requires separate physical qualification.

To move a handset conversation to its associated HA card, park it and dial the
reported slot from that card using the same account. See
[parking and pickup](USER_GUIDE.md#parking-and-picking-up-calls).

### Managed positions and queue keys

In **Lines and key properties**, drag an existing programmable key to change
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
Home Assistant can also discover a Snom 360 or one of 26 Yealink models from
its DHCP records. VoIP Stack checks both the manufacturer's MAC prefix and the
model hostname, such as `snom360-123456`, `SIP-T46U` or `W70B`. It checks
existing DHCP records when discovery starts and new records as HA sees them.
A later SIP announcement joins the same proposal by MAC. See the model list
and the delivery methods available for each family in the
[phone discovery matrix](PHONE_DISCOVERY_MATRIX.md).

Accept the proposal, choose the model and optionally assign the first SIP account.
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

**Upgrading an existing phone?** Copy the new URL once. All models now use
`/api/voip/` and the old `/api/voip_stack/phone_provisioning/` path is retired.
Replace any URL saved on the handset or in its DHCP settings. A phone that
still has the previous URL cannot download updates. Keep the entire private
address, including any filename shown by Home Assistant.

If multicast does not reach HA, use the handset's supported provisioning
option on the existing DHCP server. Limit a device-specific URL to the
corresponding phone. HA does not change the router.

After adding a phone, choose **Open provisioning** in the confirmation.
For an existing phone, reopen its configuration and choose the same link,
or select **Visit** on its HA device page. On the admin page, select
**Copy provisioning URL**. Paste it directly into the phone's provisioning
server field. For Snom 360 the link already includes the XML filename.
When the model needs a different URL for DHCP, the same page also shows that
address. Neither link appears in the device registry or entity history.

Automations with administrative access can read the same addresses through
`voip_stack.get_phone_provisioning_state` with `include_url: true`.

`voip_stack.provision_phone` queues preparation and can explicitly retry an
eligible application request. Preparation and application wait while current or
retired bound lines own a call. The HTTP route serves only declared generated
outputs, never templates, original sources or bundle archives.

`voip_stack.refresh_phone_profiles` refreshes the index. It does not move the
revision pinned to existing phones. `voip_stack.rotate_phone_provisioning_token`
invalidates an old private URL; obtain and configure its replacement afterward.

### Shared desks with standby registration

A compatible single-line profile from an installed integration can keep a
phone reachable while no user is assigned. The phone registers with a private
device identity. This identity can receive an instruction to fetch its settings.
It has no extension, call privileges, directory access or voicemail.

Leave **Host** empty if Home Assistant can see one unique DHCP match for the
phone's MAC and IPv4 address. If you enter a LAN IP, that address takes
precedence. The phone must download its own configuration directly on the
local network, without a proxy. The next authenticated SIP registration must
match the expected line, address, model and MAC. After an address change, the
phone must download again and register from the new address.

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

## State and evidence

The physical phone device exposes provisioning state and administrative buttons.
Prepared files are tied to the current phone, account lifetimes, model bundle,
effective language, provisioning origin, SIP/LDAP settings and resolved keys.
Changing a shared setting schedules only affected configurations and prevents
delivery of the old bytes; it does not reload the SIP transport. A render that
finishes after its dependencies change cannot replace the current files.
`ready` means generated files are available. `downloaded` means a file was served.
`waiting_idle` means an associated line is in use. A successful download does not
prove every setting was applied.

For standby-capable profiles, `waiting_registration` means the phone has
downloaded the file. `registered` confirms the expected SIP line registered
afterwards. `offline` means there is no longer a unique matching registration.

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

The four catalog families are Fanvil, Yealink, Snom and Grandstream. Unsupported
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
