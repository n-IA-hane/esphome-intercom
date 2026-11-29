# Session collectors and validation

These helpers support an external test driver with device observations,
call-scoped media validation and cleanup checks. Importing them performs no
physical action. Host receipts and preparation plans do not establish physical
or acoustic qualification. The evidence gate remains in
[`qualification/evidence.py`](../qualification/evidence.py),
[`qualification/registry.py`](../qualification/registry.py) and
[`scripts/run_hil_qualification.py`](../scripts/run_hil_qualification.py).
Unsupported scenarios fail until measured producers and validators exist.

## Preparation CLI

[`tools/qualify_esp_session.py`](../tools/qualify_esp_session.py) writes a plan
without running a device session:

```bash
python tools/qualify_esp_session.py \
  --head <exact-intercom-commit> --candidate-id <identified-candidate> \
  --output evidence/session-plan.json
```

The output must be a new file. It reports `prepared`, with physical and acoustic
checks `not_run`. The CLI has no live execution switch.

## ESP observations and screenshots

`EspObserver(client)` uses the driver's API client. Its
`open(expected_mac=..., expected_build=...)` verifies the exact device MAC and
compilation identity before enabling service calls. State is keyed by entity
domain and key. `close()` releases subscriptions and the connection; identity
failure also closes the connection.

`screenshot(base_url, output, expected_size=..., checkpoint=...)` observes the
native screenshot ID/status before requesting a capture. Completion requires a
fresh ID and Ready status. Busy, Capturing and native errors are rejected.
`validate_screenshot_response()` validates the exact URL, HTTP status, MIME,
ETag, complete JPEG and decoded geometry. The ID/status are rechecked after
download, and output creation is exclusive.

The optional `checkpoint` callback supplies a native scene snapshot before and
after capture. A changed or unstable scene fails. Without that callback the
result reports `scene_verified: false`; the image alone does not establish page
semantics or physical panel behavior. Unchanged idle pixels are valid for a
fresh capture ID. See [screenshot setup](ESP_SCREENSHOT.md) for firmware options.

## SIP and media validation

[`qualification/final_session.py`](../qualification/final_session.py) provides
reusable validators:

| API | Validated contract |
| --- | --- |
| `decode_pcap_l16()` | Capture integrity through capinfos, explicit tuple/SSRC/PT selection, independent big-endian L16 decoding, payload size, RTP sequence/timestamp continuity and a nonzero observation window |
| `validate_register_pair()` | REGISTER transaction, account identity and requested/accepted Contact |
| `validate_notify()` | Subscription identity and event content, including dialog-info versions and message-summary counts |
| `decode_dtmf_events()` | RFC4733 event payloads, with duplicate terminal packets counted once |
| `run_owned_case()` | Action result, cleanup and authoritative quiescence snapshot |

Decode each media direction separately against its actual negotiated SDP.
Nonzero waveform RMS establishes signal energy, not semantic content, sample
integrity or acoustic quality. REGISTER and subscription helpers inspect
captures; they do not act as SIP clients.

`run_owned_case()` preserves action failure even if cleanup succeeds and retains
the primary error when cleanup also fails. Cancellation still runs cleanup.
It refuses a non-idle baseline. Public idle state alone does not replace the
runtime's authoritative cleanup snapshot.

## Dashboard driver integration

[`tools/qualify_dashboard_session.py`](../tools/qualify_dashboard_session.py)
provides `DashboardSession` for a real browser driver. The caller supplies the
browser page, owner/peer state, authoritative runtime snapshot, `stage_peer`,
`measure_media` and `cleanup_peer` callbacks. Ordinary DOM button clicks drive
the shipped Dashboard. Cleanup hangs up only the observed Call-ID; the peer's
cleanup callback still runs when the GUI fails before identifying a dialog.

`verify_served_frontend(base_url, source)` accepts a loopback URL and compares
served Card, engine, Dashboard/model/view hashes with the selected source tree.
`DASHBOARD_SAMPLE` reads published store data and DOM without requesting media,
capability discovery or rendering changes.

`validate_browser_pcm(capture, request_ids=...)` decodes both directions from the
maintained `BrowserAudioCapture`. Supply the current call's request IDs observed
in CDP socket URLs. Samples from an earlier call do not satisfy its media window.
The outer driver owns browser authentication, SIP peers and media capture.

For evidence format and available test layers, see
[testing and debug](TESTING_AND_DEBUG.md) and the [test matrix](voip_test_matrix.md).
