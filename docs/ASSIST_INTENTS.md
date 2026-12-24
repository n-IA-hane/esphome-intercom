# Calling by voice with Assist

## Assist answering a telephone call

Choose **Internal assistant** if you want to call from an extension and
use your usual Home Assistant permissions. For example, you can ask for
the lights to be turned off if the selected assistant controls them.

Choose **Telephone-only receptionist** if customers will call in.
The receptionist can check the current call, transfer it to an approved
destination or hang up. It cannot turn off the lights or unlock the door.
[Set up the receptionist](#set-up-a-telephone-only-receptionist) before
routing outside calls to it.

The tools do not ask the model for a Call-ID or choose a preferred phone.
Their authority expires when the call generation, media owner or conversation
changes. Transfers accept configured internal phones, queues and ring groups
whose members are internal phones. Arbitrary SIP addresses and outside numbers
are not destinations for these tools.

A failed transfer retains the existing Assist conversation. A successful
transfer hands the call to the existing bridge and ends the Assist media
consumer. Use a conversation agent supporting Home Assistant's Assist LLM tools;
ordinary sentence-only agents do not gain these tools automatically.

### Add a telephone assistant

Keep the original **Include voice assistant** extension in **Reconfigure**
if you already use it. It keeps its pipeline, advanced call details and
single-call limit. It accepts internal calls only. Additional assistants
work independently of that switch.

1. In Home Assistant, choose a pipeline for each role under **Settings >
   Voice assistants**. The pipeline selects speech recognition, language,
   conversation agent, speech synthesis and voice. Set the personality in
   the conversation agent's instructions.
2. Open **Settings > Devices & services > VoIP Stack** and choose
   **Add telephone assistant**. Enter a unique name and an unused numeric
   extension. For example, use *Office* on `403` and *Reception* on `404`.
3. Use **Internal assistant** for trusted callers. Leaving the pipeline
   blank uses the preferred pipeline. Its agent keeps the permissions you
   assigned in Home Assistant. The **Call controls** selection limits
   VoIP Stack tools for the current call. It does not remove other tools
   from an internal agent.
4. Choose the call controls that the agent needs. To enable **Transfer this
   call**, select at least one **Allowed transfer destination**. Accounts,
   ring groups and queues keep their configured identities across display
   name changes.
5. Set **Simultaneous calls to this extension**. The default is one.
   **Reconfigure > Maximum simultaneous Assist calls** defaults to four
   across all assistants, including the original extension. Both limits
   accept 1 to 16. A call receives a busy response when either limit is
   reached. Allow for the capacity and usage limits of the selected
   speech and conversation providers.

Each call has its own Home Assistant context, conversation history and
media stream. Two calls can use the same verified agent at once. Deleting
or changing a profile revokes tools issued under the old settings.

### When Assist answers but never starts listening

Choose **Enable debug logging** on the VoIP Stack integration before calling.
After a wait of at least two seconds without detected speech, hanging up
logs one **Assist speech gate closed without opening** summary. No audio
recording is needed. A zero `pcm_ms` means no complete audio reached the
gate. With audio present, a zero `pcm_peak` means digital silence.
`vad_max` is the highest speech probability, or `unscored` if no score
was available. `above_ms` counts all audio above `threshold`. Isolated
bursts can add up to `required_ms` without starting a command.

### Set up a telephone-only receptionist

Start with **Allow external calls** off. Use a separate conversation agent
for this role, even for an internal trial. A prompt asking an unrestricted
agent to avoid home controls cannot enforce this separation.

1. In the native **OpenAI Conversation** or **Ollama** integration, add a
   conversation agent. In the list of Home Assistant APIs select only
   **VoIP Stack telephone only**. Remove the general Assist API and every
   other API. Turn off web search and code interpreter where available.
   Use plain instructions without templates. For example,
   `Ask which department the caller needs. Offer only the destinations
   provided by the phone system. If nobody answers, ask whether to retry.`
2. Create a dedicated, named voice assistant with that agent, speech
   recognition and speech synthesis. Disable **Prefer handling commands
   locally**. Choose this specific pipeline for the telephone assistant and
   set **Access mode** to **Telephone-only receptionist**.
3. Leave **Provide advanced call details** off unless the agent needs the
   opening message with the caller's name, number, directory match, source
   and called extension. Treat those details as untrusted. A cloud speech
   or conversation provider receives the audio or text it processes.
4. Select only the required telephone controls. When transferring, the
   model receives names and dial targets from the approved list. Unknown
   destinations, other assistants, voicemail, automation menus, arbitrary
   SIP addresses and outside numbers are refused. Each selected group or
   queue must contain only local accounts. Check all account diversions,
   group fallback and queue exits, including timeout, keypad exit, no
   agents and disabled queues. Each resulting target must also be on the
   approved list. The restriction follows the call through forwarding.
   The PBX also rejects a phone's SIP redirect and attended transfers that
   would replace an existing conversation without a fresh destination
   check. A normal transfer to an approved destination remains available.

For a first test, give **Reception** extension `404` and select your
dedicated pipeline. Here, **Front desk (English)** handles one call at a
time. The receptionist can check the call, transfer it to **Sales desk**
on `205` or end it. **Allow external calls** stays off during the test.

<img src="images/telephone-assistant.png" width="390" alt="Reception on extension 404 uses the telephone-only receptionist mode and allows transfers only to Sales desk on 205">

The receptionist checks the loaded agent and its selected APIs before
answering, before each turn and on tool use. Speech recognition feeds the
verified conversation agent directly. The generic Assist intent stage,
including local sentence triggers, is skipped. The reply uses the
pipeline's speech synthesis. Unsupported providers, mixed APIs and
unverifiable settings prevent the receptionist from starting. Other
internal assistants remain available. These compatibility checks cover
the native agent interfaces in Home Assistant 2026.11.1 and 2026.12.3.

### Test one department before allowing outside calls

1. Make a test ring group or queue called *Sales* with one internal account
   and no diversions or exit routes. Authorize only *Sales* for *Reception*.
   A production queue whose fallback opens an automation to play a message
   or record voicemail is ineligible. Keep that production routing intact
   and use the separate test destination.
2. Dial `404` from an internal phone. Ask for *Sales* and answer on the
   member phone. Repeat with an unanswered offer. A transfer to a queue
   hands control to the queue when it admits the call. Its waiting and exit
   policy then applies. For an unanswered direct transfer the caller can
   continue with the same assistant.
3. Try a different extension, a home control and an outside number. None
   should execute. Keep a second phone on `403` while testing `404` and
   verify that each call retains its own conversation and controls.
4. Only after these checks, enable **Allow external calls** for the
   receptionist if required. Configure the inbound trunk destination
   separately. Enabling this switch leaves inbound routing unchanged.
   A trunk caller cannot reach an internal assistant via a transfer.

## Internal voice commands

For example, call your internal assistant on `1000` and say **Call Marco**
or **Call extension 205**. Assist transfers the current conversation to
that destination. If Marco does not answer, the assistant can resume.
Additional assistants need **Transfer this call** and the destination in
their approved list. For a tool-capable agent such as OpenAI Conversation,
select the Assist API for this internal role. For local sentence recognition,
install your language file as described below.

Enable **Assist intents** to add two account features to the original
internal assistant. For an additional internal assistant, also select each
feature under **Call controls**. These options require a verified internal
caller. They are unavailable in telephone-only receptionist mode.

| Request | What happens |
| --- | --- |
| Turn on do not disturb | Sets DND on the calling account, including its other clients. The current call continues. |
| Turn off do not disturb | Clears DND on that same account. |
| Is Marco available? | Checks the shared phone by name or extension. The reply distinguishes SIP registration, an HA receiver, busy, DND and offline. |

A registered phone or an enabled receiver tells you where a call can ring.
It cannot tell you whether Marco is in the room. No location or presence
sensor is read. A SIP caller must authenticate as the source account.
Presenting its number as caller ID grants no account access.

Italian examples include **Chiama Marco**, **Chiama interno 205**,
**Attiva non disturbare**, **Disattiva non disturbare** and
**Marco è presente?** The last question reports the phone state.

## Voice commands from a satellite

Enable **Assist intents** in the VoIP Stack integration to use voice commands
for calling, answering, declining and hanging up. The command acts on the VoIP
device that heard it. A contact name, extension or Home Assistant area can be
used as the destination. The same DND and availability commands work
here too. DND requires the specific linked phone that heard the command.
A nearby satellite in the same area cannot change its settings.

These commands control the phone that heard the request. To call an HA Assist
pipeline as a telephone destination, configure
[callable Assist](USER_GUIDE.md#make-assist-callable) separately. That call does
not replace the local Voice Assistant on an ESP.

Sentence examples are available for [English](../examples/home-assistant/custom_sentences/en/voip_stack.yaml),
[Italian](../examples/home-assistant/custom_sentences/it/voip_stack.yaml),
[German](../examples/home-assistant/custom_sentences/de/voip_stack.yaml),
[Czech](../examples/home-assistant/custom_sentences/cs/voip_stack.yaml),
[French](../examples/home-assistant/custom_sentences/fr/voip_stack.yaml) and
[Arabic](../examples/home-assistant/custom_sentences/ar/voip_stack.yaml).
The German sentences and the proposal for customizable responses were
contributed by [Gafielt](https://github.com/Gafielt) in
[PR #137](https://github.com/n-IA-hane/esphome-intercom/pull/137).

## Install or update your sentences

Place the example for your Assist language under
`custom_sentences/<language>/voip_stack.yaml` in Home Assistant's configuration
directory. For German, that is `custom_sentences/de/voip_stack.yaml`. Restart
Home Assistant after saving the file to reload its sentences and responses.
These files are not installed or overwritten by a HACS update.

If you already have customized sentences, merge the response settings into
your file instead of replacing your phrases. Existing files without the new
response setting keep their existing English spoken confirmations and errors.
The call commands and target resolution do not change.

Each sentence group in the new examples contains:

```yaml
intents:
  VoipCall:
    data:
      - sentences:
          - "call {target}"
        slots:
          voip_response: template
        response: default
```

`voip_response: template` tells the handler to leave speech to Home Assistant's
normal response template. `response: default` selects the template below.
Keep both settings and the matching response definition together. Add them to
each sentence group whose response you want to customize.

```yaml
responses:
  intents:
    VoipCall:
      default: >-
        {% if slots.error %}
          I could not complete that call to {{ slots.target }}.
        {% else %}
          Calling {{ slots.target }}.
        {% endif %}
```

This is Home Assistant's existing custom-sentence and Jinja response mechanism,
not a separate template engine. The complete examples include specific error
messages and share their template across the intents with a YAML anchor.
You can instead give each intent its own `default` template.

## Response variables

| Variable | Meaning |
| --- | --- |
| `slots.target` | Resolved contact name on success, or the requested contact/area when it could not be resolved. |
| `slots.spoken_target` | Destination as recognized from the user's words, before contact/area resolution. |
| `slots.action` | `VoipCall`, `VoipAnswer`, `VoipHangup` `VoipDecline`, `VoipDndOn`, `VoipDndOff` or `VoipAvailability`. |
| `slots.phone_status` | `registered`, `receiver`, `busy`, `dnd` or `offline` for availability responses. |
| `slots.error` | Empty on success; otherwise one of the error keys below. |

For example, if "call kitchen" resolves to the contact **Kitchen phone**,
`slots.target` is **Kitchen phone**, while `slots.spoken_target` is **kitchen**.
An unsuccessful call remains an error in Home Assistant's conversation result,
even when you customize its wording.

The supplied templates handle these error keys:

- `unknown_origin`: the device that heard the command could not be identified.
- `missing_target`: the call has no destination.
- `not_found`: no matching contact or area was found.
- `ambiguous`: more than one contact matches.
- `ambiguous_area`: more than one area matches.
- `area_empty`: the area contains no VoIP device.
- `ambiguous_area_device`: the area contains several VoIP devices.
- `dnd_failed` means the phone could not apply the requested DND setting.
- `call_failed`, `answer_failed`, `hangup_failed`, `decline_failed`: the requested
  call operation failed. Technical details remain in the Home Assistant log.

The integration supplies these values on the intent response. They are not
available through the generic `responses.errors` exception templates, which is
why the examples render errors inside `responses.intents` as well.

## Choosing silence explicitly

To suppress a spoken confirmation for one intent, keep its template setting and
replace its response with a template that renders an empty string:

```yaml
responses:
  intents:
    VoipHangup:
      default: "{{ '' }}"
```

The hangup action still runs. This controls speech only; it does not create or
guarantee a notification sound. Any device acknowledgement sound is governed by
that device's configuration. The example above also silences that intent's
spoken errors, so retain an error branch if you want failures announced.

See Home Assistant's [custom sentence documentation](https://www.home-assistant.io/voice_control/custom_sentences_yaml)
for the standard file layout and response syntax.

## Czech commands

The [Czech example](../examples/home-assistant/custom_sentences/cs/voip_stack.yaml)
includes call, answer, decline and hangup commands with localized responses.
Copy it into `custom_sentences/cs/voip_stack.yaml` in your HA configuration and
reload custom sentences or restart HA. HACS does not copy these example files
into your configuration. The active Assist language must be Czech.

Thanks to [hruba202](https://github.com/hruba202) for the Czech integration
translation and sentences in [PR #140](https://github.com/n-IA-hane/esphome-intercom/pull/140).
The sentences use the shared template contract introduced from Gafielt's
contribution, retaining contact names and HA error responses. Czech HA strings
do not by themselves add Czech translations to the separate dashboard card or
the voicemail IVR languages.
