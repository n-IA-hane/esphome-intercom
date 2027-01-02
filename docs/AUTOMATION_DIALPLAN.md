# Automations as dialplan

A dialplan is the set of rules that decides what happens to a phone call:
which phone rings, what the caller hears, how long to wait, and where the call
goes next. With VoIP Stack, you can write those rules as ordinary Home Assistant
automations, using the same editor you use for lights and heating.

For example: **someone calls Welcome, hears a greeting, then
speaks to your voice assistant**. Another rule can ring reception during the
day, use a smaller group at night, or let the caller press a key to choose.

**Phonebook as dialplan** is the default: calls follow the contacts, extensions
and groups in your phonebook, without requiring an automation.

**Automations as dialplan** overrides that behavior for the calls your rules
handle. An applicable routing rule can select another destination; without
that selection, normal phonebook routing continues. HA's conditions and action
sequences express your policy; VoIP Stack handles the call itself.

Use the native VoIP triggers and actions for new automations. Existing event
and state automations remain supported; the
[migration guide](#move-existing-automations-gradually) explains how to adopt
native call context without changing every rule at once.

## Start with the smallest rule

To hear your first greeting, [create a contact called Welcome](#create-your-first-greeting-in-the-editor).
Choose **VoIP call received** and set only **Automation contact device** to
**Welcome**. Add **Speak to the caller**, choose a voice provider and type
your message. Save and call **Welcome** from a phone. The incoming call
supplies the context that **Run actions** would skip.

For a fixed phone setting, such as "Kitchen rings for 20 seconds, then takes a
message", use [phone routing defaults](PHONE_ROUTING.md). An automation is useful
when the result depends on time, presence or a caller's keypad selection.

Start with one trigger and one action in HA's visual editor. Native VoIP
triggers supply the call they describe, and an outgoing Automation call keeps
its context for the following actions. You do not need a copied Call-ID for
these ordinary sequences. The advanced examples later explain explicit
selection, concurrency and routing decisions when you need them.

The action editor keeps manual phone and call selection in the closed
**Specific call** section. Leave it empty for a native VoIP call trigger.
Options that change the action itself have their own sections; the Phone
target remains visible when starting a call or changing a saved setting.
Existing flat YAML fields, including generation guards, remain supported.

A call-control action can override the default for its own call. A notification
alone does not take ownership or disable the phone's normal fallback.

## Find the example you need

| I want to... | Start here |
| --- | --- |
| Place a scheduled call and speak after answer | [Outgoing announcements](#place-a-scheduled-announcement-call) |
| Confirm that somebody answered and is ready | [Spoken or keypad confirmation](#ask-for-a-spoken-or-keypad-confirmation) |
| Create my first call automation entirely in the editor | [First greeting](#create-your-first-greeting-in-the-editor) |
| Say a message, then connect to Assist | [Greeting and forward](#forward-after-the-greeting) |
| Use a name instead of a number | [Destination names and extensions](#destination-names-and-extensions) |
| Make a contact that runs an automation | [Automation contacts](#automation-contacts) |
| Send an unstaffed queue to the person on call, then to their mobile | [Person on call](#send-department-calls-to-the-person-on-call) |
| Show who is calling, or decide by caller, line or queue | [Data passed by a trigger](#use-the-data-a-trigger-passes-to-your-automation) |
| React only to some calls | [Trigger options](#narrow-a-trigger-with-its-options) |
| Play information and end the call | [Information line](#say-a-message-and-end-the-call) |
| Choose where a call rings based on presence or time | [Initial routing](#override-the-initial-destination) |
| Ring a phone first, then try Assist | [No-answer forwarding](#forward-an-unanswered-ha-call-to-assist) |
| Offer "press 1 or 2" choices | [Template-free keypad menu](#build-a-one-key-menu-in-the-editor) |
| Ring Home or check a PIN for a demo gate | [Welcome menu with a PIN](#build-a-welcome-menu-with-a-pin) |
| Allow or block trunk calls for one phone | [External call access](#control-external-calls-per-phone) |
| Act on a key during a conversation | [In-call DTMF](#dtmf-during-a-connected-call) |
| Check for a missing doorbell call, play a visitor message or show a separate camera | [Doorbell recipes](#doorbell-recipes) |
| Answer a phone notification and clear it when the call ends | [Actionable notification](#actionable-doorbell-notification) |
| Read a new voicemail as text | [Native transcription and notification](#turn-a-saved-voicemail-into-a-notification) |
| Observe a phone, mailbox or completed pickup | [Phone and mailbox observations](#phone-and-mailbox-observations) |
| Understand failures, time limits and multiple callers | [Call behavior](#what-happens-to-the-call) and [troubleshooting](#test-and-troubleshoot-your-automation) |

## Contacts and phones have different jobs

| Item | What it represents | Example |
| --- | --- | --- |
| Phone | A device or endpoint that can make and receive calls | Browser card, ESP intercom, registered SIP phone |
| Ordinary contact | A saved destination, such as an external number or SIP address | Mobile number, reception desk |
| Automation contact | A named service whose call is handled by an HA automation | Welcome, Opening hours, Visitor menu |

Use **Add SIP account** for a phone identity. Use **Add call destination > Automation**
for a greeting or menu. An Automation contact has its own HA device and Call
event entity and appears in the central phonebook as a callable service. It
supplies no physical microphone or speaker.

Creating the contact does not create an automation. The contact makes the
service callable; the automation defines what that service does. A numeric
extension is optional. Assign one if people should reach it by typing digits
on a SIP phone or in an explicitly configured Automation menu.

## Create your first greeting in the editor

The labels below use the English HA interface. Their wording is translated
when your HA profile uses another language.

In **Add trigger**, search for `VoIP`. Select the **Triggers** filter to see
all the call triggers together:

![VoIP call triggers in the Home Assistant trigger picker](images/automation-trigger-picker.png)

1. Open **Settings > Devices & services > VoIP Stack**. Choose **Add call destination**,
   select **Automation**, and name it `Welcome`.
2. Leave **Extension** empty if you only want to call it by name. Leave the
   contact's other options at their defaults for this first example.
3. Open **Settings > Automations & scenes**, create a new automation, and
   choose an empty automation. No blueprint is required.
4. Under **When**, select **Add trigger**, search for `VoIP`, and choose
   **VoIP call received**.
5. Enable **Automation contact device** and select **Welcome**. Alternatively,
   use **Destination name or alias** and enter `Welcome`. Choose just one of
   these filters and leave the caller and origin filters empty.
6. Leave **And if** empty. The trigger already filters the destination, so
   there is no additional condition to write.
7. Under **Then do**, choose **Add action**, search for **Speak to the caller**,
   and select the VoIP Stack action.
8. Choose your configured **Text-to-speech provider** and enter a short
   **Message**, such as `Hello. This is a test.` Leave **Speech options**,
   **Time limits** and **Specific call** closed.
9. Save the automation as `Welcome greeting` and make sure it is enabled.
10. From your VoIP card or phone, call the phonebook contact **Welcome**.

The device picker follows the contact if you rename it. Choose
**Destination name or alias** instead if you prefer the name used in the YAML.

![The VoIP call received trigger with Automation contact device set to Welcome](images/welcome-trigger.png)

The caller hears the message and the call ends when the automation finishes.
You do not need an Answer action before TTS, a Hangup action afterwards, or a
Call-ID anywhere. VoIP Stack answers when the announcement starts and keeps
the actions associated with the call that triggered them.

Use your actual TTS entity. For example, xTTS may appear as
`tts.wyoming_xtts`; Piper or another HA TTS provider can be selected instead.
The provider must be configured and available. TTS provider selection controls
the greeting voice. Your Assist pipeline independently selects the assistant's
speech recognition, conversation agent and response voice.

The TTS action needs the provider and message. The earlier editor shown
below grouped other settings under **Advanced options**. Use **Speech options**
to change the language or **Time limits** to change the maximum duration.

![TTS action with a provider and greeting message](images/automation-tts-action.png)

The equivalent ordinary automation YAML is:

```yaml
alias: Welcome greeting
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Welcome
conditions: []
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.wyoming_xtts
      message: "Hello. This is a test."
```

`Parallel` allows separate callers to run their own copies of the sequence.
For a first test with one caller, HA's default `Single` mode also works.

## Forward after the greeting

Edit the greeting automation. Immediately after the TTS action,
add **VoIP Stack: Forward call** and set **Destination** to the name or extension
of your configured voice assistant.

Suppose the assistant is listed in your phonebook as `Home assistant`, with
extension `1000`. Either value can identify that same destination. These are
example values, not names or numbers reserved by VoIP Stack.

```yaml
alias: Welcome greeting then assistant
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Welcome
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.wyoming_xtts
      message: "Welcome. I will connect you to the assistant shortly."
  - action: voip_stack.forward
    data:
      destination: Home assistant
```

The actions run in order: the greeting finishes, then forwarding starts.
There is no artificial pause between them. A successful forward keeps the
caller on the same call. Finishing the automation does not hang up the
forwarded conversation. Remove Forward call for an information-only service.
Keep TTS and Forward sequential, not in a parallel action block.

### Add a delay before forwarding

A delay is optional and is not needed to let TTS finish. Only add HA's
**Delay** action between TTS and Forward if your scenario intentionally needs
an answered call to wait. For example, `delay: "00:00:20"` means 20 seconds
of silence after the greeting. It does not play hold music or ring a phone.

This screenshot illustrates that optional delay, not the recommended default:

![Optional delay between a greeting and forwarding](images/automation-greeting-delay-forward.png)

To ring a destination for a limited time and forward only if nobody answers,
use [VoIP call unanswered](#forward-an-unanswered-ha-call-to-assist) instead.

## Destination names and extensions

Call and Forward resolve their destination through the central phonebook.
**Forward call** also follows the account's own forwarding, for example to a
mobile when nobody answers. To ring only that account, open **Options** and turn
off **Follow account forwarding**. To look up someone's numbers first, use
[Find contacts](SERVICES.md#voip_stackfind_contacts).

| Destination | Meaning |
| --- | --- |
| `Reception` | The contact or phone with that name |
| `'1000'` | The entry assigned extension 1000 |
| `Evening group` | A configured group with that name |
| `Welcome` | An Automation contact with that name |
| `mobile+Alex` | [That number of a person](DIALING_CONTACTS.md#what-a-name-calls) in the phonebook. Also `home`, `work`, `fax`, `other` and `extension` |
| A public number or SIP address | A route to that number or SIP address, when configured |

Use the name displayed in your phonebook. The name and numeric extension are
alternatives; you do not enter both. Misspellings are not corrected for you.
Keep numeric extensions quoted in YAML. A contact without an extension is still
callable by its name, but it cannot be selected by typing a numeric extension.

`Assist` is not a universal alias for every voice assistant. Use the name
published for your configured Assist endpoint or its configured extension.
If you rename a destination or change its extension, update automations that
refer to the changed value.

## What happens to the call

| Situation | Result |
| --- | --- |
| The sequence contains only TTS | VoIP Stack answers, speaks, then ends the Automation contact call |
| TTS is followed by Delay | The answered call stays open while HA waits |
| A forward succeeds | The same caller is connected to the new destination |
| A phone declines or fails to answer after the forwarding automation has finished | With `on_failure: resume`, the Automation contact tries its configured fallback immediately. If the script is still running, it can choose its own next action. |
| The caller hangs up during TTS or keypad input | Call-owned audio or input work is cancelled and released |
| The caller hangs up during an ordinary HA delay | The call ends; a later VoIP action rejects the ended call instead of selecting a different one |
| All matching Call received automations finish without handling the contact | The configured fallback starts immediately, even when no branch matched |
| No matching automation starts, or an automation is still deciding | The initial waiting limit still applies. At expiry the contact tries its fallback or ends the call |
| A controlling native automation errors or is cancelled | The configured fallback is tried if it still owns the contact call, or the call ends |
| A notification-only automation finishes | It does not end an ordinary phone conversation |

A regular HA delay is not automatically a cancellable telephone timer. HA may
finish that delay and execute non-VoIP actions afterwards, even if the call
has ended. The protection above concerns VoIP actions selecting their original
call. Use appropriate conditions for unrelated lights, locks or notifications.

For a long waiting sequence, start with **Wait without answering**, TTS or
keypad input so the automation takes control of the contact. A delay before the first call-handling action
still counts against the contact's initial "Wait for an automation" limit.
After TTS has taken control, a later delay belongs to that native execution.

## Leave an incoming call unanswered

Use **Wait without answering** when the caller should receive a ringing
indication but no local phone should ring or answer. This is useful when an
external provider forwards an unanswered call to a mobile phone.

1. Add a phonebook contact of type **Automation**, named `No answer`. Leave its
   fallback empty. No address, SIP account or physical phone is needed.
2. Route the desired incoming calls to that contact. For a trunk fallback,
   select it as the configured incoming destination. Do not add a greeting or
   keypad-input action to this unanswered sequence, because those answer the
   call. Normal called-number routing still takes precedence; use your routing
   automation if all trunk calls must be overridden.
3. In the automation editor choose **VoIP call received**, destination
   `No answer`, then the action **Wait without answering**.

```yaml
alias: VoIP - Leave incoming call unanswered
mode: parallel
max: 10
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: No answer
conditions: []
actions:
  - action: voip_stack.wait_unanswered
    data:
      duration: 60
```

The initial contact route sends SIP `180 Ringing`. No speaker, microphone or
media session is opened by the wait. If the caller or provider cancels, cleanup
cancels the wait. If 60 seconds expire first, this example ends the unanswered
INVITE with SIP `480 Temporarily Unavailable`. It never answers and then hangs
up. A provider may treat a final rejection differently from its own no-answer
timer, so set the duration longer than that timer and verify the result with
your provider. This is not packet dropping or a SIP `486 Busy` response.

To send **every trunk call** to this contact instead of relying on a fallback
only for unknown called numbers, add this routing automation as well. The
selected contact waits without answering; no menu action is involved:

```yaml
alias: VoIP - Incoming trunk to No answer
mode: parallel
max: 10
triggers:
  - trigger: voip_stack.route_requested
    options:
      ingress: trunk
actions:
  - action: voip_stack.select_inbound_destination
    data:
      destination: No answer
```

The first automation owns the wait; this second one only selects its destination.
Outgoing trunk calls keep their existing route and registration behavior.

You can instead append **Forward call** to send the still-unanswered
call to a real destination after the wait:

```yaml
actions:
  - action: voip_stack.wait_unanswered
    data:
      duration: 15
  - action: voip_stack.forward
    data:
      destination: Home phone
```

Put this wait before TTS or keypad input. Those actions answer the call, after
which **Wait without answering** reports an error. Unlike a plain HA Delay,
this action explicitly takes control of the automation call and participates
in cancellation. It uses the same call identity, ownership and cleanup as the
other native VoIP actions; no Call-ID needs to be entered in the editor.

## Start in the Home Assistant editor

Use the [first greeting walkthrough](#create-your-first-greeting-in-the-editor)
for the simplest setup. For other rules, add a native VoIP trigger and use its
optional caller, destination and origin filters directly. Ordinary HA
conditions can then add presence, time, calendar or alarm rules.

You do not need Call-ID templates in these call-handling sequences. The native
trigger supplies the call identity across waits and synchronous scripts.
An advanced action that intentionally coordinates two calls, such as attended
transfer, still needs to identify the other call.

Choose one controlling automation per Automation contact. Put alternative
routes inside that automation with **If-then** or **Choose**. Separate
notification automations can observe the call without taking control of it.
Two controlling automations are not an ordered dialplan: their execution order
is not a priority setting, and one cannot take over a call already claimed by
the other.

Use **Parallel** automation mode for independent callers. This is different
from putting the actions inside one call in a parallel block.

| Automation mode | Effect when another matching call arrives |
| --- | --- |
| Parallel | Each call gets its own action sequence |
| Single | The new execution is ignored while the first is running |
| Queued | The new execution waits behind earlier executions; its call may end before its turn |
| Restart | HA stops the previous execution and starts the new one |

These are HA's [normal automation modes](https://www.home-assistant.io/docs/automation/modes/).
A reusable call-handling script should be called synchronously, so the parent
waits for it. `script.turn_on` starts a separate run and does not wait for it;
use a direct script action for a greeting-and-forward sequence.

## Choose when to intervene

| Trigger | When it runs | Main options |
| --- | --- | --- |
| `voip_stack.call_started` | A phone starts a call | Caller, destination, origin |
| `voip_stack.call_received` | The PBX offers a call to an account, or an Automation contact is requested | Caller, destination, origin |
| `voip_stack.route_requested` | Before the initial destination rings | Caller, destination, origin |
| `voip_stack.call_unanswered` | The destination is still ringing after a duration | Destination and `for` |
| `voip_stack.call_connected` | The call becomes connected | Caller, destination, origin |
| `voip_stack.call_ended` | The call ends | Destination, outcome and optional reason |
| `voip_stack.dtmf_received` | A caller or called party presses a key | Caller, destination, key and source side |
| `voip_stack.call_picked_up` | A pickup has committed to its receiving participant | Caller, destination and account filters |
| `voip_stack.phone_state_changed` | The selected phone's committed state changes | Phone, optional From and To |
| `voip_stack.mailbox_changed` | The selected phone's mailbox counts or settings change | Phone |
| `voip_stack.voicemail_received` | A saved voicemail recording is ready | Optional Mailbox |

**Call received** does not wait for a phone to report that it is ringing. It
also runs when the phone answers immediately or sends early media. Account
filters follow the receiving account, including members reached through a
group or an incoming trunk. A group destination filter runs once for that
group offer; an account filter runs for that receiving member.

The initial routing trigger is for a quick decision. A matching native trigger
activates the existing decision window automatically; new automations do not
need the older automation-routing switch. For a greeting, input menu or other
longer sequence, route to an **Automation contact** instead.

An Automation menu handles input after initial routing. Its explicit forward
uses the collected destination and does not silently replace an unknown
extension with another phone.

### Use the data a trigger passes to your automation

Every native call trigger hands the automation a description of the call:
who is calling, what they dialed, which line it came in on, and more. Use it in
any later step that accepts a template, for example a notification message:

```yaml
message: "{{ trigger.call.caller }} is calling {{ trigger.call.callee }}"
```

To see the real values for your own calls, make a test call, open the
automation's **Traces**, select the trigger and choose **Changed variables**.

These fields are the useful ones for ordinary automations. A field that does
not apply to a call is empty or absent, so write
`{{ trigger.call.called_number | default('', true) }}` when it is optional.

| Field in `trigger.call` | What it tells you | Example |
| --- | --- | --- |
| `caller` | Name to show for the caller | `Front door` |
| `caller_number` | Caller's number on an outside call. On an internal call, the SIP username | `+390212345678` |
| `caller_name` | Name sent by the calling phone or provider | `Front door` |
| `source_account_username` | SIP account that is calling. Absent on an outside call | `frontdoor` |
| `original_caller_account_username` | SIP account verified when the call first entered, kept after forwarding | `frontdoor` |
| `callee` | Current destination: a contact, account or group | `Welcome` |
| `dest_account_username` | SIP account receiving this call | `kitchen` |
| `dialed_target` | Destination requested for this step of the call | `Welcome` |
| `called_number` | Number that was called. On an outside call it is your own number, kept after forwarding | `0550000007` |
| `ingress` | `extension` for an internal call, `trunk` for an outside line | `trunk` |
| `inbound_trunk_name`, `inbound_trunk_id` | Line that received the call. Compare the ID, show the name | `Office line` |
| `route_kind` | How the call is being delivered, for example `direct`, `group`, `automation` or `voicemail` | `direct` |
| `outbound_trunk_name`, `outbound_trunk_id` | Line the call goes out on. Not included when the call stays internal | `Office line` |
| `offered_group` | Ring group that is offering the call to this account | `Incoming team` |
| `queue_id`, `queue_exit_reason` | Queue the caller left, and why | `queue_timeout` |
| `answered_by` | Who answered, once somebody has | `Kitchen` |
| `state` | Call state at this moment | `ringing` |
| `route_history` | Routing steps in order. A failed phone attempt can appear as `action: attempt` with its `reason`. An attempt does not count as another forward. | |
| `call_id`, `generation` | Identity of this call. VoIP actions use it automatically | |

Some triggers add their own data:

| Trigger | Extra data |
| --- | --- |
| VoIP call ended | `trigger.call.type` is `ended`, `missed` or `failed`. `trigger.call.reason` is one of the [end reasons](TERMINAL_CAUSES.md). `trigger.call.duration_seconds` is present only if the call was answered |
| VoIP call keypad digit received | `trigger.call.digit` is the key, `trigger.call.source_leg` is `caller` or `callee`, `trigger.call.source` is the name of who pressed it |
| VoIP call destination requested | `trigger.call.default_destination` is where the call goes if your automation does not choose |
| Phone state changed | `trigger.phone` and `trigger.previous` describe the phone now and before. `trigger.call` is present when a call caused the change |
| Phone mailbox changed | `trigger.phone.mailbox.new` and `trigger.phone.mailbox.old` count unread and read messages. `trigger.previous.mailbox` has the earlier counts |
| Voicemail received | `trigger.voicemail` has `caller`, `duration` in seconds, `partial`, `mailbox_id`, `message_id`, `file_path` and `media_source_id` |

`trigger.phone` contains `name`, `extension`, `account_username`, `state`,
`availability`, `dnd`, `queues`, `ring_group`, `calls` and `mailbox`.

The caller's name and number come from the calling side and can be forged on an
outside line. To open a gate or unlock a door, check the
`original_caller_account` filter or ask for a PIN.

### Narrow a trigger with its options

Leave every option empty to react to all calls. Options you fill in must all
match. They are in the trigger's own form, so no template is needed.

| Option in the editor | YAML | Use it for |
| --- | --- | --- |
| Automation contact device | `destination_device` | Calls to one Automation contact |
| Automation contact call event | `destination_entity` | The same, choosing its event entity |
| Caller account | `caller_account` | Calls made by one SIP account |
| Receiving account | `destination_account` | Calls offered to one SIP account, also through a group |
| Original authenticated SIP account | `original_caller_account` | A trusted internal phone, even after forwarding |
| Caller name or alias, Destination name or alias | `caller`, `destination` | A name, number or extension |
| Caller telephone number, Called telephone number | `caller_number`, `destination_number` | One telephone number |
| Caller extension, Destination extension | `caller_extension`, `destination_extension` | One extension |
| Caller value matching, Destination value matching | `caller_match`, `destination_match` | `exact`, `prefix`, `range` or `pattern` |
| Last caller number in range, Last destination number in range | `caller_range_end`, `destination_range_end` | End of a `range` |
| Call origin | `ingress` | Only internal or only outside calls |
| SIP trunk | `trunk` | Calls that arrived on one line |
| Called number | `called_number` | One of your outside numbers |
| Reason for leaving the queue | `queue_exit_reason` | Callers sent on by a queue |
| Call outcome, End reason | `outcome`, `reason` | Only missed calls, or one end reason |
| Keypad digit, Who pressed the key | `digit`, `source_leg` | One key from one side of the call |
| Time without an answer | `for` | How long the phone must ring. Leave it empty to use the phone's own ringing time |
| Routing priority | `priority` | Which routing rule wins between equally specific ones |
| Phone | `phone` | The phone to watch, for its state or mailbox |
| From, To | `from`, `to` | One change of state, such as `ringing` to `idle` |
| Mailbox | `mailbox` | New messages for one account |

In YAML, `inbound_trunk_id` and `outbound_trunk_id` also accept a line's ID.
The second matches only calls that go out on that line, never an internal call.

The device and event entity options, **Original authenticated SIP account** and
**Reason for leaving the queue** belong to **VoIP call received**. The editor
shows only the options each trigger accepts.

For example, this trigger runs only for outside callers whose number starts
with `+39055`:

```yaml
triggers:
  - trigger: voip_stack.call_received
    options:
      ingress: trunk
      caller_number: "+39055"
      caller_match: prefix
```

## Choose conditions without writing templates

Use normal HA conditions for time, presence, calendars and alarms. VoIP Stack
also offers conditions for the triggering call:

| Condition in the editor | Use it for |
| --- | --- |
| Call is in a state | Check whether this call is still ringing or is connected |
| Call is from | Choose internal or trunk calls and optionally select the original authenticated SIP account or incoming line |
| Queue exit reason matches | Branch on the reason a queue sent the caller to this Automation contact |
| Phone is available | Check a named phone's availability, DND setting and whether it already has a call |
| Caller keypad input matches | Choose a menu branch after Wait for keypad input |
| Phone is in state | Read the selected phone's current state |
| Phone has a ringing call | Check whether a call is available for pickup |
| Phone has voicemail | Check for unread messages, or all messages when **Unread messages only** is off |

Caller, Destination and Call origin can usually be set directly in the trigger.
Use a condition when you need to choose between actions inside an execution.
For example, a **Choose** block can send local callers to reception and trunk
callers to a greeting, without duplicating the whole automation.

In **Call is from**, select an internal origin and the **Original authenticated
SIP account** device for a trusted extension. A trunk caller displaying the
same number cannot match that branch. For outside calls choose a trunk origin
and optionally select its **SIP trunk** device. Both selectors follow the
original ingress through an intervening menu.

Use **Queue exit reason matches** in the same **Choose** block to distinguish
a timeout from a keypad exit or an empty queue. A direct call to the menu has
no queue exit reason. This example matches only the queue timeout branch.

```yaml
condition: voip_stack.is_queue_exit_reason
options:
  queue_exit_reason: queue_timeout
```

These condition snippets use the same native conditions as the visual editor.
For example, check that the triggering call is connected before continuing:

```yaml
condition: voip_stack.is_call_state
options:
  state: in_call
```

After the default wait, match a complete choice, including one ended by a pause:

```yaml
condition: voip_stack.is_dtmf_result
options:
  status: completed
  digits: "1"
```

Handle an input wait that expired without any digits:

```yaml
condition: voip_stack.is_dtmf_result
options:
  status: timeout
  digits: ""
```

A timeout can also contain partial digits. The complete mixed-menu recipe below
checks the collected number independently of its completion status, so both
`#` and an inter-digit timeout can select the same destination.

**Input collection completed** matches either existing result, `received` or
`timeout`, while checking the complete string. It does not add a response
status. Existing conditions that omit Result still default to Digits received.

Phone availability is different from browser media readiness and a no-answer
timer. An enabled account needs a valid SIP registration or a live associated
HA document. A saved card selection alone does not keep a closed browser
available. Availability does not prove that the receiving browser can play or
capture audio. A present client that does not answer reaches the no-answer
policy; an account with no receiving client follows its unavailable policy. See
[account availability](USER_GUIDE.md#account-availability-and-closed-browsers).

In a [single-key menu](USER_GUIDE.md#build-a-keypad-menu), set **Maximum digits**
to `1` in the preceding **Wait for keypad input** action. In **Choose**, use
**Input collection completed** and set **Expected digits** to `1` to match
the first menu choice.

<img src="images/automation-keypad-condition.png" width="390" alt="Input collection completed with Expected digits set to 1.">

## Phone and mailbox observations

Use **Phone state changed** for a selected phone's transitions between `idle`,
`unavailable`, `calling`, `ringing`, `in_call` and `held`. **From** and **To** are
optional filters. The native trigger is `voip_stack.phone_state_changed` with
`options.phone`, plus optional `options.from` and `options.to`.

**Phone mailbox changed**, `voip_stack.mailbox_changed`, also selects
`options.phone`. It observes the mailbox projection, including messages read or
deleted; it does not mean that a new recording arrived. Both triggers expose
`trigger.phone` and `trigger.previous`. A phone-state transition can also carry
`trigger.call` for that occurrence. Availability changes can have no call, and a
mailbox observation does not take control of an unrelated active conversation.

**Call picked up**, `voip_stack.call_picked_up`, describes a successful committed
pickup. It exposes the ordinary call-trigger fields under `trigger.call` and
uses their caller/destination/account filters. A pickup request or a recovering
phone merely ringing has not completed that occurrence.

The native conditions `voip_stack.is_phone_state` and
`voip_stack.has_ringing_call` take `options.phone`; the first also requires
`options.state`. `voip_stack.has_voicemail` takes `options.phone` and an optional
`options.unread_only`, which defaults to `true`. These conditions read existing
state and allocate no call or media. Use **Phone is available** when availability,
DND and busy policy are the question, rather than testing only a state label.

For a complete editor walkthrough that picks up the triggering ringing call,
see [recover a ringing call](USER_GUIDE.md#recover-a-ringing-call-from-an-automation).
For a newly saved recording use **Voicemail received** and the recipe below.

## Turn a saved voicemail into a notification

Enable the receiving phone's mailbox and its desired no-answer rule first.
Configure an HA speech-to-text provider and choose a supported language. The
provider must accept the integration's 16 kHz, mono, 16-bit PCM transcription
stream; a configured TTS voice alone is not an STT provider.

In the ordinary automation editor:

1. Choose **Voicemail received**. Leave **Mailbox** empty for all mailboxes or
   select the intended SIP account.
2. Add **Transcribe voicemail**, select the installed **Speech-to-text entity**
   and its **Language**, and set the action's response variable to `transcript`.
   Leave Mailbox and Message ID unset: the trigger already selects that saved
   message for this execution.
3. Add **Persistent notification: Create**. Use `{{ transcript.text }}` as the
   message and, optionally, `Voicemail from {{ transcript.caller }}` as its title.
4. Use **Parallel** mode when separate messages may be processed together.
   Test by leaving a voicemail; **Run actions** has no received-message context.

**Voicemail received** runs after the archive writer has finalized the recording.
`trigger.voicemail` contains `mailbox_id`, `message_id`, `caller`, `duration`,
`partial`, `file_path` and `media_source_id`. It has no ready-made transcript.
The Transcribe action returns `text`, `language`, `caller`, `mailbox_id` and
`message_id` only after the selected provider finishes successfully. Concurrent
triggered executions keep their own message selection.

The recording and unread status remain unchanged. An unavailable or incompatible
provider, an unsupported language, timeout or provider failure produces an action
error while preserving the message. An independently run transcription must
select both Mailbox and Message ID. The [complete YAML and provider requirements](VOICEMAIL.md#optional-transcription)
use the same native trigger and action; no separate event listener or transcript
store is needed.

## Understand the time limits

| Setting | Meaning |
| --- | --- |
| Time without an answer | How long this destination must ring before the trigger fires |
| Wait for an automation | Maximum wait for a contact to be taken into control, default 30 seconds |
| Maximum announcement duration | Browser readiness, TTS generation and transmission together, default 120 seconds, under Time limits |
| Total waiting limit | Keypad input after answering, including the prompt and the pauses between digits, default 10 seconds |
| Wait without answering | Ringing wait before answering, default 60 seconds |

After a native automation takes control of a contact, its HA waits belong to
that execution. Successful completion ends the call if it was not forwarded.
An error uses the contact's fallback destination or ends the call. The older
explicit-event API retains its inactivity behavior between actions.

Every example below is an ordinary automation. Replace example phonebook names,
TTS providers and HA entities with your own. No blueprint import is required.

## Override the initial destination

### Overlapping routing rules

Every matching native `voip_stack.route_requested` automation runs its normal
Home Assistant conditions and actions. Its `select_inbound_destination`,
`forward` or `route` action submits a choice to that call's existing initial
decision window. A rule whose condition is false, or an automation that only
records a notification, does not take ownership of routing.

When multiple rules submit choices, the PBX compares their trigger filters in
this order:

1. Destination specificity: exact account, device, entity, number or alias;
   then prefix (longer first); then numeric range (narrower first); then
   regular expression; then no destination filter. A one-number range is
   exact.
2. Caller specificity, using the same exact, prefix, range and pattern order.
3. Additional matching scope filters, such as origin and incoming line.
4. The trigger's optional `priority`, with higher numbers first. The default
   is `0`; the supported range is `-1000` to `1000`.

An arbitrary regular expression is not ranked by its text length. If two
overlapping patterns have the same other filters, give them different
priorities or use one automation with **Choose**. Equal-ranked proposals for
the same destination and options are accepted once. Conflicting choices at
the same rank reject the call with `ambiguous_destination` (SIP `485`) before
any proposed destination rings. This includes choosing different outgoing
lines for the same destination. Open **Settings > System > Repairs** to see
the names and entity IDs of the conflicting automations. Only the highest
ranked rules that submitted choices are listed. Give the intended rule a
higher priority before testing the door station again. The offline fallback
applies after selecting a route, so it cannot resolve a tie.

A lower-ranked proposal waits while a higher-ranked rule is still evaluating
its conditions. If that rule finishes without proposing a route, the lower
choice can proceed immediately. The existing **1.5-second decision window**
remains the limit: at its deadline the best proposal already received wins;
with no proposal, the normal configured fallback continues. Notification
actions may finish afterward, but a late routing choice from that execution
cannot replace the selected route. Keep long waits and media actions outside
the initial routing decision.

For example, an exact `destination_extension: "123"` rule is considered before
a generic `destination_number: "[0-9]+"` pattern, independently of automation
attachment order or action scheduling. Native routing automations are explicit
overrides of the default directory route; without a submitted override, the
normal exact-extension and configured-route precedence still applies.

This proposal ordering is specific to native `route_requested` triggers.
If you also enabled routing through the call event on a line, that automation
can still choose a destination when none of the native rules does. It has
the remainder of the original decision window. A native rule that only
sends a notification leaves that window open.

### Route a door phone to P4 when home, otherwise use the default phone

Suppose `Front Door` normally calls `Home phone`. When Alex is home the call must
ring `Waveshare P4 Touch`; when he is away it must ring the original `Home phone`
phone. The cleanest implementation selects the destination before either phone
starts ringing:

```yaml
alias: VoIP - Front Door to P4 when home, otherwise Home phone
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
  options:
    caller: Front Door
actions:
- if:
  - condition: state
    entity_id: person.alex
    state: home
  then:
  - action: voip_stack.select_inbound_destination
    data:
      destination: Waveshare P4 Touch
  else:
  - action: voip_stack.select_inbound_destination
    data:
      destination: Home phone
```

Replace the caller, destinations and person entity with values from the actual
installation. If the automation does not match, the configured fallback route
continues normally. Use this initial decision when Home phone must not ring first.

If Home phone must ring before the call is moved, use **VoIP call unanswered**
with Home phone as Destination and use `voip_stack.forward`. With `on_failure: resume`, Home phone
resumes ringing if P4 is unavailable:

```yaml
alias: VoIP - Move unanswered Home phone call to P4 when home
mode: parallel
max: 10
triggers:
- trigger: voip_stack.call_unanswered
  options:
    destination: Home phone
    caller: Front Door
    for: 00:00:15
conditions:
- condition: state
  entity_id: person.alex
  state: home
actions:
- action: voip_stack.forward
  data:
    destination: Waveshare P4 Touch
    on_failure: resume
```

This complete automation routes a trunk call to `Waveshare S3 Audio` before
the fallback destination. It uses the native VoIP trigger,
so it needs no Jinja, Call-ID or helper timer:

```yaml
alias: VoIP - Route incoming call to WS3
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
  options:
    ingress: trunk
actions:
- action: voip_stack.select_inbound_destination
  data:
    destination: Waveshare S3 Audio
```

Use ordinary Home Assistant conditions between the trigger and action for
presence, time, alarm mode or any other entity. For example, a state condition
can route to an indoor ESP only while someone is home. If the condition is
false, no action runs and the default target takes over when the short decision
window expires.

### Route a known caller according to presence

This example uses only native Home Assistant conditions. Calls from
extension `426` of another PBX ring the kitchen ESP while Alex is home; every other state,
including `not_home` or another HA zone, routes the call to extension `667`
(`Test`). Other callers do not match the automation and continue to the trunk's
configured fallback destination.

```yaml
alias: VoIP - Route 426 according to Alex presence
description: Route one known trunk caller to WS3 at home, otherwise Test.
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
  options:
    ingress: trunk
    caller: '426'
actions:
- if:
  - condition: state
    entity_id: person.alex
    state: home
  then:
  - action: voip_stack.select_inbound_destination
    data:
      destination: Waveshare S3 Audio
  else:
  - action: voip_stack.select_inbound_destination
    data:
      destination: '667'
```

The `caller` value is the resolved name or number shown by
`event.voip_stack_call`; replace `426` with the exact value exposed by your
caller. The destinations may likewise be phonebook names, extensions, groups,
registered SIP phones or Assist.

### Route only provider/PBX trunk calls to a ring group

`route_requested` may also describe an HA-owned extension call. Filter on the
stable `ingress` attribute when an automation must affect only calls entering
from the configured provider/PBX trunk:

```yaml
alias: VoIP - Inbound trunk to Home ring group
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
  options:
    ingress: trunk
actions:
- action: voip_stack.select_inbound_destination
  data:
    destination: Home ring group
```

Use `ingress: extension` for calls originating from a local ESP, browser phone or
registered SIP endpoint. Do not filter on `scope`: scope identifies the
internal state owner, while `ingress`/`origin` describe where the call entered
the PBX. A ring group uses normal PBX semantics: eligible members ring, the
first answer wins, losing legs are cancelled, and the caller is excluded when
it is itself a member of the destination group.

`select_inbound_destination` chooses the initial route. In native VoIP
automations, `forward` also delegates to that initial decision when appropriate.
Both use the triggering call, including when several calls arrive together.
If the automation makes no selection, the configured phonebook fallback wins.

## Forward an unanswered HA call to Assist

![Illustration of Assist handling an unanswered doorbell call](images/assist-unanswered-doorbell.png)

Use **VoIP call unanswered**, select `Home phone` as the destination and choose the
ringing duration. The wait stops if Home phone answers or the call moves elsewhere:

```yaml
alias: VoIP - HA unanswered to Assist
mode: parallel
max: 10
triggers:
- trigger: voip_stack.call_unanswered
  options:
    destination: Home phone
    for: 00:00:30
    ingress: trunk
actions:
- action: voip_stack.forward
  data:
    destination: '1666'
    on_failure: resume
```

Keep `ingress: trunk` when only provider/PBX calls should fall through to
Assist. Remove that filter to include local calls. Replace `1666` with your
Assist extension. The original call remains open while VoIP Stack cancels the
replaced ringing leg and delivers the call to Assist.

Each execution retains its own call. No Call-ID is needed when several phones
or callers use the same automation.

Logical ringing is independent from browser connectivity. A browser client
that belongs to a ring group is allowed to enter `ringing` while its
connectivity entity says `Disconnected`; no physical card rings, but state
timers and missed-call automations still run. Opening the matching card during
that window makes the call answerable. DND and administratively disabled phones
are not ring candidates.

For example, the `Home phone` can fall through to the `Kitchen tablet` without
matching caller names or inspecting the global event stream:

```yaml
alias: VoIP - Home phone unanswered to Kitchen tablet
mode: parallel
max: 10
triggers:
- trigger: voip_stack.call_unanswered
  options:
    destination: Home phone
    for: 00:00:30
    ingress: trunk
actions:
- action: voip_stack.forward
  data:
    destination: Kitchen tablet
    on_failure: resume
```

## Common automation recipes

Keep the initial destination decision and later call handling separate. These
are the most common patterns. Complete copyable examples follow the table:

| Goal | Trigger/condition | Action |
| --- | --- | --- |
| Ring the whole house for an external call | Aggregate `route_requested` with `ingress: trunk` | `select_inbound_destination` to a ring group |
| Route differently when nobody is home | Same initial event plus a normal person/presence state condition | Select an ESP, SIP account, Assist or another group; otherwise let the configured fallback run |
| Use an office-hours destination | Same initial event plus a time condition | Select Reception during opening hours; allow the fallback or select Assist outside them |
| Send an unanswered room phone elsewhere | **VoIP call unanswered** for that phone, with **Time without an answer** | `forward` to another room, group or Assist |
| Notify on a no-answer timeout | **VoIP call ended** for that phone, with **Call outcome** set to **Missed** | Send a normal HA notification; no routing action is required |
| React to keypad input during a connected call | **VoIP call keypad digit received**, filtered by key and by who pressed it | Run a gate, light or other HA action |

Initial routing and menu input have separate owners. A matching routing
automation selects the initial destination; a later Automation contact can
collect digits and forward its own call. A false routing condition should
normally perform no action: after the short decision window, VoIP Stack follows
the configured destination transparently.

### Route to reception during office hours

In the automation editor, choose **VoIP call destination requested**.
Set **Call origin** to incoming trunk calls. Add a time condition for
Monday through Friday, 08:30 to 18:00. Choose **Select inbound call destination**
and select **Reception**. In the action menu, rename this step to **Ring Reception**
so the destination is visible with the action collapsed. Save, then call inside
and outside that time window.

For a doorbell on a local SIP account, use **Caller account** instead of the
trunk filter. Choose the doorbell and set the destination to the phone that
should ring during those hours. To let visitors leave a message immediately,
choose **Voicemail for Office** under **Destination**. To use the mailbox
only when the selected phone is offline, choose it under **Options > Fallback
destination if offline** and leave **Use the original destination if offline**
off. Office must have voicemail enabled.

For a single office phone that can go offline, enable **Use the original
destination if offline** or choose a specific fallback destination. Leave both
empty to keep the current failure behavior. This is a pre-ring check. Use
the account's busy and no-answer rules for calls that reach the phone.

<img src="images/destination-offline-fallback.png" width="480" alt="Select inbound call destination with Tablet chosen and Use the original destination if offline turned on"/>

This automation affects only calls entering from the provider/PBX trunk. During
office hours it selects `Reception`; outside those hours it performs no action,
so the trunk's configured fallback continues normally:

```yaml
alias: VoIP - Trunk calls to Reception during office hours
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
  options:
    ingress: trunk
conditions:
- condition: time
  after: 08:30:00
  before: '18:00:00'
  weekday:
  - mon
  - tue
  - wed
  - thu
  - fri
actions:
- action: voip_stack.select_inbound_destination
  data:
    destination: Reception
```

To send out-of-hours calls to Assist instead, configure Assist as the normal
trunk fallback. This keeps one clear routing authority and avoids duplicating
the same schedule in two automation branches.

### Prefer an available phone

```yaml
alias: VoIP - Prefer P4 when online
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
actions:
- if:
  - condition: state
    entity_id: binary_sensor.p4_connectivity
    state: 'on'
  then:
  - action: voip_stack.select_inbound_destination
    data:
      destination: P4
  else:
  - action: voip_stack.select_inbound_destination
    data:
      destination: Home phone
```

### Route holidays to Assist

Calendar, alarm and presence checks do not require PBX-specific syntax. This
example routes to Assist only while the holiday calendar is active. Otherwise
it performs no action and the configured fallback remains authoritative:

```yaml
alias: VoIP - Holiday calls to Assist
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
conditions:
- condition: state
  entity_id: calendar.company_holidays
  state: 'on'
actions:
- action: voip_stack.select_inbound_destination
  data:
    destination: Assist
```

### Send department calls to the person on call

The Accounting number reaches a queue during the day. When nobody is logged in
to the queue, a calendar decides who answers. The person's softphone rings with
the caller's original name and number. If it is offline, the call goes to their
mobile. If nobody can take it, the caller reaches a colleague or a mailbox.

| Step | Where to set it | Example |
| --- | --- | --- |
| 1. Take one number out of the block | Trunk > **Incoming calls** > **Exact incoming numbers** | `00990044` to **Accounting**. The other numbers still reach their [extensions](INBOUND_NUMBERS.md#set-up-direct-dial-numbers-in-the-editor) |
| 2. Leave the queue when nobody is logged in | Queue **Accounting** | **Allow callers to join**: **At least one logged-in operator**. **Destination when entry fails**: **On call** |
| 3. Create the contact that starts the automation | **VoIP Stack** > **Add call destination** > **Automation** | Name **On call**, **Wait for an automation** `5` seconds, and a colleague or `voicemail+400` under **Destination if not handled** |
| 4. Plan the shifts | A Home Assistant calendar such as **Local calendar** | One event per shift, for example 18:00 to 08:00 the next day. Its title is the full phonebook name of the person's account, such as `Alex`, or its extension |
| 5. Reach the person away from their phone | Alex's SIP account > **Incoming calls** | **If unavailable**: Alex's [mobile](PHONE_ROUTING.md#forward-direct-calls-to-a-linked-mobile). Select it under **If unanswered** too if the mobile should ring after the softphone |
| 6. Show the original caller on the mobile | Outgoing trunk > **Outgoing caller identity** | **Caller identity** |

<img src="images/calendar-on-call.png" width="760" alt="One evening shift per day in a Home Assistant calendar, with the name of the person on call as the title">

Then create this automation:

```yaml
alias: VoIP - Call the person on call
mode: parallel
max: 10
triggers:
- trigger: voip_stack.call_received
  options:
    destination: On call
conditions:
- condition: state
  entity_id: calendar.on_call
  state: 'on'
actions:
- action: voip_stack.forward
  data:
    destination: '{{ state_attr(''calendar.on_call'', ''message'') }}'
    ringing_timeout: 25
```

The calendar is `on` during an event, and its `message` attribute holds the
event's title. Keep the condition: outside a shift, `message` already shows the
next event. Capital letters in the title make no difference, but a first name alone does not
find `Alex Rossi`. Avoid overlapping
shifts, because the calendar entity shows only one event at a time.

| Situation | Result |
| --- | --- |
| Somebody is logged in to Accounting | The queue handles the call |
| Nobody is logged in, Alex is on call and online | Alex's softphone rings with the caller's name and number |
| Alex is offline | Alex's mobile rings |
| Alex has Do not disturb on | The destination under **When busy or Do not disturb** in Alex's account, such as voicemail or the mobile. Without a rule, the fallback of **On call** |
| Alex or the mobile is busy, declines or does not answer | The fallback of **On call**, as soon as the last attempt fails |
| No shift, or a title that matches no phonebook name | The fallback of **On call** |

- **A colleague is logged in but does not answer:** select **On call** under
  **Fallback after maximum wait** in the queue as well.
- **No template:** with a few people, add one **If-then** per person. Check that
  the calendar's `message` attribute is `Alex`, then forward to **Alex**.
- **Caller number on the mobile:** the provider can refuse or replace a number
  that is not yours. Make a test call before relying on it. See
  [caller identity](TRUNK_CALLER_IDENTITY.md).
- **Mobile voicemail:** if the mobile operator's voicemail answers, the call
  counts as answered and the fallback does not start.

### Reject calls while the alarm is triggered

Decline the triggering call while the alarm is active. A delayed action
cannot reject a different, newer call:

```yaml
alias: VoIP - Reject calls while alarm is triggered
mode: parallel
max: 10
triggers:
- trigger: voip_stack.route_requested
conditions:
- condition: state
  entity_id: alarm_control_panel.home
  state: triggered
actions:
- action: voip_stack.route
  data:
    action: decline
```

### Notify a no-answer timeout

Select the intended phone in Destination. This example sends one notification
when `Home phone` rings until its time limit and the call ends unanswered.

```yaml
alias: VoIP - Notify Home phone no-answer timeout
mode: parallel
max: 10
triggers:
- trigger: voip_stack.call_ended
  options:
    destination: Home phone
    outcome: missed
actions:
- action: notify.mobile_app_your_phone
  data:
    title: Missed VoIP call
    message: Missed call from {{ trigger.call.caller or 'Unknown caller'
      }}
```

The `missed` event carries `reason: no_answer` when the ringing limit expires
without an answer. If a menu already answered and then forwarded the caller
to a phone that rang out, the call can end with the same reason and an
`ended` event. Its `duration_seconds` records the time since the first answer,
even when that rounds to zero.

If the caller hangs up before the ringing limit, the Event Entity emits
`ended`. The Logbook still presents that unanswered incoming call as missed.

### Forward an unanswered call to a mobile number

First create a phonebook contact containing only the public number. Run this
once from **Developer tools > Actions**, or create the same contact through
your own provisioning automation:

```yaml
action: voip_stack.add_contact
data:
  name: Alex mobile
  number: '+1234567890'
```

Then forward the still-ringing `Home phone` call after ten seconds:

```yaml
alias: VoIP - Home phone unanswered to Alex mobile
mode: parallel
max: 10
triggers:
- trigger: voip_stack.call_unanswered
  options:
    destination: Home phone
    for: 00:00:10
    ingress: trunk
actions:
- action: voip_stack.forward
  data:
    destination: Alex mobile
    on_failure: resume
```

This requires a selected available SIP trunk able to dial the public number:
a usable registration for a registered line, or a configured static route. It
creates an ordinary external telephone call, not a Companion-app VoIP channel. `on_failure: resume` leaves the original call available if the
trunk call cannot be started. Remove the `ingress: trunk` condition if local
extension calls should use the same fallback.

### Transfer a connected call

Forwarding changes a destination while HA owns routing. Transfer asks the SIP
peer to move an established call using REFER. For example, a receptionist can
press `9` to transfer the current call. The native trigger supplies the call ID:

```yaml
alias: VoIP - Transfer Home phone to Reception
mode: parallel
triggers:
- trigger: voip_stack.dtmf_received
  options:
    destination: Home phone
    digit: '9'
    source_leg: callee
actions:
- action: voip_stack.transfer
  data:
    destination: Reception
```

A confirmed successful transfer ends the original HA call. If the peer rejects
the transfer, the original call stays active. No extra Hangup action is needed.

For an attended transfer, pass the consultation call as `replaces_call_id`:

```yaml
action: voip_stack.transfer
data:
  call_id: '{{ states(''input_text.original_call_id'') }}'
  destination: Reception
  replaces_call_id: '{{ states(''input_text.consultation_call_id'') }}'
```

### Set DND from occupancy

```yaml
alias: VoIP - Home phone DND follows occupancy
mode: restart
triggers:
- trigger: state
  entity_id: zone.home
actions:
- if:
  - condition: numeric_state
    entity_id: zone.home
    above: 0
  then:
  - action: voip_stack.set_dnd
    data:
      device_id: <home_phone_device_id>
      dnd: false
  else:
  - action: voip_stack.set_dnd
    data:
      device_id: <home_phone_device_id>
      dnd: true
```

### Pause media during a call

This recipe changes only ordinary HA media state. The PBX remains the owner of
the call lifecycle:

```yaml
alias: VoIP - Pause living-room media during calls
mode: restart
triggers:
- trigger: voip_stack.call_received
  options:
    destination: Home phone
- trigger: voip_stack.call_connected
  options:
    destination: Home phone
actions:
- action: media_player.media_pause
  target:
    entity_id: media_player.living_room
```

### Start a scheduled P4 video call

```yaml
alias: VoIP - Scheduled P4 video check-in
triggers:
- trigger: time
  at: '18:00:00'
actions:
- action: voip_stack.call
  data:
    device_id: <p4_phone_device_id>
    destination: Home phone
    send_video: true
```

## Doorbell recipes

Choose the example that fits your call path. The missing-call check expects
a direct offer to a receiving SIP account. The recorded response uses a
separate Automation contact. A call intentionally sent to that contact
will not ring the receiving account.

### Alert when a button press produces no call

Use [the missing-call automation](../examples/doorbell-missing-call.yaml)
when a door station sends a physical button signal to Home Assistant and
independently calls an internal SIP account.

1. Copy the file into a new automation's YAML editor. Set the physical
   binary sensor that turns on when the button is pressed.
2. In **Call received**, select the door station's SIP account as caller and
   the intended phone's SIP account as destination. The two device entries
   in the example are placeholders. Select the account devices in Home
   Assistant, even when the phone is an ESP.
3. Save and press the button. The example creates a persistent notification
   if no matching offer arrives within ten seconds. Adjust the delay and
   notification text together if your station needs more time.

The latest press starts a fresh window. In [Restart mode](https://www.home-assistant.io/docs/automation/modes/),
a matching offer cancels that window. Only the press branch starts a delay.
The native trigger recognizes the committed call and generation. A previous
offer, its repeated status updates, a forwarded call or a simultaneous
call from another account cannot clear the new window. This example assumes
a dedicated door station. A different direct call between the same two
accounts during that window is indistinguishable from the expected call.
Restarting HA or reloading the automation clears the pending timer.

Test once with the expected call, once with only the button signal and once
with two quick presses. The check observes the offer. It cannot confirm
that a speaker played audio or that somebody answered.

### Play a recorded visitor response

Create an **Automation contact** named `Visitor greeting`. Use a spare
extension for a test and route the door station to that contact when the
recorded response is wanted. Upload a short recording under **Media > My
media**, for example "Please leave your parcel by the door."

Copy [the visitor response](../examples/doorbell-visitor-response.yaml)
into a new automation. In **Play audio to the caller**, choose your recording
with the media picker. The action answers this contact's incoming call
and waits for the transmission to finish. **Hang up** then ends that same
call. Parallel runs keep each visitor's call separate. Use only one
controlling automation for the contact. To take a message instead, replace
the final hangup with **Send call to voicemail** and select the target mailbox.

### Show a separate entrance camera

Paste [the camera and account card](../examples/doorbell-camera-card.yaml)
into a dashboard Manual card. Choose the receiving account's device ID
and replace `camera.front_door` with an available Home Assistant camera.
The [Picture entity card](https://www.home-assistant.io/dashboards/picture-entity/)
shows its own live view when the camera supports streaming.

Enable [Call popups](USER_GUIDE.md#receive-calls-over-other-home-assistant-views)
for that same receiving account on the browser. The popup shares the phone's
existing controls. Minimize it to see the camera on that dashboard. The
separate camera stays in its own card and is never sent to the visitor by
this example. SIP video received from the caller still appears automatically.
**Send Camera** controls only the local browser camera.

## Actionable doorbell notification

Use **VoIP call received** with the receiving account as Destination. The native
HA automation sends a Companion notification even when the app and dashboard
are completely closed. The phone does not need a dashboard open beforehand.

Configure the receiving device once: open [Call popups](USER_GUIDE.md#receive-calls-over-other-home-assistant-views),
choose its existing SIP account, enable **Receive call popups on this device**
and save. The enabled association keeps the account callable after the app or
dashboard closes. A saved card alone does not provide this receiver. The HA
automation below supplies the operating-system notification; the popup preference
does not itself send one or turn Companion into a native SIP phone.

**Home phone** in this recipe must be the same account selected in **Call popups**
on the smartphone that will answer. Select that account as the trigger's
**Destination**, and choose the smartphone's `notify.mobile_app_...` action as
the notification recipient. These are separate choices: the notification service
selects the physical smartphone, while its popup preference selects the receiving
VoIP account. Replace the account, caller filter and notify action with your own.

The primary Answer URL is simply `/?voip_answer=1`. It opens the HA frontend and
answers the incoming call for the associated popup account first. Otherwise, it
uses the unique ringing account among phone cards in the opened page. Two
different ringing accounts are ambiguous, so it does not choose between them.
No fixed dashboard or account parameter is needed for the enabled popup.

The frontend prepares microphone/audio before answering. No mounted card or
pre-opened WebView is required for the popup. Keep microphone permission enabled.
If the mobile system requires another user gesture, tap **Answer** in the popup.
Do not run a separate `voip_stack.answer` automation before its media is ready.

The notification has one **Answer** button. Tapping the notification body opens
HA at `/`. Swiping or dismissing it only removes the notice; it sends no call
command. The waiting call continues until its original no-answer deadline and
configured fallback, such as voicemail or an IVR. Allow enough ringing time for
notification delivery and app startup. Neither the link nor the new document
resets the deadline. The channel is an Android notification category, not a
native telephone-call channel.

Use one automation with two native triggers and **Choose** branches. The Call-ID
is used internally as the notification tag so the ended branch clears the same
notice. Queued mode preserves send/clear order without waiting for the call.
Leave **VoIP call ended** unfiltered: forwarding can change the final destination,
while the Call-ID remains the same. An end event for another call can only clear
that other call's tag, even if this phone never received its notification.

```yaml
alias: VoIP - Actionable doorbell notification
mode: queued
triggers:
- trigger: voip_stack.call_received
  id: ringing
  options:
    destination: Home phone
    caller: Front Door
- trigger: voip_stack.call_ended
  id: ended
actions:
- choose:
  - conditions:
    - condition: trigger
      id: ringing
    sequence:
    - action: notify.mobile_app_your_phone
      data:
        title: 🔔 Front door
        message: Front Door is calling Home phone
        data:
          tag: "{{ 'voip_' ~ trigger.call.call_id }}"
          channel: doorbell
          importance: high
          ttl: 0
          priority: high
          clickAction: /
          url: /
          actions:
          - action: URI
            title: Answer
            uri: /?voip_answer=1
  - conditions:
    - condition: trigger
      id: ended
    sequence:
    - action: notify.mobile_app_your_phone
      data:
        message: clear_notification
        data:
          tag: "{{ 'voip_' ~ trigger.call.call_id }}"
```

Both branches must use the same notify action and tag. `clear_notification`
removes the notice when the call ends, including when it was answered elsewhere
or forwarded before ending. See Companion's [notification clearing](https://companion.home-assistant.io/docs/notifications/notifications-basic/#clearing).

To open an existing phone-card view and select a particular account instead,
replace only the Answer URI with this variant. `voip_account` accepts an account
name or extension; the expression supplies the receiving account's name:

```yaml
uri: "/lovelace/voip?voip_answer=1&voip_account={{ trigger.call.callee | urlencode }}"
```

Change `/lovelace/voip` to your own view. If the link must identify the original
call exactly, optionally append
`&voip_call_id={{ trigger.call.call_id | urlencode }}`. When present, that Call-ID
must still match; a stale exact-call link cannot answer a replacement call.
The simple primary URL selects the current incoming call and has no exact-call
selector. The frontend checks its selected account and call again after media
permission is ready, before asking HA to answer.

The enabled popup association stays saved while the app is closed. Disabling it
removes that closed-app receiver; reconnecting or reloading does not enable it
again. Test this recipe with a real incoming call while the receiving app and
dashboard are closed. **Run actions** does not supply the native call trigger.
The caller's outgoing call must not open an incoming popup on that caller.

To have Assist answer an unanswered call, configure a routing or forwarding
fallback, such as the [unanswered-call recipe](#forward-an-unanswered-ha-call-to-assist).
Dismissing the notification does not bypass that configured policy.

This follows Home Assistant's [actionable notification pattern](https://companion.home-assistant.io/docs/notifications/actionable-notifications/).
The same automation is available in
[`examples/doorbell-automation.yaml`](../examples/doorbell-automation.yaml).

The recording starts with the Companion app closed. **Answer** opens Home Assistant
and the configured global popup answers automatically. Tap the call bar to open
the full popup controls; **Hang up** ends the call. A fixed receiving Dashboard
or SIP account card does not need to be open.

![Answer a VoIP call from a Companion notification](images/mobile-notification-answer.gif)

## Existing event and state automations

### Event entity

Every integration-owned phone Device exposes its own call Event Entity, for
example `event.home_phone_call` or `event.test_call` (the visible/entity names are
localized). It publishes only occurrences involving that phone. Use it for a
doorbell notification, a missed-call log, or behavior specific to one room.

`event.voip_stack_call` remains the aggregate PBX-wide surface and publishes
stateless occurrences for every HA-owned call:

- `route_requested`, `automation_requested`, `account_offered`
- `outgoing_call`, `calling`
- `ringing`, `remote_ringing`, `forwarding`
- `answered`, `connected`, `picked_up`
- `calling_timeout_requested`, `ringing_timeout_requested`
- `dtmf`
- `ended`, `missed`, `failed`, `state_changed`
- `application_occurrence`

Conference room and membership events use `application_occurrence`, with the
specific name such as `conference_participant_joined` in `type`. A member event
includes its committed call state; a room event without a Call-ID does not.
These events do not produce another answered or ended call occurrence.

Existing `event.received` automations remain supported. For new rules, use the
native VoIP triggers shown at the beginning of this guide.
Each occurrence includes call metadata such as caller, callee, direction,
route kind, owner and controllability. The aggregate entity is useful for
initial `route_requested` decisions and advanced inspection; prefer the phone's
own Event Entity for room-specific logic.

### Durable state sensor

Each logical browser/SIP-account phone exposes an enum call-state Sensor Entity.
Each sensor follows only its phone through ringing, bridging and Assist. Its
stable states are:

- `offline`
- `idle`
- `ringing`
- `calling`
- `remote_ringing`
- `connecting`
- `in_call`
- `held`
- `terminating`

Attributes include stable endpoint identity plus active-call `call_id`,
`direction`, `ingress`, `peer_name` and `terminal_reason`. `ingress` is
`trunk` for provider/PBX calls and `extension` for locally originated SIP
calls. Ordinary single-call automations do not need to read these fields.

The phone Device itself is the Home Assistant registry container; entities are
its triggerable state/event surfaces. The per-phone Event Entity, durable
sensor, WebSocket stream and card are all derived from the same backend call
session.

## DTMF during a connected call

An Automation menu and established-call DTMF are separate uses of the same
negotiated keypad input. A menu's **Wait for keypad input** action waits for its
caller's digits. During a connected HA-managed call, each negotiated key can
also emit a scoped `dtmf` occurrence while audio continues.

This supports actions such as opening a gate when the answering participant
presses a key. It does not create a second trunk routing state machine.

### Dial a phonebook extension from a menu

Give the target its real extension, such as `667` for the `Test` SIP account.
Then route the incoming call to the `Welcome` Automation contact and use the
[complete keypad-menu recipe](#build-a-small-keypad-menu). Its forward action
resolves the collected digits through the same directory as an ordinary call.
An optional inter-digit timeout belongs to that wait action, not the trunk.

### See received digits in persistent notifications

Start with a visible test before connecting a keypad action to a gate or lock.
Create an ordinary automation with **VoIP call keypad digit received**. Leave
its filters unused for this test. Add **Persistent notification: Create** as
the action, with the following message:

```yaml
alias: VoIP - Show received keypad digits
mode: parallel
max: 20
triggers:
  - trigger: voip_stack.dtmf_received
actions:
  - action: persistent_notification.create
    data:
      title: VoIP keypad test
      message: >-
        Received key: {{ trigger.call.digit }}.
        Caller: {{ trigger.call.caller | default('Unknown', true) }}.
        Destination: {{ trigger.call.callee | default('Unknown', true) }}.
        Pressed by: {{ trigger.call.source_leg }}.
```

Place an HA-managed call and send DTMF from the other phone. Open HA's
**Notifications** panel: each received key creates a separate persistent
notification. Repeated keys remain separate presses, so `1`, `1`, `0`, `0`
should produce four notifications. This example does not send a mobile push
notification and does not operate a device. Disable it after testing if you
do not want a notification for every received key.

The small templates only print information in the message. They do not select
a call or require you to enter its ID. For a real action, replace the
notification with the action you want and restrict the trigger to the intended
caller, receiving phone, key and source side.

### A keypad menu and an in-call key are different

| Goal | Trigger or action to use |
| --- | --- |
| "Press 1 for reception" on an Automation contact | Speak the choices, then **Wait for keypad input**, then **Choose** |
| "Press 5 during this door conversation to open the gate" | **VoIP call keypad digit received**, filtered to key 5 and the intended side |
| Dial an extension after a trunk greeting | Route to an Automation contact, then use the [keypad-menu recipe](#build-a-small-keypad-menu) |

**Wait for keypad input** accepts the caller's input on its Automation contact.
By default it collects a complete sequence, up to 32 digits, and finishes after
a three-second pause. No `#` is required: `1` followed by a pause is `1`, and
`111` followed by a pause is `111`. **Options** lets you change the pause
or maximum length and optionally select an end key. Setting the maximum to one
makes a single-key choice immediate. An explicitly selected end key is excluded
from the result; pressing it before any digits produces an empty string.
The pause returns the existing timeout result with any collected digits.
**Pause between digits** (`inter_digit_timeout`, in seconds) restarts following
each digit. **Optional end key** is a separate choice of `#` or `*`; it is not
another typing timeout. The total `timeout` remains an absolute limit. For an
extension menu, use the [complete Welcome recipe](#build-a-small-keypad-menu).
It forwards collected digits even when the wait ends with `timeout`, so an
inter-digit gap does not discard a valid extension.

The **Caller keypad input matches** condition reads the result of the latest
input wait in this execution. You do not need a response variable for ordinary
menu choices. It does not read the last key from another call.

For the event trigger, **Who pressed the key** distinguishes the caller from
the called party. In a doorphone call, decide explicitly whether the visitor
or the person answering should be allowed to operate the gate. A received digit
alone does not establish that person's identity.

### Open a gate with in-call DTMF

When `Front Door` calls `Home phone`, this example lets the person answering on
`Home phone` press `5` to operate the gate button:

```yaml
alias: VoIP - Open front gate with DTMF 5
mode: parallel
max: 10
triggers:
- trigger: voip_stack.dtmf_received
  options:
    destination: Home phone
    digit: '5'
    source_leg: callee
    caller: Front Door
actions:
- action: button.press
  target:
    entity_id: button.front_gate
```

`source_leg: callee` accepts the key from the receiving Home phone. A key
pressed by the visitor on the caller side does not match this recipe. Replace
the caller and button entities with values from your installation. The event also exposes `callee`, `transport` and `ingress`
for more specific conditions.

Do not treat caller text or a DTMF digit as authentication on an untrusted
network. For locks and gates, restrict SIP access to a trusted LAN, VPN or
authenticated trunk and add any authorization conditions required by the
installation.

## Advanced concurrency controls

Every HA-owned logical call has one owner and a monotonic `revision`. Control
changes such as route selection, destination replacement and ownership handoff
advance the revision even if the visible state string stays the same. Delayed
callbacks cannot restore an older state.

For expert scripts that manage several concurrent calls, `call_id`,
`expected_state` and `expected_sequence` remain accepted. Explicit deadlines
also remain available for multi-stage policies, but they are unnecessary for a
normal no-answer forward.

## Boundaries

- Direct ESP-to-ESP calls remain peer-to-peer and observable only. HA cannot
  redirect media it does not own.
- Initial selection and forward are HA B2BUA routing operations.
  `voip_stack.transfer` is the separate established-call SIP REFER operation.
- Supported signaling includes INVITE, ACK, BYE, CANCEL, REGISTER, OPTIONS,
  authenticated text/plain MESSAGE, SIP INFO DTMF, RTP telephone-event,
  REFER/NOTIFY transfer, presence PUBLISH/SUBSCRIBE/NOTIFY, PRACK/100rel,
  session timers and peer-initiated UPDATE on HA-owned dialogs.
- Offerless re-INVITE uses delayed offer/answer, with the local offer in the
  `200 OK` and the peer answer in ACK.
- Raw internal bus events are implementation plumbing for the Event Entities,
  retained for compatibility. Build new automations from the native VoIP
  triggers and actions above.

## Automation contacts

An automation contact is a named telephone service, not a physical phone.
In the integration, choose **Add call destination**, select **Automation**, enter its
name and optionally a numeric extension. Leave the extension empty to dial
by its phonebook name. It has a native HA **Automation contact** service device
and call event entity, so an incoming trunk destination can select it directly.
It does not create a SIP account, registration or physical phone endpoint.
The contact ID owns this identity; changing its display name preserves the
device and event identity.

For a voice menu, choose the **VoIP call received** trigger. Select
**Automation contact device** or **Automation contact call event**, then add
Speak to the caller, Wait for keypad input and Forward call actions. These
native VoIP triggers bind the actual call token automatically, so the actions
need no manual Call ID. Use only one destination selection: device, entity or
the existing manual destination/account filters.

The contact is therefore a trigger for your automation. Anyone who calls it,
from a phone, a card, an outside line, a group or a queue, starts the
automation. The automation can do anything Home Assistant can do, with or
without answering the caller. It also receives
[the details of the call](#use-the-data-a-trigger-passes-to-your-automation):
who is calling, the number they dialed, the line and the queue they came from.

```yaml
triggers:
  - trigger: voip_stack.call_received
    options:
      destination_entity: event.welcome_call
```

This complete example uses those details. Calling **Welcome** sends a
notification that names the caller and the line, then connects the call:

```yaml
alias: Tell me who is calling Welcome
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination_entity: event.welcome_call
actions:
  - action: persistent_notification.create
    data:
      title: Call for {{ trigger.call.callee }}
      message: >-
        {{ trigger.call.caller | default('Unknown caller', true) }}
        {% if trigger.call.ingress == 'trunk' %}
        from outside, {{ trigger.call.caller_number }},
        on {{ trigger.call.inbound_trunk_name | default('an outside line', true) }}
        {% else %}
        from an internal phone
        {% endif %}
  - action: voip_stack.forward
    data:
      destination: Reception
```

Choose the actual event entity in your automation editor. A generic HA event
entity trigger is useful for observing the contact, but does not bind the VoIP
call context required by those IVR actions. Disabled, deleted or stale device
and entity selections are rejected rather than routed to another destination.

Choose a fallback destination for calls that no automation handles. The examples
below assume your Assist extension is `1666`; use the extension configured in
your own integration. The equivalent provisioning action is:

```yaml
action: voip_stack.add_contact
data:
  name: Welcome
  type: automation
  extension: '666'
  fallback_destination: '1666'
  timeout: 30
```

Omit `extension` to call it by its phonebook name only. The same contact can be
called from an ESP, a browser phone, a registered SIP phone, or selected by its
extension in an explicitly configured Automation menu. It is not an unknown
external number.
Use the call-received trigger for this service, rather than keeping an initial
routing decision open during the greeting.

### Say a greeting, then connect to Assist

Use the [complete greeting-and-forward recipe](#forward-after-the-greeting):
filter **VoIP call received** to `Welcome`, run **Speak to the caller**, then
**Forward call** to your Assist name or extension. The greeting finishes before
forwarding, and the caller remains on the same call.

Assist starts listening without an opening text turn by default. Only
**Provide advanced call details to the assistant** adds the optional initial
call-metadata message. Configure personality and behavior in the conversation
agent, and treat caller metadata as untrusted. See
[callable Assist](USER_GUIDE.md#make-assist-callable).

For a TTS failure to skip straight to Assist, add `continue_on_error: true` to
the TTS action. Otherwise the failed native execution uses the contact's
fallback or ends the call. Hanging up cancels pending audio work.

### Choose a destination with an HA condition

Use HA's **If-then** action in the same automation:

```yaml
actions:
  - if:
      - condition: state
        entity_id: person.receptionist
        state: home
    then:
      - action: voip_stack.forward
        data:
          destination: Reception
    else:
      - action: voip_stack.forward
        data:
          destination: "1666"
```

No greeting is required. An immediate forward can keep the source call ringing
until the selected destination answers. Announcements work on Automation contacts
and on a ringing call that **VoIP call unanswered** [takes over](SERVICES.md#native-call-automations).
They do not interrupt an existing conversation between two people.

Select your actual Assist name or extension; `Assist` is not a universal alias
for every configured pipeline name.

## Say a message and end the call

Create an Automation contact named `Information`. This normal automation says
its message and then ends the call automatically. No explicit hangup action
or call identifier is needed.

```yaml
alias: VoIP - Recorded information
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Information
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      language: en_US
      message: "Our office opens at nine. Thank you for calling."
```

## Build a one-key menu in the editor

For a simple menu, use the normal automation editor from start to finish:

1. Choose **VoIP call received**, with `Welcome` as its Automation contact.
2. Add **Wait for keypad input**. Open **Optional prompt**, select a speech
   provider and enter the greeting. The first key interrupts the greeting.
3. Open **Options** and set **Maximum digits** to 1 for an immediate choice.
4. Add **Choose**. For the first option, select **Caller keypad input matches**,
   choose **Input collection completed**, and enter `1` under **Expected digits**.
5. Add **Forward call** to that option and select `Home`.
6. Add another option for digit `2`, forwarding to `Support`.

Leave response variables empty. The native
condition reads this execution's complete keypad result. No template is needed.
The same configuration in YAML contains no templates:

```yaml
alias: VoIP - Simple Welcome menu
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Welcome
actions:
  - action: voip_stack.wait_for_dtmf
    data:
      tts_entity_id: tts.piper
      language: en_US
      message: "Welcome. Press one for Home or two for Support."
      max_digits: 1
      timeout: 15
  - choose:
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: completed
              digits: "1"
        sequence:
          - action: voip_stack.forward
            data:
              destination: Home
              on_failure: terminate
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: completed
              digits: "2"
        sequence:
          - action: voip_stack.forward
            data:
              destination: Support
              on_failure: terminate
    default:
      - action: voip_stack.tts_say
        data:
          tts_entity_id: tts.piper
          language: en_US
          message: "No valid selection was entered. Goodbye."
```

Replace the TTS provider and destinations with your own. This menu also works
when callers dial Welcome directly. For a PIN, use the native conditions in the
[Welcome and PIN walkthrough](#build-a-welcome-menu-with-a-pin). The next recipe
adds variable-length extension dialing with **Use collected keypad input**.

## Build a small keypad menu

This menu is an ordinary HA automation controlling an Automation contact.
There is no trunk-wide digit collector to enable.

Before adding the automation:

1. In VoIP Stack, choose **Add call destination**, select **Automation**, and name it
   `Welcome`. An optional extension lets internal phones dial the same menu.
2. Select `Welcome` as the named trunk's incoming destination. Existing DID
   rules can instead select it only for the public numbers that need a menu.
3. Create or select the real callable destinations `Reception` and `Support`,
   or replace those names below. Give other receiving accounts their actual
   extensions, for example `667` for Test. Menu choices `1` and `2` take
   precedence over dialing destinations with those exact extension strings.
4. Replace `tts.piper` below with a working TTS entity from your installation.
   Keep one controlling automation for this contact.

An Automation contact has a native HA device and **Call** event entity. In the
**VoIP call received** trigger, choose the `Welcome` device under **Automation
contact device**, or its **Automation contact call event** entity. Either
selection follows the existing contact identity rather than its display name.
Select one method.
The manual **Destination** filter remains available and is used in the portable
YAML below; leave it unset when using the device or event selector.

To produce the greeting in the visual editor, add **Speak to the caller** and
select the provider and message. To use a recorded greeting instead, replace
that action with **Play audio to the caller** and choose an HA media item. Both
answer this call and finish playback before the next action collects digits.

```yaml
alias: VoIP - Welcome extension menu
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Welcome
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      language: en_US
      message: "Welcome. Press one for Reception, two for Support, or enter an extension. Pause for three seconds after your selection."
  - action: voip_stack.wait_for_dtmf
    data:
      timeout: 30
      inter_digit_timeout: 3
      max_digits: 32
      terminator: ""
  - choose:
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: completed
              digits: "1"
        sequence:
          - action: voip_stack.forward
            data:
              destination: Reception
              on_failure: terminate
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: completed
              digits: "2"
        sequence:
          - action: voip_stack.forward
            data:
              destination: Support
              on_failure: terminate
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: completed
              digits: ""
        sequence:
          - action: voip_stack.tts_say
            data:
              tts_entity_id: tts.piper
              language: en_US
              message: "No selection was entered. Please call again."
    default:
      - action: voip_stack.forward
        data:
          use_collected_digits: true
          on_failure: terminate
```

The greeting answers the menu call and completes before input collection.
A three-second gap after the latest digit ends the wait. No end key is
required: `1` followed by a pause selects Reception, `2` followed by a pause
selects Support, and `111` followed by a pause forwards to extension `111`.
The 30-second total limit still applies. Native **Caller keypad input matches**
conditions accept either confirmation or a completed pause. Entering no digits
takes the explicit no-input branch and ends after its message. All other input
uses **Forward call > Use collected keypad input**, with Destination left empty.
No response variable or template is required.

The menu waits for completion before comparing choices. It does not route on
the first digit: `111` remains an extension even though it starts with menu
choice `1`. Tune `inter_digit_timeout` and `timeout` to your callers' needs.
The empty `terminator` disables the end key; set `terminator: "#"` if callers
should also be able to confirm immediately with the hash key.
Keep the gap long enough for the intended users to finish a multi-digit extension.

Forwarding retains the current logical call and uses the normal destination,
availability and authorization rules. It does not create a second incoming
call. An unknown extension is not silently replaced with another destination.
The explicit `on_failure: terminate` ends the menu call if its destination fails.
The native call-received trigger binds each execution to its own call, so the
recipe needs no manually entered Call-ID. Caller hangup cancels the pending
menu work. After forwarding, the established conversation uses the same
negotiated DTMF path for ordinary in-call keys.

In **Forward call**, **Use collected keypad input** reads the complete result
of the last **Wait for keypad input** in this same native call execution.
Leave **Destination** empty when selecting it. Existing explicit destinations
continue to work. Input is not read from a phone sensor or a different call.
A new input wait replaces the previous result. Empty or unavailable input is
rejected before routing, and the original call's generation and permissions
remain in force. The normal destination, outgoing-trunk policy and failure
handling still apply.

Collected input selects local destinations by default. A caller cannot use
this action to select an outgoing trunk directly by entering an external
number, a provider service code or a saved alias that points to that trunk.
This also covers aliases addressed to the configured trunk domain or proxy.
If the menu is deliberately an external dial-out service, enable **Allow
external numbers** (`allow_external_numbers: true`) on that same **Forward
call** action. Existing restrictions on the source phone still apply.

Fixed menu destinations such as Reception keep their ordinary routing.
When a caller selects a local extension or queue, that destination's saved
forwarding and fallback policies continue to work. The option does not filter
keys sent during an established conversation: an account calling an external
IVR through a trunk can still send DTMF to operate that IVR, without enabling
external dial-out on this menu.

![Native Forward call action with Destination empty and Use collected keypad input enabled](images/ivr-collected-input.png)

## Build a welcome menu with a PIN

This alternative Welcome menu offers two choices: **1** forwards the same call
to `Home`; **2** asks for a numeric PIN before opening a demonstration cover in
Home Assistant. It uses native HA actions and conditions with the current call context.
No Jinja expressions or response variables are needed.

Create an **Automation** contact named `Welcome` in the phonebook and select it
as your trunk's incoming destination, or as the destination of the relevant DID
rule. The contact has its own HA device and Call event entity. In the visual
editor, you can select its **Automation contact device** in **VoIP call
received**. The portable YAML below uses **Destination: Welcome** instead;
choose one destination selector. Replace the existing Welcome automation with
this sequence rather than enabling two controlling automations for the contact.

Use your own TTS provider and an existing phone or ring group named `Home`.
For this walkthrough, `cover.voip_demo_gate` must be a lab demonstration cover
with no connection to a physical gate. The example opens only that demo entity.

Save the automation in a YAML file loaded through your HA automation include.
Define `voip_gate_pin` in `secrets.yaml` as a **quoted string of 1 to 32 numeric
digits**, preserving any leading zeros. The `!secret` tag below is resolved when
HA loads that file. It cannot be pasted into the automation editor's YAML view:
the editor does not resolve `!secret` and cannot open an automation file that
contains it. Keep this secret-backed example file-managed. To explore the other
actions in the UI, use an editor-managed demonstration without a secret tag.

```yaml
alias: VoIP - Welcome Home and demo gate
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Welcome
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      language: en_US
      message: "Welcome. Press one to call Home, or two for the demo gate."
  - action: voip_stack.wait_for_dtmf
    data:
      timeout: 15
      max_digits: 1
      terminator: ""
  - choose:
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: received
              digits: "1"
        sequence:
          - action: voip_stack.forward
            data:
              destination: Home
              on_failure: terminate
      - conditions:
          - condition: voip_stack.is_dtmf_result
            options:
              status: received
              digits: "2"
        sequence:
          - action: voip_stack.tts_say
            data:
              tts_entity_id: tts.piper
              language: en_US
              message: "Enter your PIN, then pause for three seconds. You may also press hash if you prefer."
          - action: voip_stack.wait_for_dtmf
            data:
              timeout: 15
              inter_digit_timeout: 3
              max_digits: 32
              terminator: "#"
          - choose:
              - conditions:
                  - condition: voip_stack.is_dtmf_result
                    options:
                      status: completed
                      digits: !secret voip_gate_pin
                  - condition: voip_stack.is_call_state
                    options:
                      state: in_call
                sequence:
                  - action: cover.open_cover
                    target:
                      entity_id: cover.voip_demo_gate
                  - action: voip_stack.tts_say
                    data:
                      tts_entity_id: tts.piper
                      language: en_US
                      message: "The demo gate has been opened. Goodbye."
            default:
              - action: voip_stack.tts_say
                data:
                  tts_entity_id: tts.piper
                  language: en_US
                  message: "The PIN was not accepted. Goodbye."
    default:
      - action: voip_stack.tts_say
        data:
          tts_entity_id: tts.piper
          language: en_US
          message: "No valid selection was entered. Goodbye."
```

In the visual editor, each **Choose** branch uses **Caller keypad input
matches**. Set **Result: Digits received** and **Expected digits: 1** for Home, or
**Expected digits: 2** for the PIN branch. Leave the action's response-variable
field empty. The triggering call and the latest collected input are already
available to these native conditions.

For the PIN, use **Caller keypad input matches**, choose **Input collection
completed**, and enter the expected PIN. This accepts both confirmation with
`#` and completion after the gap. Enter the expected PIN directly for an editor-managed
automation. The file-managed example above instead resolves `!secret` in that
same field. Neither method needs a template or a helper entity.

The first wait collects one key, so `1` or `2` selects its branch immediately.
The PIN wait collects the whole input for up to 15 seconds. `#` confirms early
and is excluded from the returned digits; it is optional because a three-second
gap also completes the wait. A gap or the total deadline returns `status:
timeout` together with any collected digits. The comparison therefore checks
the complete numeric string, without requiring `status: received`. A missing,
shorter, longer or different PIN does not match. There is one attempt per call.

The native **Call is in a state: In call** condition checks the original call
and generation immediately before the cover action. Do not replace it with a
global phone-state sensor: unrelated HA actions need this call-specific check
after a wait. The cover action here is a demonstration, not a physical access
control deployment. After its final message, the Automation contact call ends.
Choice 1 instead transfers ownership to `Home`, so the conversation continues
on the same call; `on_failure: terminate` ends it if forwarding fails.

Three screens show the same setup in Home Assistant. First, choose `Welcome`
where the line asks for the **Incoming call destination**:

<img src="images/welcome-line.png" width="390" alt="The Incoming call destination menu of a phone line, with Welcome at the end of the list">

The automation starts when a call reaches `Welcome`. Select its device in the
**VoIP call received** trigger:

![The VoIP call received trigger with Automation contact device set to Welcome](images/welcome-trigger.png)

Then one condition for each key opens the matching branch. Here, pressing 1
opens the first one:

![The Caller keypad input matches condition with Digits received and 1 as the expected digits](images/welcome-keypad.png)

The recipe above keeps the expected PIN in `!secret`. Use that tag only in
YAML files: the visual editor does not resolve it.

## Use the menu for incoming trunk calls

Keep the greeting, **Wait for keypad input** and forwarding decision in the
same automation. The wait returns the caller's digits to that execution;
you do not need a separate DTMF event automation or a Call-ID template.

For calls from your provider, select `Welcome` as the trunk's incoming
destination. The menu then runs when that call reaches Welcome, without a
second routing automation. If only some numbers or schedules need a menu,
use a DID rule or the native `voip_stack.route_requested` trigger filtered to
`ingress: trunk` and the `voip_stack.select_inbound_destination` action instead.
A menu can forward to a phonebook name, an
extension or a ring group. For example, use destination `"1"` if that is your
home ring group's actual name or extension.

**Leaving a message needs an enabled mailbox.** In the chosen menu branch,
add **VoIP Stack: Send call to voicemail** and select the **Destination mailbox**.
If this menu already spoke the desired greeting, enable **Skip the mailbox
greeting**. The recording tone still
plays. Do not add Hang up afterwards: the mailbox application now records and
ends the call. See the [native voicemail recipe](VOICEMAIL.md#send-a-call-to-voicemail).

A voicemail service on an external PBX or provider is an optional destination.
Playing a greeting already answers the call; ending it afterwards is a hangup,
not an unanswered rejection that reliably invokes provider voicemail. For an
information-only branch, play the message and let that branch finish.

## Keep evenings quiet

Choose a smaller ring group at night using an ordinary HA time condition:

```yaml
alias: VoIP - Quiet evening calls
mode: parallel
triggers:
  - trigger: voip_stack.route_requested
    options:
      ingress: trunk
actions:
  - if:
      - condition: time
        after: "21:00:00"
        before: "08:00:00"
    then:
      - action: voip_stack.forward
        data:
          destination: Quiet group
    else:
      - action: voip_stack.forward
        data:
          destination: Whole house
```

## Move existing automations gradually

Old event and state triggers remain available. To migrate a rule:

1. Replace its call event trigger with the corresponding native VoIP trigger.
2. Move caller, destination and origin filters into that trigger.
3. Remove the Call-ID and generation templates from call actions.
4. For no-answer rules, select **VoIP call unanswered** and set the ringing duration.
5. For a message followed by Assist, use **Speak to the caller**, then **Forward
   call**. Keep a synchronous action sequence.
6. Save, call the destination, and inspect the automation trace.

Use the triggering snapshot (`trigger.call`) for optional dynamic notification
text. Do not read the latest attributes of the global call event to select a
call: another call may have arrived since this execution started.

An advanced script that intentionally coordinates two calls, such as an
attended transfer, can retain explicit identifiers. Existing automations are
not rewritten automatically when the integration is upgraded.

## Test and troubleshoot your automation

Test by placing a real call to the configured destination. The editor's
**Run actions** button does not create a phone call and does not supply a
native call trigger. An announcement automation is therefore not meaningfully
tested by pressing that button while no call exists.

Open the automation's **Traces** view after the call. Follow the trigger, any
conditions, and the actions in order. It shows whether the destination filter
matched, which branch ran, and which action failed. HA's
[automation troubleshooting guide](https://www.home-assistant.io/docs/automation/troubleshooting/)
explains how to inspect those traces.

| What you observe | What to check |
| --- | --- |
| Searching for the trigger shows no VoIP call choices | Check that the installed integration contains native call triggers, reload the frontend, and search for `VoIP` |
| An optional field is greyed out | Enable its checkbox if you want to use that filter; otherwise leave it disabled to match all values |
| Welcome is missing from the phonebook | Create it with Add call destination > Automation, then refresh the phonebook on the card or device |
| The contact rings but no message starts | Confirm the automation is enabled and its Destination matches the contact name or extension; inspect its trace |
| TTS fails | Select an available TTS entity, check its language and provider options, and inspect the failed action in the trace |
| The greeting plays but the assistant is not reached | Verify Forward call's destination against the phonebook and confirm the Assist endpoint is enabled |
| The assistant uses a different voice from the greeting | The TTS action and the Assist pipeline have separate provider settings |
| Assist speaks an unexpected opening message | Review the integration's advanced Assist call-context option and your conversation agent's behavior |
| An action says its call has ended | The original caller hung up, the call moved on, or a queued execution ran too late; it has not selected a replacement call |
| Only the first of two callers gets a sequence | Check whether the automation uses Single mode; use Parallel for independent callers |
| A caller gets the contact's fallback while the automation is waiting | Check whether a long delay occurs before its first call-handling action, and review the initial waiting limit |
| No DTMF notification appears | Confirm HA handles that call's signaling/media, the peer sends SIP INFO or negotiated RTP telephone-event, and the filters match the sender side |
| A TTS action refuses an ordinary ongoing conversation | Announcements belong to Automation contacts; they are not an audio injection action for arbitrary two-party calls |
| Initial routing ignores a rule | Check the trigger filters and caller recognition; initial overrides are restricted to trusted configured/registered sources; later menu input belongs to the selected Automation contact |

To test failure behavior, make one deliberate change at a time: disable the
matching automation to check the contact's fallback, try a no-answer call, or
hang up during the announcement or input wait. Restore the normal settings
after each test. Do not change a real gate or lock action while discovering
which side emits a keypad event; use the notification example first.

## Reuse a sequence without losing its call

For a shared greeting, create a normal HA script and call it directly from the
call automation. The parent waits for that script to finish, then continues
to Forward call. Keep call-handling steps in sequence and choose script mode
Parallel if several calls can use it at once.

`script.turn_on` starts a script without waiting for it. That is useful for
independent tasks, but it is not the equivalent of "finish this greeting,
then continue this call". Likewise, an HA restart or automation reload does
not resume an interrupted telephone conversation from the middle of a delay.

The explicit Call-ID and generation fields remain available for older rules
and advanced multi-call work. Leave them alone for native call-triggered
examples in this guide. Extra templates are not required just because two
callers arrive at the same time.

## Browser auto-answer needs a running receiving client

Auto-answer needs an active HA frontend in the receiving browser or Companion
app, with persistent microphone permission. Keep the receiving phone's card
loaded, or enable its
[global call popup](USER_GUIDE.md#receive-calls-over-other-home-assistant-views).
The browser owns the media; an enabled logical phone alone cannot answer while
that client is closed or suspended.

Without an active receiving client, the call can still ring logically and run
the phone's routing, automation and no-answer rules. Opening the receiving card
while it is ringing can then permit auto-answer. Once a browser call is
established, changing HA views or removing its card keeps the page-owned media
running. Closing the page or mobile background suspension remains a limit.
To test both ends of a call, use two devices or two different browsers.
Switching dashboard views in the same tab keeps the first call active.

## Refresh the editor after updating

After installing an integration update, restart Home Assistant and reload its
page before editing automations. If old names, missing icons or old card
controls remain, refresh the frontend cache:

- In Chrome or Edge, open HA, press **F12**, then right-click the browser's
  reload button and choose **Empty cache and hard reload**.
- In the Companion app's settings, use **Reset frontend cache**, then reopen
  the HA page. Menu locations vary by app version and platform.

See Home Assistant's [frontend cache instructions](https://www.home-assistant.io/faq/browser/).
Refreshing the frontend does not install the new backend: download the update
and restart HA first. Clearing cache does not reset your saved auto-answer
setting or rewrite your automations.

## Control external calls per phone

For example, let the reception phone use the provider during opening hours,
while keeping internal calls available all day.

Open the **SIP account** device in Home Assistant. Under **Configuration**,
use **Can call external numbers**. You can also use this switch in a schedule.
It controls the same permission as **Outgoing caller ID** in the account
editor and applies to every phone sharing the account.

If you prefer the VoIP Stack action, set up the automation as follows.

1. Create an ordinary automation with your time, presence or other HA trigger.
2. Add action **VoIP Stack: Set external call access**.
3. In **Phone**, select the browser phone, SIP account or ESPHome phone.
4. Turn **Allow external calls** off to restrict it, or on to restore access.

No call trigger or Call-ID is needed. This changes the phone's saved permission,
so it also works when the phone is idle. Use a second automation to enable access
again, or add a `choose` action for your opening-hours policy. You can also run
the same action from **Developer tools > Actions**.

The YAML generated by the editor uses this shape (select your real Phone in
the editor to supply `device_id`):

```yaml
action: voip_stack.set_external_call_access
data:
  device_id: reception_phone_device_id
  allowed: false
```

All accounts start allowed. The restriction survives HA restarts and renames.
Under **Outgoing caller ID**, add **Allowed number exceptions** if selected
numbers must remain reachable during restricted hours. Enter one exact number
per row, for example `0039061234`. Zeros and an initial `+` matter. For a
contact name, the PBX checks the actual number it will dial. Forwarding and
transfers keep each account's restrictions. Current, incoming and internal
calls continue.

To monitor changes, use a State trigger on the account's call state sensor
and select the `allow_external_calls` attribute. The attribute stays false
during a permitted exception. The `external_call_exception_count` attribute
shows how many exceptions are configured. Only an administrator can use
`voip_stack.list_accounts` to read the numbers.

Keep an independent way to place emergency calls. VoIP Stack has not been
validated for emergency calling.
This does not control calls a physical phone sends directly to another PBX.
Only administrators and automations can change the setting.

### Explain a refused external call

For example, someone dials a mobile number from the hallway phone and hears
"This phone can only call inside the house" instead of an error tone.

1. Add an [Automation contact](#automation-contacts) named `Calls not allowed`.
2. Create this automation with your text-to-speech provider.
3. Open the hallway SIP account and expand **Outgoing caller ID**. Turn off
   **Can call external numbers**.
4. In **If an external call is not allowed**, choose **SIP accounts** and then
   `Calls not allowed`. Save.
5. Dial an outside number from that phone. The message plays and the call ends.

```yaml
alias: Explain a refused external call
mode: parallel
triggers:
  - trigger: voip_stack.call_received
    options:
      destination: Calls not allowed
actions:
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.wyoming_xtts
      message: "This phone can only call inside the house."
  - action: voip_stack.hangup
```

`trigger.call.caller` names the phone, so one automation can serve every
restricted account. Replace the message with **Forward call** to connect the
person to reception.

Allowed number exceptions still go out as usual. The choice applies to a number
dialed from a phone or card of that account. Forwards and transfers to a number
that is not allowed are refused as before. A destination that leads outside the
PBX is refused too, so the restriction always holds.

## Ask for a spoken or keypad confirmation

The duty phone can forward to a mobile, and a carrier mailbox can pick up.
To find out if somebody is ready to take calls, ask them directly. This script
returns a confirmation only for an explicit positive reply. If VoIP Stack's
own mailbox answers, the script skips the question and hangs up.

Create an **Automation** contact called **Duty check** and a destination
called **Reception**. Choose an Assist pipeline with speech recognition and a
voice that understand the language of the question. The script uses your
preferred pipeline unless you choose another under **Options**.

```yaml
alias: Check the duty phone
sequence:
  - action: voip_stack.call
    data:
      source_automation: Duty check
      destination: Reception
      answer_timeout: 20
      return_result: true
    response_variable: attempt
  - if: "{{ attempt.status == 'answered' and attempt.answer_type != 'voicemail' }}"
    then:
      - action: voip_stack.ask_question
        data:
          message: "Can you take calls? Say yes or press 1. To decline, say no or press 2."
          answers:
            - id: ready
              sentences: ["yes", "yes please", "OK"]
              digit: "1"
            - id: later
              sentences: ["no", "not now"]
              digit: "2"
        response_variable: reply
  - if: "{{ attempt.status == 'answered' and (reply is not defined or reply.status != 'hung_up') }}"
    then:
      - action: voip_stack.hangup
  - variables:
      result:
        confirmed: "{{ reply is defined and reply.status == 'answered' and reply.id == 'ready' }}"
        outcome: "{{ reply.status if reply is defined else 'voicemail' if attempt.answer_type == 'voicemail' else attempt.status }}"
  - stop: Return the result to the calling automation
    response_variable: result
```

Use the returned `confirmed` value to decide whether to notify the next
operator. A negative answer is a recognized reply with ID `later`. Silence,
an unknown reply, a hangup or a busy phone also leave `confirmed` false.
Confirmation tells you what was said or pressed. It cannot prove who answered.

<img src="images/automation-ask-question.png" width="400" alt="Ask a question with the text to read aloud, two possible answers and a response variable">

For an incoming call to an Automation contact, start with **Ask a question**
after **VoIP call received**. Leave **Specific call** closed. You can forward
that caller based on the answer. See the [call outcome](SERVICES.md#voip_stackcall)
and [question fields](SERVICES.md#voip_stackask_question).

## Place a scheduled announcement call

An ordinary Home Assistant automation can call a phone, ring a group or leave
a voicemail. Home Assistant supplies the schedule or event trigger and plays
the audio. No dashboard or microphone is needed on the calling side.

Choose **Add call destination > Automation**, name it `Wakeup-Caller`, and optionally
assign an unused extension such as `660`. Then create the SIP account `bedroom`
and register its phone with VoIP Stack. The Automation contact is the caller's
identity; the registered phone is the destination. The outgoing sequence below
runs directly, without triggering that contact's incoming-call automation.

In **VoIP Stack: Call**, set **Calling Automation contact** and enter the
destination. The action waits until the recipient answers and the audio path
is ready. Subsequent actions use the outgoing call owned by this execution.

```yaml
alias: Weekday bedroom wake-up call
description: Call the bedroom and speak after the phone answers.
triggers:
  - trigger: time
    at: "07:30:00"
conditions:
  - condition: time
    weekday:
      - mon
      - tue
      - wed
      - thu
      - fri
actions:
  - action: voip_stack.call
    data:
      source_automation: Wakeup-Caller
      destination: bedroom
      answer_timeout: 30
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      language: en_US
      message: "Good morning. This is your wake-up call."
      timeout: 120
  - action: voip_stack.hangup
mode: single
```

Select your actual TTS entity if it differs from `tts.piper`. No generative
conversation agent is needed. `tts_say` waits until synthesis and RTP output
complete, including the final audio frame and a 200 ms silent RTP tail, before
Hang up runs. The tail lets a normal remote jitter buffer render the last speech
instead of discarding it on BYE. SIP does not acknowledge physical playback;
phones configured with a larger buffer may need an additional HA Delay before
Hang up.

No response variable, Call-ID or generation is needed for the usual single-call
sequence. HA's execution context identifies its own outgoing Automation call;
other automations cannot take it over. If that call has ended, an implicit action
fails instead of controlling another phone.

For advanced workflows with several simultaneous calls in the same execution,
keep `response_variable: wakeup` on Call and pass `call_id: "{{ wakeup.call_id }}"`
and `expected_generation: "{{ wakeup.generation }}"` to select one explicitly.
Implicit selection is rejected while that execution owns multiple live calls.
These fields remain supported for existing automations. Separate service calls
in Developer Tools do not share an automation execution: select the phone when
performing manual controls. In particular, Hang up without a phone or call must
have a native VoIP trigger or a unique outgoing call in its execution; it does
not fall back to the configured preferred phone.

**Timeouts and failures:** `answer_timeout` is the maximum wait for the called
party's final answer on the initial attempt (0-3600 seconds; omitted inherits
the account and PBX value, zero is unlimited). A later forward selects its own
attempt budget. Ringing and early media do not start TTS. By default, busy, rejection,
transport failure and timeout fail the Call action, release its resources and
stop the sequence. To handle these outcomes in the next step, use
[`return_result` with a response variable](#ask-for-a-spoken-or-keypad-confirmation).
TTS `timeout` covers synthesis and
transmission (default 120 seconds); failure or cancellation closes the outgoing
call. Remote hangup stops the active operation and cleans up the session.

Between actions, the Automation contact's **Wait for an automation** limit
(default 30 seconds) bounds an abandoned call. In a scheduled automation like
the ones above, an HA Delay longer than this limit ends the call, so raise the
limit first if you need a longer pause. The timer is suspended while an
application action is running. Stopping the HA automation during Call or TTS
cancels that operation and cleans up immediately. Stopping it during an ordinary
HA Delay is detected through this inactivity timeout, since the completed
service action no longer owns the HA script. Keep explicit Hang up as the last
action; the contact's incoming-call fallback does not route outgoing calls.

An outgoing Automation call supports these audio destinations.

- A phone account with a registered SIP client, a connected Home Assistant
  card, or both. The first client to answer receives the announcement.
- A ring group. Its ringing order and timeout apply until one member answers.
- A reachable ESPHome phone, a direct SIP address or an external number through
  an available trunk. See [line selection and an external announcement](SIP_TRUNK.md#choose-an-outgoing-line).
- An enabled voicemail box. Use `voicemail+3000` for extension `3000` or
  `voicemail.kitchen` for account `kitchen`. Deposit works when the phone is
  offline. Call waits for the recorder, then speech or recorded audio goes
  straight to the mailbox. Hang up saves the message. The mailbox recording
  limit still applies.

For example, leave a reminder in the mailbox of extension `3000` without
ringing the phone. Replace the extension and the TTS entity with your own.

```yaml
alias: Leave a morning reminder
triggers:
  - trigger: time
    at: "08:00:00"
actions:
  - action: voip_stack.call
    data:
      source_automation: Wakeup-Caller
      destination: "voicemail+3000"
  - action: voip_stack.tts_say
    data:
      tts_entity_id: tts.piper
      language: en_US
      message: "The parcel is ready for collection."
  - action: voip_stack.hangup
mode: single
```

Administrators and automations can start the sequence from an ordinary time
or event trigger. A native VoIP trigger already controls its incoming call.

Two executions may call different available phones concurrently. An already
claimed phone remains busy under the usual endpoint policy. Each execution
selects only its own call. Parallel branches sharing one execution must use
explicit references if they originate more than one call.

## Play a recorded announcement

Use **VoIP Stack: Play audio to the caller** (`voip_stack.play_media`) to send a
recorded message or sound file through an Automation call. For example, a parcel
notification can ring a phone and play a recording after somebody answers.
This runs in Home Assistant without a browser or an ESP acting as the caller.

In the action editor, **Audio file** opens Home Assistant's native Media picker.
Upload a WAV or MP3 under **Media > My media**, then select it. The action also
accepts a direct HTTP(S) audio-file URL. Home Assistant retrieves the file, so
the receiving SIP phone does not need access to that URL.

Create an **Automation** contact called `Announcement-Caller` and a callable
contact called `bedroom`. For a SIP phone, register its account with VoIP Stack.
This example can be pasted into a Home Assistant script and called from any
ordinary automation:

```yaml
alias: Recorded phone announcement
mode: single
sequence:
  - action: voip_stack.call
    data:
      source_automation: Announcement-Caller
      destination: bedroom
      answer_timeout: 30
  - action: voip_stack.play_media
    data:
      media:
        media_content_id: media-source://media_source/local/parcel.wav
        media_content_type: audio/wav
      timeout: 120
  - action: voip_stack.hangup
```

Replace `parcel.wav` with your uploaded file or use the Media picker to generate
its identifier. **Call** waits for the final SIP answer before the
next action starts. **Play audio** waits for transmission to complete, including the
existing outgoing playout tail, before **Hang up** runs. No fixed delay is needed
between these actions. Completion confirms transmission, not that a physical
speaker reproduced the sound.

For a native **VoIP call received** trigger targeting an Automation contact,
omit `call_id` and `expected_generation`: the trigger selects its own call.
Playback answers that incoming call if needed. A normal browser-owned call
cannot be converted into an Automation call by supplying its ID.

Files use the existing announcement path: bounded decoding to 16 kHz mono PCM,
then conversion to the negotiated SIP codec and RTP packetization. WAV and MP3
are tested; other self-contained audio formats depend on HA's FFmpeg decoder.
Playlists, DRM sources and formats requiring additional external resources are
not supported. The file is streamed through bounded buffers, not loaded entirely
into memory. This action does not record calls or automatically loop hold music.

`timeout` covers resolution, download, decoding and transmission (default 120
seconds, allowed range 1-600). A failed or cancelled outgoing announcement closes
its call and releases the decoder. Remote hangup stops playback. Incoming
Automation calls retain their existing error-handling and inactivity-timeout
policy. As with TTS, concurrent playback actions on the same call are rejected;
sequential playback, TTS and keypad-input actions can be combined. Playback does
not hang up automatically, so the next action can play another file or wait for
keypad input instead. In an automation started by a schedule or another ordinary
trigger, save the keypad result in a response variable and test that variable.
**Caller keypad input matches** and **Call is in a state** match only in
automations started by a VoIP trigger, and **Forward call** works only on
incoming calls.
