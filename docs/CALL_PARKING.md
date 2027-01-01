# Call parking and directed pickup

Parking leaves the other party connected to Home Assistant while you put down
your phone. Another phone retrieves that conversation by calling its parking
slot. The caller does not have to redial.

## Configure parking

Parking is available by default. Open **VoIP Stack > Reconfigure > Call parking**
to customize its numbers, timeouts and optional hold audio. No hold media means
silence while parked, not a background player.

If an existing phone, contact or group already uses a parking address, that
route remains intact and HA Repairs reports the conflict. Configure another
parking range before using the feature. Occupied slots cannot be removed until
their calls have been retrieved or ended; editing other settings does not reload
the SIP transport. Existing parked calls retain their timer and media settings.

The initial settings are:

| Setting | Default | Purpose |
| --- | --- | --- |
| Access number | `700` | Transfer a call here to use the first free slot. |
| Slots | `701` through `720` | Call the occupied slot to retrieve its caller. |
| Parking timeout | 180 seconds | How long the caller can remain parked; `0` disables the residence deadline. |
| Return ringing timeout | Inherit | Inherit the destination account/PBX duration, or override it; zero is unlimited. Existing explicit 30-second values remain. |
| Return destination | The phone that parked the call | Optional alternate contact. |
| Hold audio | None | Optional media selected through Home Assistant. |

Configured slot numbers must not conflict with existing phones, contacts or
groups. If hold audio cannot be read, the caller remains connected in silence;
the configured residence deadline still applies when it is positive.

Unlimited residence does not disconnect the caller or free the slot. The call
remains parked until retrieval, caller hangup or another explicit termination.
The separate return-ringing policy applies only when a return attempt starts.
Existing positive settings remain unchanged after an upgrade.

## One example, without an extra transfer

You are talking on Kitchen and want to continue on Office. Press **Park** on
Kitchen's HA card, or transfer to **700** from a SIP handset. If the assigned slot
is **701**, put Kitchen down and dial **701** from Office. You do not transfer to
700 after parking: the Park button and the transfer to 700 are alternatives.

![Park on one phone and retrieve from another](images/park-and-retrieve.svg)

## Follow the slot shown by the card

<img src="images/phone-cards/card-parked.png" width="380" alt="Raven parked in slot 701, with the button Resume 701 on the left">

Raven waits in slot **701** and this phone is free again. The contact in the
menu is for your next call. To take Raven back on this phone, tap
**Resume 701 · Raven**.

<img src="images/phone-cards/card-retrieve.png" width="380" alt="Dial the reported slot to retrieve the parked call">

Open the keypad on the phone where you want to continue, enter **701** and
press **Call**. The same card can also retrieve it. After pickup, the occupied
slot disappears and the card shows the resumed call. The current peer is not
repeated in the busy-phone list.

<img src="images/phone-cards/card-in-call.png" width="380" alt="The call with Raven, resumed after retrieving slot 701">

## From a SIP phone

While speaking to someone, transfer the call to `700`. The PBX retains the
other party and releases your phone. Dial the occupied slot, for example `701`,
from another phone to retrieve the conversation. A transfer to a particular
configured slot parks there; an ordinary call to that same slot retrieves it.
The explicit aliases `park.701` and `pickup.701` distinguish these operations.

Only one phone can retrieve a slot. A failed pickup leaves it available for
another attempt. If the caller hangs up, the slot becomes free immediately.
Registered SIP phones can subscribe to the slot using the SIP dialog event
package (RFC 4235) for a busy-lamp indication.

## From the dashboard card

During an established audio call, **Park call** is available without a global
enable switch. Resolve any parking-number conflict reported by HA Repairs
before using it. Occupied slots appear in the list on the left of the card,
including calls parked by another phone. The list updates when a call is
retrieved, returned or ended. During an active video call, the browser card's
Park control is available only when Home Assistant reports that the current
call supports video parking. Otherwise it remains disabled, even if the local
webcam is switched off. It invokes the same action described below and displays
the assigned slot. The card does not choose a slot or move media itself. Dial that
slot from the same card or another phone to retrieve its caller. For example,
after **Park** reports **701**, open the keypad, enter **701** and press **Call**.
Do not call 700 to retrieve it: 700 is the parking access number.

An idle card or Dashboard that may control its account also shows a button for
each occupied slot, such as **Resume 701 · Raven**. One tap takes the call.
The name appears when the parked caller is another account you may see.

An audio-only SIP phone can retrieve a parked video call. The conversation
continues on the same call and video stays inactive. If the call is parked
again and retrieved on a compatible videophone, normal SIP negotiation can
restore video; the source phone's camera preferences still apply. A failed
pickup leaves the caller in its parking slot for another attempt.

For browser parking-slot retrieval through the **Pick up call** action,
**Options** includes **Accept video** and **Send video**. Turn off
Accept video to retrieve with audio only. Leaving these optional fields unset
keeps the existing pickup behavior.

These slots belong to VoIP Stack in Home Assistant. A telephone registered to
another PBX, such as FusionPBX, needs a dial-plan route from that PBX to HA's
parking slots. Its own PBX's extension 701 is not automatically HA's slot 701.

Browser-to-browser calls return to the existing local media bridge after
pickup, including video when accepted by the receiving browser. SIP participants
retain their established SIP dialog and negotiated media. The phone leaving the
call becomes available for another conversation.

## From a Home Assistant action

In the action editor, select **VoIP Stack: Park call**. In an automation started by
a native VoIP trigger, the call is already selected. Otherwise open **Specific
call** and choose the phone currently on the call in **Phone for manual testing**.
Leave **Parking slot** empty for the first free slot. The optional response
contains `slot`, `call_id` and `generation`.

To retrieve it from another phone, add **VoIP Stack: Call**, select that other
phone in **Calling phone** and enter the reported slot (for example `701`) in
**Destination**. You can also dial the slot on its card or SIP handset.

Only advanced automation code needs to inspect `call_id`, `expected_generation`
or save a response variable. The [action reference](SERVICES.md) documents those
fields; a phone selected with the GUI does not require a hand-written device ID.

## Answer another ringing phone

Dial `pickup+kitchen` to answer the individual phone named
`kitchen`, or `*8101` if its extension is `101`. An occupied parking slot still
uses its normal slot number or `pickup+701`. Slot names take precedence.
Provisioned Fanvil BLF keys dial `pickup+101`, or `*8101` when the longer
form does not fit the key. See [all function addresses](FEATURE_ADDRESSES.md).
The `*8` prefix is reserved by the pickup feature; it is a local dial-plan
convention, not a standardized SIP feature code. Asterisk also exposes directed
pickup through its dial plan, although its configured access code may differ.

The caller keeps the same call. The original destination stops ringing and the
phone performing pickup becomes the other participant. A simultaneous answer on
the original phone wins if it is already accepted before pickup commits.
Cancelling a pending pickup leaves the original ringing call available.
If a browser caller offers its camera while the destination is still ringing,
pickup carries that video to a compatible answering phone. For example, an ESP
display with JPEG reception can receive the browser's camera alongside call
audio. The answering phone does not need its own camera. This does not extend
pickup to video calls that have already been answered.
Pickup also works while a parked caller is ringing its return destination: the
caller keeps its established dialog and the existing RTP socket is handed to
the replacement media owner.

Use an identified phone connected to this HA PBX. For a dashboard phone, enter
the same address in its card or use `voip_stack.call` with that phone selected.
Pickup can target a ringing member of an audio ring group, including a group
containing only HA browser phones. The group confirms the recovering phone
before retiring its other answerers. If preparation fails and the caller is
still connected, another member can answer or another phone can try pickup.
A phone that already declined this group call cannot recover that same call;
its failed attempt does not make it ring again. Later calls remain available.

Conferences and Automation-owned announcements are not supported directed
pickup targets. A video source that has already been answered is also rejected
by the directed-pickup path. Parking-slot retrieval and an unanswered SIP video
invitation have different media contracts; see the limits below.

## Current verification boundary

Real baresip calls cover parking from either SIP participant, pickup, timeout
return, repeated parking, hold/resume and hangup from either side. Audio tests
inspect decoded WAV samples and released RTP reservations. Browser transport
fixtures also cover pickup, parking again and subsequent SIP pickup. Local
browser tests cover parking from either participant, SIP or browser pickup,
subsequent parking in the opposite direction, and injected media-start failure
followed by a successful retry. A failed preparation leaves the original call
and its participants intact.

Two real Chromium phones also completed two consecutive parking/pickup cycles,
including pickup by the phone that originally parked the call. Captured WAVs
contained the other phone's input signal after each completed sequence, and the
final HA diagnostics reported no remaining call resources.

These tests do not qualify every physical handset's transfer button or BLF
configuration. The browser card offers Park during an active video call only
when the backend reports support for that call. Browser-to-browser video calls
use the same parking and pickup flow. The PBX retains the video contract through
parking and adapts retrieval to an audio-only phone or a compatible videophone. Peers must
accept the corresponding hold and media-update negotiation; a different video
codec may require enabled transcoding. This is
not a general video-handoff guarantee for ESP firmware or every SIP handset.
Use the audio workflow above unless the specific video route has been verified.
Calls made directly between devices, without passing through Home Assistant,
are outside this parking service.
