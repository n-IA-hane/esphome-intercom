# Upstream alignment

ESPHome 2026.12.0b3 source commit
`ab3a972e4143dc1e7255253b0943829ee3fae25b`,
`esphome/components/speaker_source`. The machine-readable reference, original
upstream hashes and exact local file hashes are in `esphome/upstream_sources.json`.

## Remaining adaptations

- Retire a terminal source error through the existing STOP and IDLE cleanup.
- Preserve queued media and replacement ownership without retrying failed items.

ERROR belongs only to the active or pending source. STOP joins that source's
workers, and the existing IDLE handler releases its speaker and pointers without
advancing the failed item twice. A new PLAY_URI fences the previous source before
replacing its playlist, so its delayed ERROR cannot remove the replacement.
An owned asynchronous ERROR is treated as terminal even under repeat; remaining
playlist order and the other pipeline are retained. Immediate play_uri refusal
keeps the upstream policy.

The player calls the upstream `drain()` when a source becomes idle. Before
starting another item it waits for the speaker to stop or report
`is_played_out()`. A format change still requires a full stop. This prevents
dropping the last DMA frames while allowing a drained speaker to stay open.
The component adds no task, timer or state owner. This broader delta was contributed as a
[follow-up to PR22118](https://github.com/esphome/esphome/pull/22118#issuecomment-6914576261),
with a [public tested snapshot](https://github.com/n-IA-hane/esphome/blob/0772fe5368500b8144422f42bb68cbf449756f7e/tests/components/speaker_source/speaker_source_stop.cpp).
The existing PR addresses a narrower startup-error stall. Treating an ERROR as
terminal under repeat is an explicit proposal to its author, not accepted
upstream behaviour. PR22118 alone does not establish equivalence with all the
local terminal-error and replacement contracts.

Host cases enter through MediaPlayerCall, MediaSourceListener reports and the
real component loop. Natural end, startup/runtime errors, delayed IDLE,
replacement, repeat modes and independent announcement/music state are covered.
The canonical ESPHome host runner exercises both the player and
real HTTP-worker/PCM cleanup. This covers a drained speaker with pending
frames, a failed source under repeat and delayed IDLE after replacement.
Acoustic behaviour and resource headroom require separate board tests.

Use `scripts/export_fork_diff.py` to export the focused source delta against the
recorded upstream commit. These files retain the ESPHome split license: C++
runtime files are GPLv3, Python and other files are MIT. See
`licenses/ESPHOME-LICENSE.txt` and `THIRD_PARTY_NOTICES.md`.
