# Development tools

These tools are development and qualification helpers. They are not installed
with the Home Assistant integration.

## Standard local gate

`voip_dev_check.py` runs the fast source, schema and JavaScript checks used
before the full pytest suite.

The deterministic simulator is under `simulator/`:

- `contract_simulator.py` owns the simulated call state;
- `scenario_runner.py` executes checked-in scenarios;
- `simctl.py` is the small command-line client.

Use `scripts/run_virtual_device_tests.sh` instead of starting those processes
individually.

## Live Home Assistant qualification

Each live runner owns a distinct topology:

- `browser_phone_matrix.py` covers one browser phone against SIP peers;
- `local_softphone_live_matrix.py` covers browser-to-browser clients of SIP accounts;
- `ring_group_live_matrix.py` covers first-answer, cancellation and cleanup;
- `inbound_routing_qualification.py` covers registered and trunk ingress;
- `live_voip_qualification.py` covers the general ESP and Home Assistant call
  matrix;
- `browser_phone_card_trace.py` records frontend state transitions.

`live_voip_qualification.py --esp-host ADDRESS` overrides a stale DHCP address
without changing the checked-in device matrix.

When the physical ESP member is unavailable,
`ring_group_live_matrix.py --skip-esp-winner` still qualifies every browser
winner, decline, cancellation and cleanup path. This is not a substitute for
the separate ESP winner qualification.

The isolated Home Assistant environment and browser-token refresh workflow are
documented in [`ha_voip_lab/README.md`](ha_voip_lab/README.md).

## Video qualification

`sip_video_peer.py` generates controlled SIP video offers and media.
`sip_video_browser_probe.py` validates card ownership, negotiated media and
rendered browser output. Use separate peer runs for codecs whose encoders
cannot be switched reliably inside one process.

Checks that inspect packet captures require `dumpcap` and `capinfos`. On Ubuntu
both are provided by `wireshark-common`; install them before starting a capture.

## Device diagnostics

Use [`qualify_esp_session.py`](qualify_esp_session.py) and
[`qualify_dashboard_session.py`](qualify_dashboard_session.py) with the
[grouped-session procedure](../docs/FINAL_SESSION_HARNESS.md).
The session collector follows the
[ESP screenshot contract](../docs/ESP_SCREENSHOT.md); screenshots and host plans
do not themselves qualify physical media. For identified profiling runs, use
[`esp_profile.py`](esp_profile.py) and the
[profiling procedure](../docs/TESTING_AND_DEBUG.md#esp32-s3-profiling-without-application-probes).

`jtag_snapshots.py` captures bounded intrusive task snapshots.
`analyze_jtag_snapshots.py` summarizes the resulting GDB logs. Neither tool is
an audio-quality test because halting the target disturbs real-time media.

### Micro wake word analysis

Install the optional host dependencies from `tools/requirements-mww-analyze.txt`.
`mww_analyze.py` inspects PCM levels, clipping and capture gaps, and replays
16 kHz mono audio through a stateful frontend and model. It follows ESPHome's
integer feature quantization and decision window. Host results require a
separate comparison with the identified target firmware.

```bash
python tools/mww_analyze.py analyze captures/ --output levels.json
python tools/mww_analyze.py replay phrase.wav --output replay.json
python tools/mww_analyze.py compare before.wav after.wav
```

The official-corpus replay tests are opt-in through `MWW_TEST_CORPUS`. That
directory must contain an identified `manifest.json` and the corresponding WAV
files.

Model/corpus replay and the Playback Diagnostics Xtensa assembly check carry
the `diagnostic_reference` marker. The normal `fast` and `software-full` suites
exclude these six reference-dependent cases; the dependency-free diagnostic
tests remain in those suites. CI still rejects every skipped, failed or errored
test in its selected mandatory suites.

To execute the reference checks, install the optional requirements, provide
`MWW_TEST_CORPUS` and `PLAYBACK_DIAGNOSTICS_COMPILE_COMMANDS` pointing to the
identified corpus and an existing diagnostic firmware compile database, then run:

```bash
python -m pytest tests/test_mww_analyze.py tests/test_playback_diagnostics.py \
  -m diagnostic_reference --junitxml=reference-results.xml
python scripts/check_test_results.py reference-results.xml
```

## Deployment helper

`deploy_ha_voip_stack.sh` is only for an explicitly authorized development
deployment. It installs the exact local component with `rsync --delete`,
restarts Home Assistant and waits for initialization. Backup is off by default
(`HA_CREATE_BACKUP=0`); request it explicitly when needed:

```bash
HA_CREATE_BACKUP=1 tools/deploy_ha_voip_stack.sh
```

The default SSH target is `hass`, independently of any HA URL used by a test.
Review target, paths, service and component-only backup/rollback limits in the
[deployment procedure](../docs/TESTING_AND_DEBUG.md#candidate-qualification)
and the helper's `--help` before running it.
