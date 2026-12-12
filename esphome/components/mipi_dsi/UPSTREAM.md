# Upstream alignment

Base revision for ESPHome 2026.12.0b3 is
`ab3a972e4143dc1e7255253b0943829ee3fae25b` under
`esphome/components/mipi_dsi`. The driver retains the upstream DCS brightness
commands, panel models and PSRAM execution checks. Original and local hashes
are recorded in `esphome/upstream_sources.json`. Model tables, clocks, timings,
AXI priorities and upstream IDF 5/6 setup are retained.

## Bounded display-owner additions

- `draw_rgb565_transformed` accepts a public PPA operation and a bounded source
  buffer. It composes the display rotation once, scales and converts directly
  into the DPI-owned RGB565 framebuffer, then submits that rectangle. The
  rectangle is logical and the supplied operation has rotation zero. Input
  pixel modes include packed YUV420; no codec or renderer state lives here.
- The display's PPA client requests 16-byte bursts instead of the SDK
  default of 128 bytes to reduce contention with continuous DSI reads from
  PSRAM during scrolling. This can increase transform time. The camera and
  LVGL drawing clients retain their own settings.
- Normal little-endian RGB565 bulk rotation uses the same display owner.
  A single mutex covers transformation, compatibility-canvas mirroring and
  panel transfer completion. The producer retains its source until return.
  Admission is checked after acquiring ownership and again after completion.
- Completion supports both an ISR callback and the synchronous task callback
  used by IDF's no-copy submission. A stale binary token is drained before
  each submit. A rejected submit never waits for a missing callback.
- `copy_frame_buffer_rgb565` copies the completed, composed framebuffer into
  caller storage, without exposing a framebuffer pointer or forcing LVGL to
  redraw. It returns false when busy or when an uncommitted scalar UI update
  exists. Default output is logical owner orientation. Its optional rotation
  is additional clockwise rotation, independent of LVGL configuration.
- A compatibility canvas is seeded from the current DMA framebuffer under the
  same owner and M2C synchronization, and subsequent direct writes mirror into
  it. This prevents a later scalar flush from restoring stale background.

Schema capability IDs live under `CORE.data["mipi_dsi"]` as
`rgb565_transform_ids` and `framebuffer_readback_ids`. Hardware-rotation metadata
is declared only for the little-endian RGB565 transform path. The provider does
not configure LVGL acceleration, choose an SDK version, change DMA priorities,
or own a media lifecycle. There is no optional `use_ppa` presentation path.

## Synchronized presentation on P4 FULL

The [FULL package](../../../packages/lvgl/p4_full_refresh.yaml) selects two
DPI buffers before display setup. ESPHome maps LVGL draw start and end to
`LV_EVENT_RENDER_START` and `LV_EVENT_REFR_READY`. During a refresh, the
display collects native rectangles in the back buffer. Outside a refresh,
a direct video write presents immediately. A screenshot cannot capture an
unfinished batch. The phone-only and standalone paths retain one buffer.

The [IDF 6.1.1 driver](https://github.com/espressif/esp-idf/blob/v6.1.1/components/esp_lcd/dsi/esp_lcd_panel_dpi.c#L657-L669)
selects an existing framebuffer without a copy. Its color callback fires
before the next scan. The [DMA callback](https://github.com/espressif/esp-idf/blob/v6.1.1/components/esp_lcd/dsi/esp_lcd_panel_dpi.c#L84-L104)
selects the next scan buffer before signaling completion. An interrupt may
already have selected the old buffer at submission. Drain stale events and
require two fresh completions before writing to that buffer again. A timeout
stops display writes to avoid overwriting a live buffer. Recheck both ordering
assumptions on SDK changes. See also the [native presentation proposal](https://github.com/esphome/esphome/pull/23332).

The old buffer needs only the previous changes outside the new rectangles.
For repeated full-screen scrolls no background copy is needed. After 16
rectangles the driver repairs any gaps and tracks a conservative full-screen
region. This bounds bookkeeping without dropping updates. The
[Espressif partial rotation example](https://github.com/espressif/esp-iot-solution/blob/11ba5269a35a5a37f1fdb9982352b26091bf7f94/components/display/tools/esp_lvgl_adapter/src/display/bridge/v9/lvgl_bridge_v9.c#L3027-L3085)
uses a similar repair step. The display here tracks its own writes, including
direct video, without accessing LVGL internals.

For a diagnostic build add `-DUSE_MIPI_DSI_FRAME_STATS` to
`esphome.build_flags`. Calling `id(main_display).dump_frame_stats();` from
the main loop snapshots and resets the counters when the display lock is
available. Compare two calls bracketing the same scroll. Wait time measures
buffer acquisition, repair includes background copies, PPA measures transforms
and submit measures the IDF switch request. These are elapsed times, with no
per-frame logging.

## Evidence and limits

The complete driver is compiled by ESPHome's canonical C++ host runner with
public SDK-boundary doubles for IDF 5 and 6. Cases compare pixels with the
ordinary scalar Display implementation, exercise UI/video ownership and
readback, and check transfer-error and completion boundaries. The doubles do
not qualify hardware colour conversion, panel behaviour, speed or PSRAM margin.
Those require the same firmware and physical workload before promotion.

The remaining delta is intended for an explicit upstream proposal. Remove it
only after the official provider supplies and qualifies these ownership,
transform and readback contracts together. C++ runtime files retain ESPHome's
GPLv3 license; Python and other files retain MIT. See
`licenses/ESPHOME-LICENSE.txt` and `THIRD_PARTY_NOTICES.md`.
