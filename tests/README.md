# Test suite

The suite separates executable behavior checks from static architecture and
packaging checks. A source string assertion can protect a public symbol or a
packaging rule, but it is not evidence that a SIP, Home Assistant or browser
workflow works.

## Local commands

Create the regular test environment from `requirements-test.txt` and
`requirements-firmware-test.txt` for the ESPHome package/schema checks. Home
Assistant API tests use the matching environment in
`../ha-voip-lab/.venv`, or the interpreter selected by `HA_PYTHON`.

```bash
./scripts/test_suite.sh fast
./scripts/test_suite.sh software-full
./scripts/test_suite.sh peer
./scripts/test_suite.sh coverage
./scripts/test_suite.sh calls
./scripts/test_suite.sh ha
./scripts/test_suite.sh js-runtime
./scripts/test_suite.sh browser
./scripts/test_suite.sh browser-ha
```

Tests stop at the first failure by default. Use `--keep-going` only when an
independent failure inventory is useful. Use `--seed N` to reproduce generated
state-machine cases.

`calls` follows a small set of callers through answer, hold, transfer and
hangup. For the complete queue journey matrix, run
`"$HA_PYTHON" -m pytest tests/test_queue_call_paths_ha.py`. CI runs the same
301 reachable paths for an incoming trunk and for a local extension. Each
path stops when someone answers. Otherwise the caller reaches a ring group
directly or through a native HA automation. If nobody in the group answers,
the receptionist transfers the caller. The test checks the audio reaching
the caller, the destination, whether the same conversation resumes on
failure and which resources remain after hangup. The phones and the
conversation provider are simulated. No live trunk or AI account is needed.

`software-full` runs serially by default. CI splits it into the shards planned
by `scripts/software_shards.py`: each test file belongs to exactly one shard,
balanced with the measured durations in `scripts/software_shard_durations.json`,
and the `software` gate proves that the shards cover the unsharded selection
exactly once. A file without a measured duration is still assigned. Refresh the
table from the CI JUnit reports with `scripts/software_shards.py
update-durations`. `--shard I/N` runs one shard. `--parallel-shards N` runs all
of them at once on Linux, each in its own network namespace and temporary
directory because the suite binds fixed SIP and RTP ports. Reports go to
`--shard-results` (default `test-results`) and scratch data to `--shard-work`.

`software-full` includes the Node runtime tests and excludes the real-browser
cases. `browser` runs frontend Chromium regressions, including microphone/camera
selection and the first audio samples after a slow worklet download. Install
`requirements-browser-test.txt`, Chromium and FFmpeg for that suite. Missing
browser dependencies fail its preflight instead of silently skipping tests.
`browser-ha` runs coupled native HA and Chromium regressions from the same HA
file inventory as `ha`. Keep `HA_PYTHON` installed from
`requirements-ha-test.txt`; set `VOIP_BROWSER_PYTHON` explicitly to the separate
interpreter installed from `requirements-browser-test.txt`. Playwright runs in
that external process and is not installed into the native HA environment.
Both browser modes run in CI's `browser-presentation` job with separate JUnit
reports. The ordinary `ha` and `coverage` modes exclude `browser_real` and
`diagnostic_reference` cases.

```bash
PYTHON=/path/to/browser-venv/bin/python \
HA_PYTHON=/path/to/native-ha-venv/bin/python \
VOIP_BROWSER_PYTHON=/path/to/browser-venv/bin/python \
  ./scripts/test_suite.sh browser-ha --keep-going
```

`test_native_browser_authorization_chromium_ha.py` exercises the normal HA
session with real Chromium. Its isolated fixture supplies a short-lived HA
session token to the browser harness, then uses HA's own `/api/websocket`,
`auth/sign_path` and HTTP media middleware. The card receives its usual
`hass.connection`; there is no extra card login or SIP registration in the
browser. Two saved accounts and two HA users exercise real duplex PCM, one
media stream shared by cards in the same document, reload with the same
document identity, rejection of another page after disconnect, and permissions
on the other participant. Older codec fixtures intentionally supply their HTTP
identity at a synthetic boundary; they do not prove HA signed-path handling.

The same module includes a separate SIPp RTP echo witness. Together with the
four canonical RFC scenarios in `test_unprivileged_sipp_ha.py`, it uses ordinary
loopback UDP and needs no raw socket or network namespace. The echo witness
measures real Chromium microphone audio after a PCMU round trip through the
external SIPp process, then verifies ACK/BYE and resource cleanup. Echo does not
qualify an independent codec decoder, community packet capture or a physical
phone. Missing SIPp is an explicit skip, rejected by the result checker.
The shared-account variant registers the independent SIPp contact through the
ordinary Digest challenge and lets that SIP contact win. A separate Chromium
card for the same account then observes the connected call without opening a
microphone or media WebSocket. The browser itself still uses only its HA session.
SIPp's contact scenario completes real OPTIONS probes independently of the
INVITE/ACK/BYE dialog, so availability traffic is part of the witness.

`test_browser_controller_handoff_ha.py` checks that the HA user remains bound to
its participation across local/SIP transport changes and answered consultation
adoption. It also checks exact retained leg/media identities, failed publication
rollback, and a failed pickup retry by a different authorized HA user. Its
controlled media boundary qualifies ownership, separately from the real READY
and PCM measurements in the Chromium module.

```bash
"$HA_PYTHON" -m pytest -p pytest_homeassistant.plugins \
  tests/test_native_browser_authorization_chromium_ha.py \
  tests/test_unprivileged_sipp_ha.py \
  tests/test_browser_controller_handoff_ha.py \
  --junitxml=test-results/ha-session-and-sipp.xml -q
python scripts/check_test_results.py test-results/ha-session-and-sipp.xml
```

The coupled default codec matrix requires PCMU, PCMA, G722, L16, L24, PCM and
OPUS. Its G726-16/24/32/40 and G723 parameters are marked
`diagnostic_reference`, as is the independent G726 ITU corpus check. To select
all twelve codec cases and the private reference check explicitly, use the
native HA interpreter with the optional backends, FFmpeg and verified corpus
available:

```bash
VOIP_BROWSER_PYTHON=/path/to/browser-venv/bin/python \
VOIP_CODEC_REFERENCE_DIR=/path/to/verified-codec-corpus \
  "$HA_PYTHON" -m pytest \
  tests/test_shared_account_codec_media_ha.py \
  tests/test_g726_named_rtp_oracle_ha.py \
  tests/test_g72640_itu_reference_ha.py \
  -m "ha and not live" --junitxml=test-results/codec-reference.xml -ra
python scripts/check_test_results.py test-results/codec-reference.xml
```

Missing optional backends or corpus remain explicit skips and do not qualify
that reference run. G726-40 uses an external ITU STL reference at revision
`5a9febb4793df3922dffbd0ea68e040de6278de3`, described by
`itu-stl-g726/reference.json` under the corpus directory. Its source, adapter
and binary hashes, then both bit-exact corpus directions, are checked before
the peer uses it. Reference sources and binaries stay outside the repository.
`js-runtime` selects the Node tests without launching Chromium.
The real JPEG normalization and codec-to-codec RTP regressions run in the HA
environment, where their runtime dependency and FFmpeg are installed. Their
controlled media-owner adapter is restored after each test, so collection order
does not supply missing HA imports or replace another test's runtime lookup.

CI keeps separate JUnit artifacts for software, Home Assistant and browsers.
`scripts/check_test_results.py` rejects empty reports, failures, errors and
skipped cases. A test deliberately assigned to a different suite is deselected,
not counted as a pass. An optional local dependency can still cause a direct
pytest invocation to skip a test; that result is not a completed CI gate.

`peer` runs sanitized Zoiper, Wildix, FRITZ!Box, registrar, DTMF and Assist
regressions in separate Python processes. This prevents Home Assistant test
stubs from making protocol results depend on collection order.

The generated qualification matrix is only a scenario catalog. Its tests prove
that intended axes are listed, not that calls were executed. Release evidence
must come from executable peer and live-device runners.

Mutation testing is intentionally refused in the primary checkout. Create a
disposable linked worktree at a committed milestone, install
`requirements-mutation-test.txt`, then run `./scripts/test_suite.sh mutation`
there. This keeps generated mutants and deliberate failures away from local
device YAML edits. The score gate is 63.5 percent and covers selected lifecycle,
endpoint, SIP transaction and video relay modules. Raise the floor only after a
complete run from a clean committed worktree.

If a selected production module imports Home Assistant, keep the regular test
environment as `PYTHON` and provide the HA laboratory interpreter separately:

```bash
HA_PYTHON=/path/to/ha-venv/bin/python ./scripts/test_suite.sh mutation
```

The runner adds only the HA packages to the mutation process and disables
unrelated pytest plugin auto-loading. This preserves Hypothesis and mutmut from
the regular environment without loading HA's complete Bluetooth/DBus test
stack.

## Layers

- `unit`: protocol parsing, codecs, value objects and lifecycle primitives.
- `integration`: multiple production modules running together without a live
  external peer.
- `ha`: the real custom integration loaded by Home Assistant and invoked
  through supported service APIs.
- `browser`: frontend modules executed by Node or a browser runtime.
- `architecture`: source layout, YAML, documentation and packaging policy.
- `fault`: focused cancellation, stale-callback and partial-failure checks.
- `mutation`: deliberate faults and mutation qualification.
- `live`: opt-in HA, SIP peer or physical-device qualification.

Coverage is measured from executable behavior tests and excludes architecture
contracts. The statement and branch floor is a regression guard, not a quality
score. Critical lifecycle code still needs fault injection, generated state
sequences and complete peer-observed call tests.

## Adding a regression test

Reproduce the failure first, then assert the externally observable result. For
call lifecycle changes, cover setup, both termination legs and cleanup of
session owners, sockets, RTP ports and media tasks. For async tests, prefer
events and bounded waits over fixed sleeps.

Static source checks are appropriate only for rules that are static by nature,
such as forbidden dependencies, public file layout or compile-time gating.
Do not use them as substitutes for calling production code.

## Independent community SIP peers

The Dahua and Hikvision packetization witnesses and H.264 panel direction test
are a dedicated local peer lane. They are marked `ha` and `live`, since SIPp
PCAP playback and tcpdump need raw sockets. Ordinary native HA runs select
`not live`; deselection of these cases does not qualify interoperability.
Keep all three modules in the HA test inventory so the fake-HA process never
imports their native fixtures. The small Dahua offer-seed tests remain in the
ordinary native HA lane.

Run the independent lane explicitly on Linux with a matching native HA test
interpreter, SIPp with PCAP support, baresip with `avcodec`/`fakevideo`, FFmpeg,
tcpdump, tshark and capinfos installed:

```bash
HA_PYTHON=/absolute/path/to/native-ha/bin/python \
  scripts/run_community_peer_tests.sh \
  /absolute/path/to/private-evidence \
  /absolute/path/on/persistent-disk/peer-work
```

The script requires noninteractive sudo for a private network namespace,
SIPp playback and capture. It fails preflight when those privileges or tools
are unavailable. It enables only loopback inside that namespace, returns
pytest to the invoking user, and grants no capabilities globally. Evidence
and persistent scratch must be outside the source checkout; pytest and its
files retain the invoking user's ownership. tcpdump drops to that user after
opening its capture socket and before creating private capture files. Existing result files are not reused.

A completed lane requires all twelve test cases, no skips, decoded tones in
both directions, FFmpeg-decoded video frames and zero call resources after
hangup. The runner checks JUnit with `check_test_results.py` and verifies each
packet capture with capinfos. It neither contacts deployed HA instances nor
calls or flashes physical devices. A direct pytest invocation without the
explicit peer command skips the privileged cases with a reason; that invocation
is not a completed independent-peer gate.
