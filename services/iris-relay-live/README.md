# iris-relay-live

The voice relay in Rust, the one that acts: it takes the listener's sessions from the spool, answers
plain commands itself, asks the fast tier and the agent gateway for the rest, speaks the reply while
it streams in, and posts to the Matrix room. It is a port of `services/iris-voice-relay` and does
what that does; the behaviour is described in [docs/voice](../../docs/voice/index.md), not here.

```
iris-relay-live --serve
```

Without `--serve` it prints its usage and starts nothing. It is installed off, and when it is on and
keeps failing the Python relay takes over by itself. How to switch the
live relay over and back, and what this version does not have, is in
[Switching to the Rust relay](../../docs/voice/relay-switch.md). The settings are the Python
relay's ([its configuration](../../docs/voice/config/iris-voice-relay.md)), read once at start.

`services/iris-relay` is another program: it watches the live relay and links none of this code.

## The modules

| Module | What it holds |
|---|---|
| `effects`, `speaker`, `http`, `chat`, `weather` | the outside world: commands, speech, playback, Matrix, the voiceprint scorer and the sink behind small traits, with fakes for the tests; the gateway's and the models' HTTP |
| `clock`, `config`, `fault`, `files`, `text`, `prompt`, `work` | time and threads, the settings, failures by the names the journal uses, the control files and the spool lock, the text rules, the fixed prompts, the work mark |
| `serve`, `sessions` | the serve loop, and what a session means and who gets it |
| `gate`, `records`, `room`, `memory`, `background`, `focus` | the voiceprint gate, what is written for other programs, the notes a run carries, what a follow-up is about |
| `local`, `players`, `playlist`, `timers` | the plain commands |
| `voice`, `stream` | the speaker's queue, barge-in, call mode and the room posts; one reply as it streams in |
| `fast`, `header`, `repair` | the fast tier, its route header, and the repair of a transcript |
| `phone` | the endpoint for the phone and watch app: `server` the HTTP, `tokens` the devices, `wav` the audio, `ear` and `unit` the recogniser and the settings it takes from the desk listener, `brain` what answers |
| `relay`, `hermes`, `flights`, `questions` | the state and its lock, runs and held runs, stop and hold, yes/no questions and guesses |

One lock guards the relay's state and nothing that waits runs under it: such work is queued with
`State::later` and done once the lock is free, by the rules of
[The relay lock](../../docs/voice/development.md#the-relay-lock).

## Its tests

`cargo test -p iris-relay-live` runs them:

- `services/iris-relay-live/tests/scenarios.rs`: every scenario of `libs/iris-scenarios`, recorded from the Python relay.
- `services/iris-relay-live/tests/one_relay.rs`: two relays, in any combination, never act on the same spool file.
- `services/iris-relay-live/tests/broken_spool.rs`: a session file that cannot be moved or read is tried once.
- `services/iris-relay-live/tests/phone_address.rs`: the phone endpoint is on the loopback address only, a taken port costs only the phone, and an unloaded recogniser loads while a recording uploads.
- `services/iris-relay-live/tests/rules_parity.rs`: the text rules and the fixed prompts against the Python originals over
  generated texts (skipped, with a message, without `python3`).
- the unit tests beside the code, over fake effects.

`services/iris-relay-live/examples/scenario-shim.rs` is the program the scenario sandbox's stand-in commands run.
