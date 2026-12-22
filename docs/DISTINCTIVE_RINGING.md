# Caller labels and distinctive ringtones

When Alex calls Sales, the front desk sees **Sales - Alex** and hears
**Amber**. If nobody answers and the call moves to Support, the next phone
shows **Alex - Support** and plays **Blue**. The caller's number stays the
same. You can use a label, a sound or both.

## Create a ringtone

Open **Settings > Devices & services > VoIP Stack > Add ringtone**.
Name it **Amber**, fill in either or both fields and press **Submit**.

- For **Browser sound**, choose a clip from **Local Media** that your
  browser can play, up to 30 seconds and 1 MiB.
- For **SIP ringtone identifier**, enter the key your phone uses for this
  sound, such as `sales`. Use up to 32 ASCII letters, digits, hyphens or
  underscores, starting with a letter or digit.

<img src="images/distinctive-ringing/amber.png" width="380" alt="Amber ringtone with the local Amber.wav clip and the SIP identifier sales">

## Show which team is answering

Create **Blue** for Support. In VoIP Stack settings, edit the **Sales**
ring group and open **Caller display and ringtone**. Choose **Amber**,
enter `Sales` under **Caller label** and choose **Before the caller’s name**.

<img src="images/distinctive-ringing/sales.png" width="380" alt="Sales selects Amber and puts the team label before the caller's name">

To send unanswered calls to an existing **Support** queue, select it under
**Fallback destinations > Common fallback**. In the queue, choose **Blue**
and put `Support` after the caller's name. Each destination replaces the
previous label. Calling a member directly skips the team's settings.

<img src="images/distinctive-ringing/support.png" width="380" alt="Support selects Blue and places its label after the caller's name">

## Which sound plays?

VoIP Stack uses the first ringtone assigned in this order.

1. In [Contacts](CONTACT_SOURCES.md), an administrator can give **Alex**
   a personal **Ringtone**. It follows Alex through both teams. A withheld
   number stays anonymous and cannot select a contact's sound.
2. The **current ring group or queue** uses its own sound if Alex has none.
3. The **incoming line** covers calls without either assignment. Edit the
   SIP trunk and choose **Office** under **Incoming calls > Ringtone**.
4. The **phone** keeps its usual sound if no ringtone applies.

<img src="images/distinctive-ringing/office.png" width="380" alt="The SIP trunk uses Office when no caller or team ringtone applies">

Choose **Default** on a group, queue or line to remove its assignment.
If the selected ringtone only has a browser sound, the handset keeps its
usual sound, and vice versa. Turning off
[Options > Ringtone](USER_GUIDE.md#ringtones-and-automatic-answering)
silences these sounds on that browser too.

## Use a SIP or ESPHome phone

A compatible SIP phone receives the identifier in `Alert-Info`. Configure
that key on the handset. With an ESPHome profile that plays a local ringtone,
add a file and map the same key under the existing `voip_stack` section.

```yaml
audio_file:
  - id: amber_ring
    file: sounds/amber.flac

voip_stack:
  distinctive_ringtones:
    sales: amber_ring
```

Rebuild and install the firmware after changing files or keys. The ESP
plays its embedded clip and keeps the original ringtone for unknown keys.
The ringtone setting leaves automatic answering and paging unchanged.
