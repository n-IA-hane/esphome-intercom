# Display avatars

Raven is the default in the FULL profiles with an avatar. To use the other
character, add this entry to your existing `substitutions` block.

```yaml
substitutions:
  ai_avatar: n-IA-hane
```

Only the selected character and panel size go into the firmware. Both themes
include animated idle, listening, thinking, happy, angry and neutral states,
plus five stills for startup, errors and timer expiry.

| Display | Image | Animation cadence |
| --- | --- | --- |
| Spotpear Ball V2 | 240 × 240, circular | 8 fps |
| Waveshare S3 LCD V2 | 360 × 360, circular | 8 fps |
| Waveshare P4 | 400 × 400, square | 10 fps |

The [LVGL Media player](https://github.com/n-IA-hane/esphome-lvgl-media)
reads indexed JPEG frames directly from the firmware. No FFmpeg or additional
encoder installation is needed for these prebuilt files.

For replacement artwork, sample the source at the desired rate before
compression. Preserve the loop blend and return sequence. The P4 clips use
baseline 4:2:0 JPEG with BT.601 video levels for the hardware decoder. The
S3 clips use full levels. The P4 n-IA-hane animations use optimized JPEG
quantization and Huffman coding to fit the 32 MB dual OTA layout. Check
the application slot size if you enable more features.
