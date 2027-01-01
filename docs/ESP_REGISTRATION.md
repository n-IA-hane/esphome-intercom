# Registered ESP telephone accounts

[Adding your first ESPHome phone?](USER_GUIDE.md#add-an-esphome-phone)
The illustrated guide shows the automatic SIP account, how to move the
phone and how to keep two extensions on it.

In **Settings > Devices & services**, open **VoIP Stack** for the account's
extension, groups and call rules. Open **ESPHome** for the handset's
volume, microphone and individual line sensors.

## Managed HA account or manual PBX account

The managed profiles set `ha_integration.auto_register: true`. Adding the
device through ESPHome creates its first SIP account in VoIP Stack.
Home Assistant sends the login over the existing ESPHome connection. The
first line is called `ha`. Additional managed lines use `ha:2` through
`ha:4`. These names identify lines on the handset. You dial the account
name or extension.

You can also configure a [manual PBX account](#configuring-a-manual-account).
All lines share the same SIP worker, microphone and speaker. Features such
as the directory, presence and voicemail indicators use LDAP, BLF and MWI
when included in the firmware.

### Choose a SIP account

The ESP is a **physical phone**. The SIP account determines the name,
extension and voicemail people reach. The automatically created account
is one choice. You can use any compatible account on the same handset.

1. To **move** the ESP, [unlink it from its current account](USER_GUIDE.md#move-an-esphome-phone-to-another-sip-account)
   first. To **keep both lines**, leave it linked.
2. In **Settings > Devices & services > VoIP Stack**, select the gear beside
   an existing SIP account or **+ SIP account** to create a line with a new name.
3. In the account editor, choose **Physical phones > Add**, select the ESP,
   choose **Add**, then **Submit**. Repeat for each additional account.
4. On the ESPHome device page, check that each line shows **Registered**.
   Call each extension from another phone. On displays, **Options > SIP accounts**
   lets you set the default outgoing line.

The handset handles one conversation at a time. Removing one line preserves the others.
An offline handset receives the change when it reconnects. Disabling a SIP
account affects every client sharing it.

Each SIP account accepts one managed ESP alongside its other clients. ESPHome
chooses the transport. The firmware has room for **two accounts by default**,
including [manual accounts](#configuring-a-manual-account). To add a third
or fourth line, raise the limit and rebuild the firmware once.

```yaml
voip_stack:
  registration:
    max_accounts: 4
```

If the phone is missing from the picker, check that it is connected and has
an unused line. Update both the integration and the phone firmware for automatic
multiline setup. Older phones can keep their existing assignment. Firmware
that supports reassignment also lets you move the original line.

### Check each line on the screen

Open **Options > SIP accounts**. Each configured line shows its SIP username,
local line ID and connection state. A disconnected line stays visible.
Unused slots have no rows. Tap **Set as default** on a connected line to use
it for outgoing calls. The blue row marked **Outgoing default** keeps your
choice after a restart. With just one line already selected, you see only
its name and status.

<img src="images/esp-sip-accounts.png" width="300" alt="Kitchen and Office are both connected. Office is the blue outgoing default.">

Changing the default leaves the current conversation alone. An explicit
line for one call takes precedence. If the selected line disconnects,
choose another connected line to dial from. After a failed renewal a
registration can stay connected until its lease expires.

On a phone with or without a screen, open **Settings > Devices & services >
ESPHome** and select the handset. VoIP Stack adds one registration sensor per
configured line to that device. Its attributes show the line ID, SIP username,
registrar and whether the line is selected for outgoing calls. A manual line
on a different PBX appears here too. Allow up to 30 seconds for a change made
outside Home Assistant. An unreachable handset makes its sensors unavailable.

<img src="images/esp-line-sensors.png" width="386" alt="The Kitchen ESP device page shows registered lines for Kitchen and Office.">

### Show a caller photo on an ESP screen

When the phone rings, the caller's picture appears behind the name and
controls. Answer and the picture stays in place while the controls change.
The screen reuses the same decoded image on the first frame of the call.
You can answer while the picture loads. Video takes priority.
If no picture is available, the usual background color stays in place.

For example, to see Raven when she calls the kitchen, open **Raven's SIP
account** in VoIP Stack and choose Raven under **Home Assistant person**. On the
kitchen phone, enable **Receive caller images**. Assigning Raven to the
kitchen phone instead would show her picture when the kitchen calls out.

On the receiving phone, choose which images to include in the firmware.
Edit the existing `firmware_features` list, keep `voip`, `display` and
your other features, then rebuild and install the firmware. These examples
show the minimum features for an LVGL call screen.

| What the screen can show | `firmware_features` |
| --- | --- |
| The caller's linked Home Assistant person picture | `[voip, display, caller_images]` |
| Photos from LDAP contacts only | `[voip, display, directory, contact_photos]` |
| Both sources | `[voip, display, caller_images, directory, contact_photos]` |
| Solid call colors, with the directory still available | `[voip, display, directory]` |

With `caller_images`, use a shared photo in **Contacts** or choose an
**Home Assistant person** with a local picture on the calling SIP account. The receiving phone advertises support for caller images when
it registers. VoIP Stack adds a
[Call-Info icon](https://www.rfc-editor.org/rfc/rfc3261.html#section-20.9)
to the incoming call for that screen. When the packet would exceed 1,300 bytes,
VoIP Stack first uses compact SIP headers and equivalent SDP defaults. This
keeps the offered codecs and video formats. If the UDP request still exceeds
that limit, the call proceeds without the picture.

<img src="images/esp-caller-portrait.jpg" width="300" alt="An incoming call from Raven on a Waveshare S3 round display">

With `directory` and `contact_photos`, the phone looks for one matching
[LDAP contact](LDAP_PHONES.md#contact-photos) on the account handling the
call. An ambiguous match leaves the background color in place. If both
sources are enabled, a picture supplied with the SIP call takes priority.

When either source is included, **Receive caller images** starts on.
Change it in **Options > VoIP** on the screen or under **Configuration**
on the ESPHome device in Home Assistant. Both controls use the same
setting. Turning it off cancels the
download and removes the picture immediately. The phone remembers the
setting after a restart.

To omit the image downloader and its switch entirely, remove both
`caller_images` and `contact_photos` before rebuilding. You can keep
`directory` for names and numbers. Without `directory`, `contact_photos`
has no effect.

Phones without a display omit the feature even with a shared feature list.
On the experimental Waveshare S3 Box V1 VoIP-only profile, swipe left
while idle to open VoIP options and right to return. Incoming calls
bring back the call page. The two experimental ESP32-S3-BOX-3 FULL
profiles (AEC and AFE) configure the display hardware without LVGL call
pages, so they omit both caller images and the switch.

By default the phone accepts links to `http://` on the account's SIP registrar
host, port `8123`. If the phone receives HTTPS links or uses another host
or port, set the exact trusted origin in the existing `substitutions` block.
For example, if the directory serves photos from `https://pbx.example.org:8443`,
use the following setting.

```yaml
substitutions:
  contact_photo_origin: "https://pbx.example.org:8443"
```

The origin restricts which links the phone can open. It does not rewrite
them. Omit the path, login and token. For a SIP caller image, the phone
also checks that the link points to a single VoIP Stack photo. LDAP links
can use another path on the trusted server. HTTPS requires a trusted server
certificate. The phone follows no redirects and sends no account credentials.
Treat the full photo link as private.

For another PBX, use its configured LDAP account ID and set
`managed_by_ha: false` on that directory. Supply the SIP address and a
separate `labeledURI` value ending in a space and `photo`. Serve a 256 × 256
baseline JPEG of at most 96 KiB directly at that URL.

### Updating an existing ESPHome phone

Update VoIP Stack in Home Assistant. Existing browser phone records keep
their dashboard cards and extensions through this update.

For an ESP running older firmware, rebuild and upload its current board profile
with managed registration enabled. Keep the existing ESPHome entry, node
identity and API credentials. When the ESP reconnects, VoIP Stack provisions
the account over that connection. Check **Settings > Devices & services > VoIP Stack**
for the SIP account device and verify that its connectivity sensor is connected.
Removing the ESPHome entry is permanent removal of that phone and revokes its
managed SIP access.

### How the ESP gets its SIP username

The VoIP integration chooses the SIP login when it creates the account from
ESPHome's effective `friendly_name`, preserving spaces and capitalization, or
the effective node name when the friendly name is absent. ESPHome applies its
native MAC suffix before publishing those names; VoIP Stack does not generate
another suffix. For example, an effective friendly name `Piano Terra a1b2c3`
is the same SIP login on the ESP and in Home Assistant.
The username may occupy up to 64 UTF-8 bytes. Leading or trailing whitespace
and control characters require a configuration change before enrollment.
The initial name is used when the account is created. Renaming the device
later leaves its existing SIP username in place. To change the login, edit
**SIP username** on the account itself. Save that change separately from
an ESP assignment and update any other phones using the same login.

If another phone or route already uses the selected name, Home Assistant
Repairs identifies the conflict. Choose a unique name in ESPHome and install
the updated firmware. Older firmware may need an update to identify the name
source or use a login with spaces or special characters.

### Configuring a manual account

For a conventional PBX, configure a manual account as below. It does not require
HA provisioning. With automatic HA enrollment enabled, leave one capacity slot
for `ha` and use a different account ID for each manual line. The default capacity
is two accounts, with a supported range of one through four. A phone whose lines
are all taken stays in the SIP account's phone list and shows how many are in
use. Free a line before assigning another account to it. See
[stable firmware source selection](DEPLOYMENT_GUIDE.md#esphome-external-components).

```yaml
voip_stack:
  registration:
    max_accounts: 2
    accept_direct_calls: true
    default_line: direct
    accounts:
      - account_id: office
        registrar: pbx.example.org
        username: '100'
        password: !secret office_sip_password
        transport: udp
```

With neither `registration` nor HA auto-registration enabled, the account pool
is compiled out. An empty `accounts: []` permits runtime provisioning. Manual account
registration supports UDP or TCP, Digest MD5/SHA-256, renewal and registrar
expiry negotiation. The account's successful binding is required to originate
on that line. Failed OPTIONS discovery does not prevent an otherwise valid call.

Use `voip_stack.start_call_on_line` with `id`, `target` and `line` to choose an
account explicitly. `voip_stack.select_line` changes subsequent calls only.
`direct` selects the existing phonebook and HA routing path. The native API's
`start_call_on_line` uses `dest`, `line`, `send_video` and `receive_video`; the
YAML action uses `target` and has optional video booleans that default to native
configured intent. Both false requests audio only. Receive-only video uses
`send_video: false`, `receive_video: true` and requires a real sink. Sending
respects the native camera privacy setting. Auto-enrollment uses the
zero-argument `register_ha_account()` action. Rebuild and upload the ESP
firmware together with matching HA packages for this API. The ESP creates its
SIP Call-ID. An active call retains its line, authentication and signaling flow.

`voip_stack.set_account` and `remove_account` are volatile unless `persist: true`
is requested. Persisted overrides take precedence over YAML after restart.
`reset_account` restores that account's YAML configuration. Unregister a bound
account before replacing credentials. Runtime line selection is not persisted.

`on_registration_state` supplies `account_id`, `state` and `status_code` to
automations in the component main context. It reports registration state,
independently of call state or media quality. Registered accounts do not become
HA trunk entries: HA's provider connections keep their own settings.

The complete action fields, resource budgets and persistence failure contracts
are documented in `esphome/components/voip_stack/REGISTRATION.md` in the selected
VoIP component source. Keep that source pinned together with the firmware.

On registration the PBX can learn a SIP Contact's audio formats from OPTIONS.
Fresh information narrows the initial offer for that Contact. Phones without an
OPTIONS description use the ordinary baseline offer. An L16-only phone needs
fresh compatible OPTIONS SDP for an HA-originated proposal, or it can originate
a call with its actual L16 offer. Registration alone does not add L16 to an
unknown peer's initial offer; account codec preference lists are not available.
A 488 rejecting a discovery-based offer permits one retry within the existing
policy. A rejected change during an established call keeps the earlier media.

The PBX and phone each state their own preferred receive interval. For example,
the P4 can receive mono L16 at 48 kHz in 10 ms packets while its microphone
sends mono L16 at 16 kHz in 20 ms packets. An offer listing both rates does
not, by itself, say which rate the microphone uses.

Maintained profiles declare independent transmit and receive capabilities;
keep their actual fallback lists when connecting a conventional PBX. WS3 Audio
FULL, Box V2 and P4 phone profiles include mono 16 kHz PCM at 20 ms alongside
their preferred formats. This allows an ordinary `L16/16000` offer with
`a=ptime:20`; adding 20 ms does not replace the preferred HA formats.
A rate or packet time supported by one board is not automatically admitted
by another. The 48 kHz mono 16-bit payload alone
occupies 1920 bytes at 20 ms and 960 bytes at 10 ms; only the latter fits the
default 1200-byte RTP payload budget. Advertised capabilities respect that
configured budget. SDP `ptime` is a receive preference; the peer's `maxptime`
bounds ESP transmission among declared formats. TX and RX durations remain
independent. L16 uses network byte order, separately from the local PCM buffer format
([RFC 3551, section 4.5.11](https://www.rfc-editor.org/rfc/rfc3551#section-4.5.11)).

FULL profiles use linear PCM by default. Optional G.722 can be declared alongside
PCM for a PBX that supports it; see the [codec configuration](ESP_AUDIO_CODECS.md#add-g722-for-a-conventional-pbx).
The ESP and PBX need a common declared codec. G.711 PCMU/PCMA is not currently
implemented in ESP VoIP Stack, and optional Opus remains restricted to supported
S3 VoIP-only profiles; FULL/P4 configurations are rejected. A successful
REGISTER does not establish codec compatibility. Qualify the direct registered
ESP-to-PBX route separately from a route where HA translates the media.

ESP VoIP enables IPv4 reassembly in ESP-IDF so an incoming
fragmented SIP request can reach the parser. Rebuild the firmware to apply
that SDK option. This receive requirement is separate from the RTP payload
budget: maintained media formats still keep their packets within the path MTU.
