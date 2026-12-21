# Echo cancellation

Music and Iris's own voice come out of the same speakerphone the microphone sits in. A noise
suppressor cannot remove them; an echo canceller that is given what the speaker played
can. Nothing here is live: this page covers the recorder that collects the test data, the
offline pipeline that scores a canceller on it, and the PipeWire configuration that would
put one in front of the listener later. The tools are in `tools/echo-cancel/`.

## What the hardware already does

The EMEET speakerphone is documented as cancelling echo in its own firmware ([Music](music.md)).
The USB descriptors list only feature units (volume and mute) and no processing unit, so the
cancellation is not exposed or switchable from the host; whether it is enough can only be
told by recording, which is what the capture below is for. Indirect evidence is in the
room log: music-time clips are not louder than other clips, and the voice activity detector
decodes far fewer utterances while music plays than when it does not.

## Capture: the microphone and the speaker together

`tools/echo-cancel/capture.py` records only while Soloist is the active Connect device and plays
(`soloist ctl now --json`, read every 5 s). It opens two PipeWire capture streams at 16 kHz
mono s16: the microphone (`SRC`) and the monitor of the playback sink (`IRIS_SINK`, with
`stream.capture.sink=true`), which carries what is sent to the speaker, the music and Iris's own
voice included. Nothing is opened while no music plays, and a stretch is closed 20 s after the
music stops.

```
python3 -I tools/echo-cancel/capture.py --dry-run     # prints the two pw-record commands and the limits
systemctl --user enable --now iris-echo-capture.service   # a decision for the owner; never enabled by the installer
```

Output, in `~/.local/share/iris/echo-capture/` (directory 0700, files 0600):
`<epoch ms>-music.wav` (stereo, channel 0 the microphone, channel 1 the reference, one file per
segment of at most 120 s) and `<epoch ms>-music.json` (frame count and the monotonic time each stream
delivered its first byte).

- It records everything in the room while music plays, not only the owner's voice: it is not the
  [speech corpus](corpus-and-eval.md#speech-corpus). Enable it for a collection period, then disable it.
- `touch ~/.config/iris/corpus-paused` pauses it (the corpus collector uses the same file); delete
  the file to resume.
- Files older than 7 days are deleted, and the oldest go first when the directory is over 2 GB
  (`--keep-days`, `--max-gb`). The audio is never copied off the machine by this tool.
- The two streams share one PipeWire graph and one USB clock, so samples stay aligned once
  started; the playback-to-microphone delay is not known and is estimated per file offline.

Installed by `deploy/voice/install.sh echo-capture`, together with the offline tools.

## Offline pipeline

`tools/echo-cancel/aec.py` removes the echo from one capture with WebRTC AEC3 (the
`livekit` wheel's audio processing module) with noise suppression, gain control and the high-pass
filter off. `--backend webrtc-apm` runs the `aec-audio-processing` wheel instead (the
webrtc-audio-processing library PipeWire loads; add `--with aec-audio-processing==1.0.1`). It first estimates the delay with GCC-PHAT and aligns the reference to arrive 20 ms
before its echo; AEC3's own delay search finds the rest. No host package is installed:

```
uv run --no-project --with numpy==2.2.6 --with livekit==1.3.0 python -I tools/echo-cancel/aec.py IN.wav OUT.wav
```

`tools/echo-cancel/evaluate.py` decodes with the live recogniser (`iris-listen --transcribe`, the
listener's hotword flags) and has two modes. Run either at nice 15 under
`flock ~/.cache/iris-bench.lock`, since it shares the CPU with the voice loop.

- `synthetic` mixes speech corpus clips with generated music through a simulated speaker-to-microphone
  path at several music-to-speech ratios, and scores the recogniser's text on the mixed and on the
  cancelled version against its own text on the clean clip, with two controls: the same scene
  without echo and without cancelling, and without echo but cancelled (does cancelling alone cost speech). It tests the pipeline and bounds the
  benefit; it says nothing about real music or the real room.
- `real --captures DIR` cancels each capture, cuts the microphone and cancelled audio into fixed
  windows and writes both transcripts side by side (`real.jsonl`) with a summary, for listening
  and for the silver-label committee of [asr-bench](corpus-and-eval.md). There are no labels for
  room audio, so it reports counts, not a word error rate.

## In front of the listener, later

PipeWire's `module-echo-cancel` runs the same AEC3 library (`libspa-aec-webrtc`) inside the audio
server. `tools/echo-cancel/pipewire-conf.sh` prints the drop-in for the installed source and sink
without installing anything:

```
tools/echo-cancel/pipewire-conf.sh "$SRC" "$IRIS_SINK" > ~/.config/pipewire/pipewire.conf.d/60-iris-echo-cancel.conf
systemctl --user restart pipewire            # not before the offline numbers say it helps
```

It uses `monitor.mode = true`: the reference is the monitor of the sink, so no stream is rerouted and
the speaker keeps being fed by the same sink. It adds one source, `iris-mic-aec`. Pointing the
listener at it is a separate step (`SRC=iris-mic-aec` in `~/.config/iris/env`, then a listener
restart); the speech corpus collector and the capture tool keep reading the raw microphone unless
`SRC` is set for them too. Check before and after: `pw-link -l` must show no new link into the speaker
sink, and `wpctl status` must show `iris-mic-aec` next to the microphone.

Checked here: the module loads with these arguments and creates its nodes in a private PipeWire
instance with null devices. Not checked: the links it makes with the real devices (nothing was
loaded into the live graph), the added latency (the block is 30 ms; expect that much more before
the recogniser sees a sample), and what the continuous processor does to the hotword and the
voiceprint gate. The AEC3 inside is the same library as the offline pipeline, but the module feeds it
a monitor reference through PipeWire's own buffering, so the offline numbers carry over only
approximately.
