# Upstream alignment

ESPHome 2026.12.0 source commit
`96ac1ea5ace2297abaa705608b70e30861b324ae`,
`esphome/components/voice_assistant`. The machine-readable reference, original
upstream hashes and exact local file hashes are in `esphome/upstream_sources.json`.

## Official cancellation correction

This ESPHome version includes the cancellation correction from
ESPHome commit `6ed680fcf3a5cc3fe8c0611798027b01964259bc`
([#22848](https://github.com/esphome/esphome/pull/22848)). STOP marks a queued
`URL_SENT` response as `FINISHED` when playback has never started. The existing
response loop then cancels its timer, notifies Home Assistant and completes the
response, also when microphone shutdown is still pending. No new state owner,
task, buffer or timeout is introduced.

The component uses the native ESPHome state string table for logging.

## Idle notification and callback ordering

- Emit on_idle once on a real noncontinuous transition to IDLE.
- Publish desired state before callbacks so a newly started run retains its owner.

A synchronous `on_idle` automation can call `voice_assistant.start`. Publishing
the desired state first keeps that new request intact. The Runtime Controller
uses `on_idle` to observe local shutdown. The provider retains ESPHome's
deferred `on_end` callback, including its client guard and two-second fallback
while awaiting `RUN_END` (#22394).

[ESPHome PR22782](https://github.com/esphome/esphome/pull/22782) covers these
two changes.

## Local stop retry

If the native API refuses a stop because its TCP buffer is full, the microphone
can stop locally while Home Assistant keeps listening. The provider keeps one
pending stop and retries it once per loop, even after reaching `IDLE`. A local
`on_end` timeout leaves the retry pending. A real `RUN_END` or an unsubscribe
clears it so the next connection cannot receive the old stop.

The stop message has no run identifier. A queued restart therefore waits until
the API accepts the retry and Home Assistant sends `RUN_END`, with a two-second
fallback measured from acceptance. Stops accepted on the first attempt keep
the usual restart timing. This uses the existing loop and preserves the public
schema, configured audio buffers, codecs and wake word audio support.

Remove the external provider and its package selection together once an
official revision passes the idle, cancellation and restart checks below.

## Verification

The focused host regressions execute the actual transition methods, native end
helper and IDLE branch in a small host class, including restart from an idle
callback and coexistence with deferred on_end. They are not complete Voice
Assistant or Home Assistant integration tests, and do not qualify physical TTS,
acoustic behavior or resource headroom on every board.

The cancellation host regressions execute the actual stop/cancel methods and
the affected loop branches. They cover queued playback, both microphone-shutdown
states, dual-channel shutdown, asynchronous player completion, repeated STOP,
streaming-TTS stop signaling and a restart from `on_idle`. The API test double
can refuse stop requests to exercise recovery, late `RUN_END`, the timeout
fallback and reconnection. Run both suites with
`python -m pytest tests/test_voice_assistant_idle_runtime.py tests/test_voice_assistant_cancel_runtime.py`.

Use `scripts/export_fork_diff.py` to export the focused source delta against the
recorded upstream commit. These files retain the ESPHome split license.
C++ runtime files are GPLv3. Python and other files are MIT. See
`licenses/ESPHOME-LICENSE.txt` and `THIRD_PARTY_NOTICES.md`.
