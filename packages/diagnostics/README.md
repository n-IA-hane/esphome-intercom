# Diagnostics packages

Select only the diagnostics needed by the identified firmware. These packages
reuse existing component owners and the ordinary ESPHome API; they do not create
another SIP/media engine or a temporary capture server.

| Package | Purpose | Boundary |
| --- | --- | --- |
| [`native.yaml`](native.yaml) | Standard diagnostic entities: heap, reset reason, device info, loop timing and Wi-Fi signal | Uses ESPHome's native debug/diagnostic surfaces |
| [`native_no_wifi_signal.yaml`](native_no_wifi_signal.yaml) | Same diagnostics without RSSI polling | Recommended for P4/C6 hosted Wi-Fi, where polling crosses the RPC link |
| [`playback.yaml`](playback.yaml) | Snapshot/watch of the existing announcement path | Observes only; does not start, stop or recover playback |
| [`screenshot.yaml`](screenshot.yaml) | Take screenshot button and native `take_screenshot` action | Configure the standalone capture component/backend separately |
| [`touch.yaml`](touch.yaml) | Optional native `touch` and `swipe` actions | Sends gestures to the live LVGL display through the standalone touch package |
| [`spotpear_levels.yaml`](spotpear_levels.yaml) | Spotpear Ball V2 FULL AFE microphone and playback feedback | Standard I2S, left microphone and right ES8311 feedback |
| [`tdm_levels.yaml`](tdm_levels.yaml) | WS3 V2 dual-microphone FULL AFE and P4 FULL input levels | TDM microphones on slots 0 and 2, hardware reference on slot 1 |
| [`runtime.yaml`](runtime.yaml) | Native `runtime_event`, `runtime_set_activity` and `runtime_dump` actions | Event meanings belong to the selected YAML/runtime profile |

Home Assistant exposes native actions with the node prefix. Use the existing
button or action for the actual device; a package is not available until its
firmware has been built and uploaded. Keep API encryption and other existing
settings when adding a diagnostic package.

See [Playback diagnostics](../../docs/playback_diagnostics.md),
[ESP Screenshot](../../docs/ESP_SCREENSHOT.md) and the
[LVGL touch and swipe guide](https://github.com/n-IA-hane/esphome-lvgl-touch/tree/dev).
For physical panel claims, distinguish a synchronized framebuffer/LVGL capture
from independently observed panel presentation.

Low-level debug packages live under `packages/debug/`. Periodic runtime dumps
are disabled by default; enable them only for a focused investigation. Preserve
complete report blocks and the running firmware identity before attempting a fix.


## Compare wake word input during playback

Include just the level package matching the board alongside its device package.
For example, from a local FULL profile in `yamls/full-experience/single-bus`:

```yaml
packages:
  device: !include ../../../packages/devices/spotpear-ball-v2-full-afe.yaml
  levels: !include ../../../packages/diagnostics/spotpear_levels.yaml
```

Both packages include the AFE input and output meters. These optional sensors
publish sampled RMS levels every 500 ms without sending audio. They add work
on the audio task, so remove the include after the comparison. A less negative
dBFS reading means a stronger signal at that point. The physical inputs and
the DSP output have different gain stages. These are neither sound pressure
measurements nor peak clipping counters.

Keep the master and player volume fixed. Compare quiet, playback alone,
speech alone and speech during playback at the same distance. Count actual
wake word activations separately. A low voice activity reading can mean
successful echo suppression or a microphone that is too quiet.
