# Use a Companion Lab phone with VoIP Stack

A desk phone, a browser and two mobile devices can ring on the same extension.
During setup any of them can still answer. VoIP Stack decides which one connects.
A decline on one mobile leaves the other phones ringing.

## Try it on a test server

1. Install the [Companion Lab server and Android client](https://github.com/n-IA-hane/core/tree/lab/companion-calls/companion_lab).
   Only the base lab integration is needed for VoIP Stack. The demo doorbell is optional.
2. On the Android lab build, allow local network access where required and grant
   notification and microphone permissions. Enable **Incoming calls** under the
   server's **Persistent connection** settings.
3. Edit an existing SIP account in VoIP Stack and select the phone under
   **Companion phones**. Save and call its extension. To try competing answers,
   connect a browser or another phone to the same account.
4. Switch off **Incoming calls**. The registration remains intact. The lab phone
   should disappear from the available devices. It can reconnect to the same
   account when enabled again.

The independent [Companion Phone APK](https://github.com/n-IA-hane/companion-phone)
keeps its existing Local Push and authenticated HTTP call protocol. The lab client
negotiates on the Home Assistant WebSocket. Both use the same account routing,
answer decision and WebRTC audio bridge. The lab server is optional. No additional
HA integration, cloud account or new action is needed for existing users.

## Reproduce the live service tests

Use the repository's native Home Assistant test environment. Check out the
[Core fork](https://github.com/n-IA-hane/core/tree/lab/companion-calls) beside this
repository as `core` on the `lab/companion-calls` branch. Run from this repository's
root using the matching Python interpreter.

```sh
PYTHONPATH="$PWD/../core/companion_lab:$PWD:$PWD/tools" python -m pytest -q tools/companion_lab/qualification.py
python -m pytest -q tests/test_companion_receiver_ha.py tests/test_companion_mobile_ha.py
```

The optional checks connect two authenticated clients to HA's WebSocket API.
They measure 650 Hz in one direction and 950 Hz in the other on a local
WebRTC and SIP call. The other cases cover cancellation, decline, answering
from a browser, a SIP phone or a lab subscriber, and reuse after hangup.
Two more cases let both mobile clients press Answer before the SIP phone or
the first mobile takes the call. The second phone waits for the account's media
slot and receives `answered_elsewhere` with no duplicate adoption.
The phones in these checks are test clients. Each platform's device tests
are reported separately.
