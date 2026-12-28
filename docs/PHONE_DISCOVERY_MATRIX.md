# Managed phone discovery and delivery by model

VoIP Stack can suggest a physical phone when Home Assistant sees a matching
DHCP record or the PBX receives a compatible SIP `ua-profile` announcement.
An administrator can also add the phone by MAC and select its profile.
The [catalog at revision 819546a](https://github.com/n-IA-hane/voip-stack-phone-profiles/blob/819546aba6a7f891644f5f52be5dd0123afca04c/manifest.json)
contains 306 installable profiles and 19 entries with imported source only.
Each phone keeps the catalog revision selected by its administrator.
The [model comparison](https://github.com/n-IA-hane/voip-stack-phone-profiles/blob/819546aba6a7f891644f5f52be5dd0123afca04c/README.md#sip-plug-and-play-coverage)
finds exact profiles for 207 of the 481 variants in Yeastar's phone tables.
That count measures template availability. Verifying discovery, delivery and
application on a specific firmware requires a physical phone.

## What can appear from a DHCP record

Home Assistant supplies a MAC, hostname and IP address. VoIP Stack checks the
manufacturer's registered MAC prefix and a known model hostname before showing
a proposal. DHCP option 12 identifies the client hostname. A phone with a
renamed hostname can still appear through SIP PnP or be added manually.
The matching rules apply equally to new records and to HA's cached records.
[IEEE MAC registry](https://standards-oui.ieee.org/oui/oui.csv) · [Home Assistant discovery matchers](https://contributors.home-assistant.io/core/integrations/manifest/)

| Vendor | Catalog model IDs | HA DHCP recognition |
| --- | --- | --- |
| Snom | 360 | Accept `snom360`, the previously observed `snom360-<suffix>` and `snom360_<last six MAC digits>`. |
| Snom | D120, D140, D150, D315, D335, D345, D375, D385, D710, D712, D713, D715, D717, D725, D735, D745, D765, D785, D810, D812, D815, D862, D865, D892, D895, SP800 | Match the complete label and MAC suffix as in `snomD785_123456` or `snomSP800-123456`. |
| Snom | 300, 320, 3xx, 720, 7xx, 820, 8xx, PA1, PA1plus | No model-specific DHCP match. A SIP PnP announcement of `PA1+` selects `PA1plus`. `PA1` has its own profile. |
| Yealink | t19p, t19p-e2, t20p, t21-e2, t21p, t21p-e2, t22p, t23g, t23p, t26p, t27g, t27p, t28p, t29g, t30, t30p, t31, t31g, t31p, t31w, t32g, t33g, t33p, t34w, t38g, t40g, t40p, t41p, t41s, t41u, t42g, t42s, t42u, t43u, t44u, t44w, t46g, t46s, t46u, t48g, t48s, t48u, t49g, t52s, t53, t53w, t54s, t54w, t56a, t57w, t58a, t58v, t58w, t73u, t73w, t74u, t74w, t77u, t85w, t87w, t88v, t88w | Match a complete `SIP-<model>`. `SIP-T58` alone requires an explicit T58A or T58V choice. `SIP-T19P_E2`, `SIP-T21_E2` and `SIP-T21P_E2` select distinct indexed profiles. |
| Yealink | cp920, cp925, cp935w, cp960, cp965 | Match `SIP-CP920`, `SIP-CP925`, `SIP-CP935W`, `SIP-CP960` or `SIP-CP965`. |
| Yealink | ax83h, ax86r, cp860, w60b, w70b | Match `AX83H`, `AX86R`, `CP860`, `W60B` or `W70B` without a SIP prefix. |
| Yealink | vp530, w52p, w56p, w7xp, w80 | No model-specific DHCP match. A handset or family name cannot identify the base. |
| Fanvil | x3u, x3u-pro | With prefix `0C383E`, `X3U Pro` or `X3U-Pro` identifies the Pro. A bare `X3U` can mean either model. Choose the exact one in setup. |
| Fanvil | h2u, h2u-v2, h3, h3w, h5, h5w, h6w, i12, i20s, i30, i60, i61, i62, i63, i64, v50g, v61g, v61w, v62, v62-pro, v62g, v62w, v63, v64, v65, v66, v67, w610w, w611w, w620w, x1s, x1sg, x1sp, x2, x210, x210i, x2p, x301, x301g, x301w, x303, x303g, x303w, x3g, x3s, x3sg, x3sg-pro, x3sp, x3sw, x4, x4g, x4sg, x4u, x5s, x5u, x6, x6u, x7, x7a, x7c | Match the complete model name with prefix `0C383E`. Separators can be spaces, hyphens or underscores, as in `H2U V2` and `V62-Pro`. |
| Gigaset | A540 IP (discovery only) | Observed `A540-IP` with prefix `7C2F80`. This suggests the base, without a provisioning profile. |
| Gigaset | Maxwell Basic PRO, Maxwell 2 PRO, Maxwell 3 PRO, Maxwell 4 PRO | No verified DHCP hostname. A matching SIP announcement can identify a desk. The first-line XML selects UDP or TCP for **all** lines on that phone. |
| Grandstream | [Catalog profiles](https://github.com/n-IA-hane/voip-stack-phone-profiles/blob/819546aba6a7f891644f5f52be5dd0123afca04c/manifest.json) | No confirmed model hostname matcher. GRP2614 exposes a configurable option 12. The gswave profile is a softphone. |

Snom prefixes are `000413` and `1C7126`. The [Snom phone name setting](https://service.snom.com/spaces/wiki/pages/234343324/phone_name)
documents the D-series option 12 name and its MAC suffix.

The table gives the names VoIP Stack recognizes. Firmware defaults vary.
Yealink lists examples in its [T2 and T4 guide](https://support-cdn.yealink.com/attachment/upload/attachment/2015-3-11/3/84f5d504-7f97-4b90-bbb2-8f0ab01dda61/Yealink_SIP-T2_Series_T4_Series_IP_Phones_Auto_Provisioning_Guide_V73_40.pdf#page=118),
[T58V/A guide](https://sip-store.ru/modules/FilesInProduct/Files/Administrator_Guide_Yealink_SIP-T58A_Smart_IP_Phone_V80_14.pdf#page=56),
[CP96X guide](https://data.nag.wiki/Yealink/VP59/Administrator_Guide_VP59_SIP-T58_CP96X_V86.pdf#page=35),
[CP860 guide](https://www.phone.com/wp-content/uploads/2016/02/Yealink_CP860_User_Guide_V72.2.pdf#page=99),
[AX83H guide](https://www.lydisplus.nl/content/pdf/ax83h/yealink%20ax83h%20wi-fi%20ip%20phone%20administrator%20guide.pdf#page=23)
and [W60 guide](https://www.netxl.com/yealink/docs/W60-DECT-Bundle-QSG.pdf#page=43).

Integration tests exercise model recognition and Home Assistant's native
discovery flow with example leases. Physical startup and provisioning require
separate observation. The [optional update on save](PHONE_PROVISIONING.md#yealink-updates-on-save)
remains limited to the previously qualified Yealink desk phones and W70B.
[Yealink desk phone guide V86.60](https://support.yealink.com/docs/cp920/yealink-sip-t2-series-t3-series-t4-series-t5-series-cp920-ip-phones-administrator-guide-v86-60-pdf/66e9a9edb3ac435a80105f7e6ca86820) · [Yealink desk phone guide V83.30](https://snr.systems/site/data-files/Yealink/SIP-T23/Yealink_SIP-T2_Series_T4_Series_T5_Series_IP_Phones_Administrator_Guide_V83_30.pdf) · [Yealink DECT DHCP settings](https://support.yealink.com/docs/w71p-w70b-w71h/dhcp-option-for-ipv4/5790d285c57b4db69ba83ce011d7725c) · [Fanvil firmware 2.12.20](https://fanvil.com/upload/files/20240730/222142dj2v.pdf) · [Grandstream GRP administration guide](https://documentation.grandstream.com/knowledge-base/grp261x-grp262x-grp263x-series-administration-guide/)

### If a phone disappears after a restart

Check **Settings > Devices & services > Discovered**. A recognized DHCP
record can bring back the proposal even when the phone was already on
before Home Assistant started. Discovery checks the hostname together with
the manufacturer prefix. A custom hostname may prevent that match.

An unconfigured phone's SIP PnP announcement can also reappear for up
to 24 hours from the last announcement. Restarting Home Assistant does
not extend that period. Before setup, VoIP Stack checks for a new
announcement or a matching DHCP record. An old proposal cannot send a
configuration to a phone.

The Gigaset A540 IP can appear here even though the public catalog has no
setup instructions for it. To use it now, configure its SIP account directly
on the base. Choosing another model's profile can produce incorrect settings.

## How a phone can obtain its configuration

**Fanvil.** Home Assistant checks all 62 installable profiles against the
model name in DHCP, with or without a Fanvil prefix. Matching ignores case.
The catalog tests exercise every model with example leases. An arbitrary
hostname such as `reception` cannot identify a model. The exact hostname
sent by a physical phone can vary with its firmware and settings.

**Fanvil X3U Pro.** Enable phone discovery in VoIP Stack and SIP PnP on
the handset. At startup, firmware 2.12.20 can announce a SIP user such as
`MAC001122aabbcc`. VoIP Stack recognizes those twelve digits with or without
the `MAC` prefix. The phone should appear in Home Assistant for review.
A repeated announcement keeps the same proposal. Confirm the phone before
provisioning. A DHCP name such as `X3U` alone cannot distinguish the base
model from the Pro.

With SIP PnP the handset sends a SIP subscription at startup. A compatible
PBX can reply with a SIP `NOTIFY` containing the provisioning address. With
DHCP provisioning, the network's existing DHCP server supplies a provisioning
address in its response. A Home Assistant DHCP discovery record contains an
inventory hint and grants no right to send a private URL. Scope a private URL
in DHCP to its intended phone. A URL can also be entered in a phone's own
provisioning field. The following model evidence applies to the specified
delivery method and firmware where known.

| Model | Vendor-documented delivery | Project evidence |
| --- | --- | --- |
| Snom 360 | Multicast SIP subscription and a settings-file URL in the notification. 3CX also documents option 66 on firmware 8.7.3.19. | A physical 360 on firmware 8.7.3.25.9 received the SIP notification at boot, downloaded its XML, registered its line and completed an internal call. The switch port was forwarding when the phone sent its request. [Boot-time troubleshooting](PHONE_PROVISIONING.md#phone-discovered-but-still-waiting-for-its-file-after-boot) · [Snom SIP trace](https://service.snom.com/plugins/viewsource/viewpagesrc.action?pageId=234336488) · [3CX Snom 360 guide](https://www.3cx.com/blog/docs/snom-provisioning/) |
| Yealink T46U | SIP PnP or DHCP option 66, 43 or a configured custom option supplies the provisioning server. A phone can try boot and common configuration files before the MAC-specific CFG. | The bundle renders `{mac}.cfg`. HA DHCP matching is covered in software. Hardware download and settings readback remain open. [Yealink provisioning guide](https://support.yealink.com/docs/sip-t46u/yealink-sip-ip-phones-auto-provisioning-guide-v1-5-pdf/2fc6c7bd89fb4fe692f3867ea363ff4a) |
| Fanvil X3U Pro | The manual describes SIP PnP, DHCP, a static server, and TR-069. The directory can serve the device-specific CFG file. | On firmware 2.12.20 the project observed a native apply request, matching download and changed settings. Automatic application is qualified only for this model and firmware. [Fanvil manual](https://www.fanvil.com/upload/files/20220518/134146j8vz.pdf) · [Catalog qualification](https://github.com/n-IA-hane/voip-stack-phone-profiles/blob/04fee24de3d92fc75c4474a51cda07cc2a5e893a/README.md#directory-modes-and-application-capabilities) |
| Grandstream GRP2614 | Multicast SIP provisioning is configurable. The vendor PBX sends an XML file URL by SIP and a directory by DHCP option 66. The GRP tries `cfg{mac}.xml` when looking in a directory. | The current catalog serves `cfg{mac}.xml` for hardware boot downloads and retains `{mac}.xml` as a compatibility link. SIP PnP supplies the complete file URL; DHCP and manual setup use the directory. Hardware confirmation must still record the requested path and applied revision. [GRP manual](https://documentation.grandstream.com/knowledge-base/grp261x-grp262x-grp263x-series-administration-guide/) · [Grandstream Zero Config](https://documentation.grandstream.com/knowledge-base/zero-config-guide/) |

**Caller photos on X3U Pro 2.12.20.** A real incoming call displayed
the correct name and number and the built-in person icon. The phone
received one matching LDAP entry with a valid JPEG. Enabling contact
images for directory lookup did not change the icon during ringing or
after answer. The current profile keeps directory lookup enabled and
omits that extra setting. See the [display check](https://github.com/n-IA-hane/voip-stack-phone-profiles/blob/7e9f17387b74dd82d0d8164065eca53156e3273d/CONTRACT.md#x3u-pro-caller-display).

For other models the catalog validates the output syntax in software.
Fanvil profiles generate text or XML named `{mac}.cfg` according to
the model. The supported Gigaset Maxwell desks use `{mac}.xml`.
Yealink profiles generate CFG
named `{mac}.cfg`. Snom PA1 and PA1plus use XML named `{mac}.cfg`. The
other Snom profiles use `{mac}.xml`. Grandstream profiles serve
`cfg{mac}.xml` and retain the compatible `{mac}.xml` link. A model's bundle can render a file independently of
the phone's ability to discover the PBX, request that filename or apply the
settings. Legacy models, family aliases, DECT bases and software clients
require their own startup and configuration evidence.

After its first verified download, a Snom 360 with a pinned profile declaring
`snom_check_sync` can receive a targeted settings refresh for a new revision.
The integration requires a current registration identified as that handset with
the exact firmware `8.7.3.25.9` and waits while its managed lines are busy.
It sends the empty SIP notification with `Event: check-sync;reboot=false`.
Asterisk documents separate commands for checking settings and rebooting. A
published Snom 360 test observed configuration retrieval with the explicit
false parameter. The model and firmware above have software coverage for the
wire request. A SIP success response records command acceptance. A later HTTP
download records delivery. If the phone challenges this optional notification,
the worker reports the SIP authentication error. A lost response is recorded
as uncertain. The ordinary provisioning pull remains available in either case.
On-device settings and uptime require physical
verification. [Asterisk commands](https://github.com/asterisk/asterisk/blob/22/configs/samples/pjsip_notify.conf.sample) · [Snom 360 test and parameter handling](https://lists.digium.com/pipermail/asterisk-dev/2007-March/026665.html)

## SSDP, zeroconf and remote phones

UPnP discovery uses SSDP on `239.255.255.250:1900`. SIP PnP uses
`224.0.1.75:5060` in the supported PBX listener. Zeroconf discovery uses
DNS-SD service records. The reviewed sources supply no model-identifying
SSDP descriptor or DNS-SD service and properties sufficient for a native HA
matcher for these profiles. Both routes remain unqualified. A recorded
descriptor or service advertisement that identifies the model would allow
testing that specific route. [UPnP Device Architecture](https://openconnectivity.org/upnp-specs/UPnP-arch-DeviceArchitecture-v2.0-20200417.pdf) · [DNS-Based Service Discovery](https://www.rfc-editor.org/rfc/rfc6763.html)

For a phone at another site, the administrator can configure its private
provisioning URL directly or via that site's DHCP server where the handset
supports it. The phone needs a route to the configured origin and support
for its transport and certificate. Manufacturer services can also redirect
enrolled devices. VoIP Stack has no vendor-cloud enrollment or TR-069 client
management integration. Cloud availability depends on model, firmware and the
manufacturer's account requirements. [Snom SRAPS](https://service.snom.com/display/wiki/SRAPS) · [Yealink RPS](https://support.yealink.com/docs/yealink-management-cloud-service-ymcs/manage-rps-devices/96d8bcd22ec4405aa64d9d511819b301) · [Fanvil FDMS and FDPS](https://download.fanvil.com/FDMS/FDMS_UserManual_EN.pdf) · [Grandstream GDMS](https://www.grandstream.com/products/device-management/gdms/product/gdms)
