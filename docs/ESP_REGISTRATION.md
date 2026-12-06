# Registered ESP telephone accounts

Firmware can compile optional SIP registration alongside the direct HA path.
Each account belongs to the existing SIP worker. There is no additional media
engine, and registering a line does not disable Assist or the direct HA route.
Manual SIP registration is independent of HA provisioning. Compatible managed
firmware can also receive a named HA account while retaining additional PBX
accounts. Endpoint, codec and network compatibility still apply to each line.

After enrollment, **Settings > Devices & services > VoIP Stack** lists a
**SIP account** device for the ESP. Its page shows registration and call state.
The device with the same name under **ESPHome** is the hardware and keeps
its microphone, volume controls and sensors. Both refer to the same phone.

## Managed HA account or manual PBX account

This guide describes the current preview's optional registration support.
Stable firmware without that support continues to use its direct SIP path.

Maintained managed profiles enable `ha_integration.auto_register: true` through
their device package. Add the device to HA through the normal ESPHome integration;
VoIP Stack provisions its named `ha` account through that existing private API.
The account slot is not a provider trunk. When `directory`, `blf` or `mwi` are
selected, contacts, live phone state and message counts use their respective
LDAP/SIP services. They do not come from a new media engine or public sensor.

### Updating an existing ESPHome phone

Update VoIP Stack in Home Assistant. Existing Home Assistant softphones keep
their dashboard cards and extensions through this update.

For an ESP running older firmware, rebuild and upload its current board profile
with managed registration enabled. Keep the existing ESPHome entry, node
identity and API credentials. When the ESP reconnects, VoIP Stack provisions
the account over that connection. Check **Devices and services > VoIP Stack**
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
Renaming the device in Home Assistant updates its display label. An
automatically named managed account follows an effective ESPHome name change
when the phone is idle, preserving its password and HA device identity. A
username explicitly edited in the account settings remains the chosen login;
a reload or hardware rename does not replace that user choice.

If another phone or route already uses the selected name, Home Assistant
Repairs identifies the conflict. Choose a unique name in ESPHome and install
the updated firmware. Older firmware may need an update to identify the name
source or use a login with spaces or special characters.

### Configuring a manual account

For a conventional PBX, configure a manual account as below. It does not require
HA provisioning. With automatic HA enrollment enabled, leave one capacity slot
for `ha` and use a different account ID for each manual line. The default capacity
is two accounts, with a supported range of one through four. See
[preview source selection](DEPLOYMENT_GUIDE.md#development-preview-firmware).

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

The current ESP VoIP preview enables IPv4 reassembly in ESP-IDF so an incoming
fragmented SIP request can reach the parser. Rebuild the firmware to apply
that SDK option. This receive requirement is separate from the RTP payload
budget: maintained media formats still keep their packets within the path MTU.
