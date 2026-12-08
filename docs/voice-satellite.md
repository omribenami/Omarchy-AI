# Voice satellite

A voice satellite is an ESPHome voice-assistant speaker (for example a Home
Assistant Voice Preview Edition) in another room. It wakes on the desktop's
own wake word and then holds a live conversation with the same assistant:
the same tools, context and announcements as a call at the computer, and
you can interrupt her while she speaks.

Code: `src/omarchy_ai/voice/satellite.py`.

## How it works

An ESPHome voice assistant is turn-based: wake word on the device, one
request, the microphone closes, one reply. Two things are changed:

1. **The wake word is found on the desktop.** The firmware streams its
   microphone continuously over the ESPHome native API. Omarchy AI runs the
   same openWakeWord model, threshold and trigger count on that stream as on
   the desktop microphone (`voice/wake.py`), so any wake word trained for
   the desktop works on the satellite. openWakeWord models cannot run on the
   device itself (it runs microWakeWord models).
2. **Her speech does not use the device's reply stage**, which closes the
   microphone. It is played by the device's media player as an announcement,
   an MP3 stream fetched from the desktop, while the microphone keeps
   streaming. The device's echo cancellation keeps her from hearing
   herself.

The microphone audio leaves the device all the time, to this desktop only.
It is sent to Gemini only between a wake word and the end of that
conversation. With the desktop off, the satellite shows "not connected".

## Firmware

Start from the device's stock ESPHome configuration and change:

```yaml
voice_assistant:
  use_wake_word: true            # the assistant finds the wake word
  on_client_connected:
    - voice_assistant.start_continuous:   # instead of micro_wake_word.start
```

With `start_continuous`, `voice_assistant.is_running` is always true. The
stock Voice PE configuration uses it to mean "a conversation is going on"
(the centre button, un-ducking the music, `on_end`). Replace those checks
with a flag that `on_start` sets (the assistant sends `RUN_START` at the
wake word) and `on_end` clears; in `on_end`, wait for
`media_player.is_announcing` to end instead of for the assistant to stop.
The on-device `micro_wake_word` must not start or stop the assistant any
more. For a button that starts a conversation without the wake word, call
`id(va).set_use_wake_word(false)` before `voice_assistant.start_continuous`
and set it back to `true` in `on_start`.

Keep the API encryption key the device already has, or set a new one.

## Setup

In `~/.config/omarchy-ai/config.yaml`:

```yaml
satellite_host: 192.0.2.10        # the device
satellite_http_port: 8767         # the device fetches her speech here
```

Put the device's API encryption key (base64) in
`~/.config/omarchy-ai/satellite-key`, mode 0600, and let the device's
network reach `satellite_http_port` on the desktop (firewall). Only one
client can hold a device's voice-assistant subscription: disable it in Home
Assistant, or in whatever else serves it. Restart `omarchy-ai.service`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `satellite_silence_seconds` | 20 | The conversation ends after this long without anyone speaking |
| `satellite_quiet_hours` | unset | `"HH:MM-HH:MM"` (local time, may cross midnight): inside it a speaker never starts a conversation by itself; one the user opens still answers |
| `satellite_mic_gain` | 1.0 | Multiplies the device's microphone level, for the wake word and the conversation |
| `satellite_wake_threshold` | unset | Wake threshold for this far-field speaker; unset uses `wake_threshold` |
| `satellite_speech_rms` | 800 | Level (after gain) that counts as the user speaking, for the stuck-turn guard |
| `satellite_talk_channel` | 0 | Which microphone channel goes to the model when the device sends two. On a Voice PE both carry the same signal, made by its XMOS chip from both microphones (echo cancelling, interference cancelling, noise suppression): 0 also has the chip's auto gain, 1 does not, so 1 arrives 40-57 dB quieter, already cut to 16 bits, and too coarse to understand once raised. The wake word always uses the first |
| `satellite_near_gate` | 0 | Near-speaker gate for a two-channel device (Voice PE): the first channel reaches the model only while the second, which keeps the true loudness, is over this bar (frame RMS); otherwise the model gets silence, so talk across the room neither cuts her off nor keeps her waiting for a turn to end. Used as is for a conversation started by the button or by her; 0 is off. `satellite_near_gate_2` for the second speaker |
| `satellite_near_share` | 0.3 | After the wake word, the bar is this share of how loud the word arrived on the second channel (a caller across the room is heard from there), between `satellite_near_min` (100) and `satellite_near_gate` |
| `satellite_near_barge` | 2.0 | While she speaks the bar is this many times higher, and must be passed for 200 ms |
| `satellite_wake_phases` | 1 | 2 also looks for the wake word on the first channel shifted by 40 ms, with its own model: words the frame boundaries cut still wake her |
| `satellite_wake_min_level` | 0 | Two-channel device: a wake word quieter than this on the second channel (frame RMS) is ignored, so a far-away TV or video does not wake her; 0 is off. `satellite_wake_min_level_2` for the second speaker |
| `satellite_display_speaker` | unset | Exclusive satellite host for every notification requested by a wall display; if unavailable, the notification is not spoken elsewhere |

### Showing the conversation somewhere else

`satellite_state_command` names a program of yours. It is started with the
assistant and reads one JSON object per line on its standard input:

```json
{"state": "listening"}
{"state": "speaking", "level": 0.42}
{"state": "idle"}
```

`level` is her voice level (0 to 1), ten times a second, timed to when the
speaker plays it. The state is repeated every few seconds while a
conversation is open, so a display can time out on its own if the lines
stop. Use it to drive a wall display, a light, or anything else.

The same program gets the questions background tasks wait on:

```json
{"question": "open", "id": "20261028-101500-ab12cd.1", "text": "Which screen should I mirror?", "speaker": "192.0.2.10"}
{"question": "answered", "id": "20261028-101500-ab12cd.1", "speaker": "192.0.2.10"}
```

`speaker` is the speaker the task was asked on ("" if none); a question that
ends without an answer is `withdrawn`. Open questions are sent again every
minute. A question of a task asked on a speaker is said on that speaker
first; unanswered there, or with no speaker listening, it goes to the phone.

A display can have her ask an open question on a speaker, so it is answered
out loud: put a random token of yours in `~/.config/omarchy-ai/satellite-ask-token`
(`satellite_ask_token_path`, mode 0600) and POST
`{"token": "...", "id": "<question id>", "speaker": "<host, optional>"}` as
plain text to `http://<this computer>:<satellite_http_port>/question/ask`.
Only an open question's own words can be said this way; without the file
the route is off.

`OMARCHY_AI_WAKE_DIAGNOSTICS=1` logs the satellite's best wake score and
level every 5 seconds, for choosing the gain.
