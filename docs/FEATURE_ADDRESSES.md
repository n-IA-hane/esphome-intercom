# Function addresses

Every PBX function has a name you can read and dial. Provisioned phones, keys
and cards use these names, so the display says what the phone is doing.

Suppose Kitchen has extension **101**, Alex **401** and the Support queue **1002**.

| Name | Dial | What it does | Keypad alias |
| --- | --- | --- | --- |
| `mailbox` | `mailbox` | Listen to your own messages | `*97` |
| `mailbox` | `mailbox+401` | Listen to Alex's messages with the PIN | `*98` |
| `voicemail` | `voicemail+401` | Leave Alex a message without ringing | `*60401` |
| `park` | `park` | Park the current call in a free slot | `700` |
| `park` | `park+701` | Park the current call in slot 701 | |
| `pickup` | `pickup+101` | Answer the call ringing in the Kitchen | `*8101` |
| `pickup` | `pickup+701` | Take the call parked in slot 701 | `701` |
| `queuelogin` | `queuelogin+1002` | Sign in to or out of Support | Choose one |
| `queuepause` | `queuepause+1002` | Start or end a pause in Support | Choose one |
| `directnumber` | `directnumber` | Show your [direct number](TRUNK_CALLER_IDENTITY.md#show-each-persons-direct-number) on outside calls, or go back | |

After the plus sign you can use an extension, a name or a saved identifier.
Upper and lower case are the same in the function name.

To open one of your messages, add its date and time as digits only. The message
of 8 December 2026 at 16:27:04 is `mailbox*20261208162704`.

## Call one number of a person

Suppose Alex has extension **401**, a mobile and a home number in the phonebook.

| Dial | Who rings |
| --- | --- |
| `Alex` | The extension, or the number marked **Preferred** |
| `extension+Alex` | Alex's SIP account |
| `mobile+Alex` | The mobile |
| `home+Alex` | The home number |
| `work+Alex` | The outside office number |
| `fax+Alex` | The fax number |
| `other+Alex` | A number with any other label |

A missing type ends the call instead of trying another number. The words are
not reserved alone, so a group may still be called Home.
[See what a name calls](DIALING_CONTACTS.md#what-a-name-calls).

## Keypad aliases

A phone without letters needs digits. An alias calls the same function, so
existing keys, speed dials and automations with `*97` or `*8101` need no
changes.

To choose your own, open **Settings > Devices & services > VoIP Stack**, then
**Reconfigure > Function codes**. There you can change the voicemail codes and
add a prefix for queues. With `*45` as the queue prefix, dial
`*451002` to sign in to Support. The queue prefixes are empty until you set them.

<img src="images/feature-keypad-codes.png" width="560" alt="Function codes page with the voicemail codes and the two optional queue prefixes">

[Parking numbers](CALL_PARKING.md) have their own settings. The `*8` pickup
prefix is fixed. Names stay the same whatever you choose.

If the complete name does not fit a phone key, provisioning uses the shorter
alias when there is one.

## Older spellings

These remain valid. VoIP Stack no longer writes them on phones.

| Older form | Current form |
| --- | --- |
| `mailbox.401` | `mailbox+401` |
| `voicemail.401` | `voicemail+401` |
| `park.701` | `park+701` |
| `pickup.101` | `pickup+101` |
| `queue-login+1002` | `queuelogin+1002` |
| `queue-pause+1002` | `queuepause+1002` |

## Stability

Function names are a public contract. A release may add a function. It will not
rename one, remove one or give an existing name another meaning. An account,
contact or group cannot take an address reserved by this table.
