# Optional static images for the Waveshare S3 360-pixel layout

The default configuration uses ESPHome's file images. To enable lossless
compression of the ten static assistant, error and mood pictures, set this
substitution in the device YAML and regenerate with ESPHome 2026.12 and
LVGL 9.6.0.

```yaml
substitutions:
  lvgl_lz4_static: true
```

The build host needs a shared `liblz4` with the high-compression API. Each
PNG is resized and converted with ESPHome's RGB565 encoder. Code generation
checks that the LZ4 block decodes byte for byte before embedding it. The
eight idle animation frames and Sendspin cover art keep their usual paths.
Set the substitution to `false` or remove it to return to the default.

Use these images only through LVGL widgets. The wrapper provides a compressed
LVGL descriptor and leaves ESPHome's raw pixel plane empty. Direct pixel
reads and non-LVGL display drawing are unsupported.

LVGL's built-in decoder needs a contiguous 259,200-byte pixel buffer per open
360 × 360 image, plus alignment and metadata. ESPHome initially targets PSRAM
for these buffers. With LVGL 9.6.0 and an unused image cache, the first
360 × 360 widget enables a 259,200-byte cache budget. Partial redraws can
reuse one decoded surface during a refresh. At refresh completion each
registered static image drops only its own descriptor. A different image
can transiently require a second buffer before LVGL evicts the first.
Existing user caches retain their own size and eviction policy.

A payload size estimate excludes decoder code and linker padding. Check actual display latency, memory pressure and audio
continuity on the board before adopting this option.

For the host comparison, set `LVGL_HOST_SOURCE` to the managed LVGL 9.6.0
source directory and run `python -m pytest -q tests/test_lvgl_lz4.py`.
The test generates the public WS3 configuration twice and uses LVGL's own
decoder to compare each static image with ESPHome's ordinary pixel data.
