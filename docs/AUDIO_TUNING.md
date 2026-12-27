# Audio best practices for calls and Assist

The YAML gains are starting points. Two units with the same board can need
different settings because the enclosure, speaker, mounting and distance to
your mouth change what reaches the microphone. Keep a separate profile for
each device and check the values it actually restores after a restart.

If Assist understands you but callers say you sound distant, try **VoIP TX Gain**
first. If you have to shout over music, turn **Master Volume** down one step
and try again. Both changes leave the microphone calibration intact.

On the Waveshare S3 Box V2, open the ESP device in Home Assistant or
**Options** on the FULL display. The table uses the Home Assistant names.
On the display, look under **Audio** for the shared controls and **VoIP**
for the call microphone.

| Control | What changes |
| --- | --- |
| **Microphone Gain (pre-processing)** | **Microphone input gain** on the display. The ES7210 preamplifier changes the level of the physical microphones before digitization and echo cancellation. Raising it also amplifies room noise and sound from the nearby speaker. Clipping here affects wake words, Assist and calls. |
| **AEC Reference Gain** | Sets the input level of a separate electrical copy of speaker playback. The echo canceller uses it to distinguish playback from your voice. A weak or distorted reference can leave audible echo. This slider leaves speaker loudness unchanged. |
| **Auto Gain Control** | **Automatic gain** on the display. The audio front end (AFE) adjusts speech level as you move closer or farther away. Compare it on and off if background noise rises between words or your voice changes volume abruptly. Box V2 AFE defaults to off. Standalone echo cancellation (AEC) omits this switch. |
| **Mic Gain** | **Software microphone gain** on supported phone profiles without Assist. It scales the processed microphone signal before distribution. FULL with voice keeps this stage at unity. Digital gain also raises residual noise and cannot recover clipped speech. |
| **VoIP TX Gain** | Enabled by default on FULL with voice and VoIP, optional on other profiles. Changes only the audio you send to the other party, whether you placed or answered the call. The range is -20 to +20 dB in 1 dB steps. A +6 dB change roughly doubles signal amplitude. At +20 dB it is ten times as high, including residual echo and noise. At 0 dB the signal passes unchanged. Wake word detection, Assist, echo cancellation and incoming audio keep their levels. |
| **Master Volume** and media player volume | Master controls the whole speaker, including incoming calls and calibration sounds. **Playback volume** on the display controls the media player, including music and spoken Assist replies. Lower playback volume if the caller sounds right but the music is too loud. |

**Check the saved values first.** The [Box V2 board profile](../packages/audio/profiles/waveshare-s3-box-v2-common.yaml)
starts the microphones at 0 dB and the reference at 24 dB. The device restores
saved gains and Master Volume after a restart. Changing a YAML default and
reflashing can leave an earlier adjustment in effect. Check the value the
device reports after moving a slider. The codec accepts discrete gain settings.

If your firmware includes the [level sensors](../packages/diagnostics/tdm_levels.yaml),
compare **Primary microphone input level** and **Secondary microphone input level**
with **AFE output level** while speaking. The meters show signal level in dBFS.
A reading of -20 dBFS is louder than -40 dBFS. The gain sliders show how much
you amplify or attenuate the signal in dB. A 0 dB gain setting leaves it unchanged.
These meters average samples, so a brief overload can escape the display.

## Tune one control at a time

1. Write down both volumes, the gains and the processing switches. From your
   usual spot, say the wake word five times in a quiet room. Ask the same short
   question each time and count successful wakes and correct answers separately.
   Make an audio call and ask the other person to listen to a fixed sentence.
2. If speech is weak across all three tests, try raising microphone input gain
   by 3 dB, for example from 0 to 3 dB. Repeat with a louder voice. Back off
   if consonants sound harsh or break up. If only the caller hears a quiet
   voice, try +2 dB of VoIP TX gain from 0 dB instead. These are comparison
   steps. Keep the lowest gain that gives clear speech at your usual distance.
3. Replay the same few seconds of music, then a passage with overlapping voices.
   Leave the player fixed. Try lowering Master Volume by five percentage points
   if wake words get lost. If callers hear themselves, check **Echo Cancellation**
   and, where available, **Playback reference level**. It should rise with
   playback. Compare a 3 dB reference change only if the signal is weak or
   overloading. Raise it for a weak signal and lower it for overload.
4. If you enabled the optional [wake filter](../packages/README.md#optional-wake-filter-on-box-v2-full),
   it uses both microphones and the reference specifically for Micro Wake Word.
   Changing either hardware gain makes detection fall back to the regular
   processed microphone. Restore the calibrated pair or recalibrate once the
   gains are settled. End calls, Assist and playback first. Calibration plays
   two test sounds. Wait for **Calibrated**. If you see **Clipping**, lower
   Master Volume and repeat.
5. Test the combination you actually use. Start the same music, ask Assist a
   question over it and have someone call while the spoken reply is playing.
   Answer and talk over the other person's speech. Check that both of you
   remain intelligible, note which streams get quieter or pause, then hang up
   and check playback and wake word detection again. Repeat from the same
   position after each change. Keep the previous setting if the result gets worse.
