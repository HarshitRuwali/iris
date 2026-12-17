# iris-voice-relay

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_DATA_DIR` | `~/.local/share/iris` | State directory: `voice-spool/`, `voice-notes/`, `ack/`, `working/`, `progress/`, `voice-notes-room`, `work-room`. Overriding it also means changing `SPOOL_DIR`, `SAVE_DIR`, `ACK_WAV`, `HOTWORDS_FILE`, `BPE_VOCAB` and the keywords path in `iris-listen.service` to match, or listener and relay no longer share a spool. |
| `HERMES_API` | `http://127.0.0.1:8642` | Hermes API server base URL. |
| `HERMES_ENV_FILE` | `~/.hermes/.env` | File holding `API_SERVER_KEY`. |
| `IRIS_MATRIX_SEND` | `~/.local/bin/iris-matrix-send` | The client that posts to the room through the gateway's live session (see [Matrix sends](../matrix-sends.md#matrix-sends)). |
| `IRIS_TTS_BIN` | `~/.local/bin/iris-tts` if it exists, else `~/Developer/feasibility/target/release/iris-spike-tts` (same command line) | Kokoro text-to-speech binary. The relay spawns it, once per piece of speech, only when the resident server on `IRIS_TTS_SOCKET` cannot be used. |
| `IRIS_TTS_SOCKET` | `$XDG_RUNTIME_DIR/iris-tts.sock` (`/run/user/<uid>/iris-tts.sock` when that is unset) | Unix socket of the resident `iris-tts` server (see [iris-tts](iris-tts.md#iris-tts)). The relay asks it first for every piece of speech. If the socket file is missing, the server fails, refuses the request or does not answer in time, the relay spawns `IRIS_TTS_BIN` for that piece instead. |
| `IRIS_TTS_MODEL` | `~/.local/share/iris/models/kokoro-multi-lang-v1_0` | Kokoro model directory handed to the spawned `IRIS_TTS_BIN`. The resident server takes its own from `iris-tts.service`. |
| `IRIS_SINK` | unset (the default sink) | PipeWire sink replies are played on, a node name such as `alsa_output.usb-Example_Speakerphone-00.analog-stereo`. Set in `~/.config/iris/env`; the listener plays its acknowledgement clip on the same sink. The relay also asks this sink (`wpctl get-volume`) before it speaks: when it is muted or below 5 %, the reply is posted to the voice notes room with a `(speaker muted) ` note ([Data flow](../data-flow.md)). |
| `SOLOIST_BIN` | `~/.local/bin/soloist` | The `soloist` binary the local fast path drives with `soloist ctl`. |
| `IRIS_LAMP_BIN` | `~/.local/bin/iris-lamp` | The `iris-lamp` command the lamp voice commands run (see [Lamp](../lamp.md#lamp)). |
| `IRIS_DAYLIST_URI` | `spotify:playlist:37i9dQZF1EP6YuccBxUcC1` | What "play music" starts on Soloist when no track is loaded anywhere. The default is Spotify's daylist link, which Soloist resolves to the listener's own daylist (the Web API refuses it). Empty: the request goes to Hermes. |
| `HERMES_HOME` | `~/.hermes` | Hermes's home: its `installs/*/facts.json` names the Python environment Hermes runs its plugins in, and the track search helper imports the `spotify` plugin from `plugins/` under it. |
| `HERMES_PYTHON` | the newest environment named in `HERMES_HOME/installs/*/facts.json` | The Python that runs the track search for "play <name>". Read on every request, because a Hermes update writes a new environment. With none that can run, "play <name>" goes to Hermes. |
| `IRIS_SPOTIFY_SEARCH` | `iris_spotify_search.py` next to the relay | The track search helper (one JSON line out: the track's `uri`, `name` and `artist`, or `{}`), given 8 s. |
| `IRIS_WAIT_CLIPS` | unset (off) | `1` brings back the clips said while a Hermes run works: the "on it" clip after 3.5 s and the per-tool clips ("Checking your mail."). Anything else: nothing is said until the reply. |
| `IRIS_WARM_SESSION` | unset (on) | `0` gives every request a Hermes session of its own, with the recent conversation as `conversation_history` and the changing notes in the instructions. Any other value: [the warm desk session](../fast-tier.md#the-warm-desk-session), which a held Hermes run goes into too. |
| `IRIS_WARM_MAX_TURNS` | `12` | Turns after which the desk session is rolled over. A value that is no positive number gets the default. |
| `IRIS_WARM_MAX_CHARS` | `40000` | Characters of his inputs and her replies after which the desk session is rolled over. A value that is no positive number gets the default. |
| `IRIS_VOICE_REASONING` | `low` | The reasoning effort sent with every voice run (`model_options.reasoning.effort`). Empty: nothing is sent and Hermes's own setting applies. |
| `IRIS_MEMORY_URL` | empty (off) | The open-memory service the relay searches for each request, e.g. `http://100.64.0.3:8080` (see [Memory](../memory.md#memory)). Empty: no search. |
| `IRIS_MEMORY_MIN_SCORE` | `0.75` | The score a memory hit needs to go into a request (the service's cosine score). A value that is no number gets the default. Not measured: look at real hits before turning the search on. |
| `IRIS_MEMORY_AGENTS` | `hermes` | The agent ids a search is scoped to, comma separated. Empty gets the default. |
| `IRIS_BRIDGE_LINE` | unset (on) | `0` turns off [the bridge line](../fast-tier.md#the-bridge-line): the one short line about the request (from the fast tier's header) said while a Hermes run has no reply text yet. Also drops the paragraph asking for it from the fast tier's prompt. Not the retired filler clips (`IRIS_WAIT_CLIPS`). Read on every request. |
| `IRIS_BRIDGE_AFTER_S` | `1.0` | Seconds after a request is handed to Hermes with no reply text yet at which the bridge line is said. A value that is no positive number gets the default. |
| `IRIS_PARALLEL_HERMES` | unset (on) | `0` turns off the Hermes run held beside the fast tier (see [Parallel Hermes](../fast-tier.md#parallel-hermes)): the run then starts only after the fast tier decides, as before. Any other value: on. Read on every request. |
| `IRIS_CONTEXT_S` | `120` | Seconds a follow-up ("chill", "louder", "add five minutes", "stop") still means the last lamp, music or timer action, see [Follow-ups and focus](../fast-path.md#follow-ups-and-focus). A value that is no positive number gets the default. |
| `IRIS_LAMP_STATE` | `~/.local/share/iris/lamp-state.json` | The lamp daemon's state file; its mtime is when the lamp was last commanded. Must match the lamp's own setting. |
| `IRIS_BUSY_WAKE_MIN` | `2` | Utterances without a wake phrase, ended in the 15 s before a weak wake, that make it [a weak wake in a busy room](../fast-tier.md#a-weak-wake-in-a-busy-room). A value that is no positive number gets the default. |
| `IRIS_YESNO_LAPSE_S` | `120` | Seconds an unanswered yes/no question (an approval included) stays open before it lapses as "no". A value that is no positive number gets the default. The scenario suite sets it to a few seconds so that the lapse is observed without waiting two minutes; leave it unset in the service. |
| `IRIS_PENDING_MAX_S` | `120` | Seconds a request counts as pending (it keeps the music ducked) at most before the relay drops it. A value that is no positive number gets the default. Set by the scenario suite together with `IRIS_YESNO_LAPSE_S`; leave it unset in the service. |
| `IRIS_LATE_SPEAK_S` | `120` | Seconds after a request from which a reply that has said nothing yet is only posted, not spoken. A value that is no positive number gets the default. Set by the scenario suite together with `IRIS_YESNO_LAPSE_S`; leave it unset in the service. |
| `IRIS_PHONE_PORT` | `8651` | Port of the [phone and watch endpoint](../phone.md#phone-and-watch-endpoint), which the relay starts itself on `127.0.0.1`. `0` or empty turns it off (no recogniser is started either). A value that is no port number turns it off with a log line. There is no setting for the address: it listens on `127.0.0.1` only. |
| `IRIS_PHONE_TOKENS` | `~/.config/iris/phone-tokens` | The file of device token hashes (`<sha256> <name>` per line, mode 0600), managed with `iris-phone`. A revoke takes effect without a restart. |
| `IRIS_LISTEN_BIN` | `~/.local/bin/iris-listen` | The `iris-listen` binary the relay runs as `iris-listen --transcribe <dir>` for the phone's speech to text. |
| `IRIS_PHONE_PARAKEET` | the Parakeet directory the desk listener runs | The model directory that recogniser loads. Unset, it is read from `iris-listen.service` (the installed unit, or `deploy/voice/iris-listen.service` in a checkout), together with `HOTWORDS_FILE`, `BPE_VOCAB` and `HOTWORDS_SCORE`, which a value set in the relay's own environment overrides (see [Recogniser](../phone.md#recogniser)). With no directory from either, speech to text is off. |
| `IRIS_LISTEN_UNIT` | unset | A listener unit file to read those recogniser settings from instead of the installed `~/.config/systemd/user/iris-listen.service`, to run the relay from a checkout against the repository's `deploy/voice/iris-listen.service`. A file that cannot be read falls back to the installed unit. |
| `IRIS_CALL_MAX_MIN` | `30` | Minutes [call mode](../call-mode.md) lasts when he says no length ("I'm on a call"; "for 10 minutes" overrides it). A whole number from 1 to 1440 (leading zeros are fine); anything else is logged (`IRIS_CALL_MAX_MIN ignored ...`) and the default used. |
| `IRIS_VOICEPRINT_SOCKET` | `$XDG_RUNTIME_DIR/iris-voiceprint.sock` | The voiceprint scorer's socket ([The voiceprint gate](../voiceprint-gate.md#the-voiceprint-gate)); `off` turns the gate off. |
| `IRIS_VOICEPRINT_MIN` | `0.12` | A wake or follow-up the gate judges ([reasons](../voiceprint-gate.md#when-a-session-is-judged)) whose recording scores below this is not his voice and is dropped. A value that is no number gets the default. While presence says away, at least 0.30 ([a stricter mark while away](../voiceprint-gate.md#when-a-session-is-judged)). |
| `IRIS_VOICEPRINT_NAME` | unset (on) | `0` turns off the gate's name rule only: a wake by her name that stands first or last is judged in any room, unless it stands first and is a local command ([Where her name stands](../voiceprint-gate.md#when-a-session-is-judged)). The busy room and the sound-alike wake are judged as before. Any other value or unset: on. |
| `IRIS_OWNER_ONLY` | `away` | Whose voice the relay answers ([Only the owner's voice](../voiceprint-gate.md#when-a-session-is-judged)). `1`: only the owner's, always. `0`: any voice. `away` (also any other value or unset): only the owner's while `presence.json` says away and is not stale. Another voice may still run lamp, music, volume, timer and stop commands; anything else it says is dropped silently. |
| `IRIS_VOICEPRINT_BUSY` | `3` | A wake's `busy` count from which the room is busy and the gate applies. A value that is no positive number gets the default. |
| `IRIS_VOICEPRINT_HOLD_S` | `600` | Seconds the room stays busy after a busy wake or a request dropped for `busy` or `weak` ([The voiceprint gate](../voiceprint-gate.md#when-a-session-is-judged)). A value that is no positive number gets the default. |
| `IRIS_ROOM_DIR` | unset | The listener's room directory (every decoded utterance as `<YYYY-MM-DD>/<ms>.json` and `.wav`, the day being the UTC date of `heard_ms`; `~/.local/share/iris/room`). A request that goes to Hermes carries what was said in the room just before it as a bracketed note, so "remind me of that" needs no repeating, but only when his words point back at earlier talk: one of `that`, `this`, `it`, `those`, `these`, `them`, `earlier`, `before`, `again`, `said`, `just now`, `just say`, `what i said`, `what he said`, `what she said`, `the last thing` or `remind me`, as whole words in any case (`ROOM_BACKREFS`). "What's the weather" gets no note. The relay opens only the day directories that overlap the window (one, two near UTC midnight) and leaves out entries with `"speaking": true` (Iris's own voice). The note is built when the request is sent, outside the relay lock, and once per run: a retry on the default model builds its own, never a second one. Unset or missing: no note. |
| `IRIS_ROOM_CONTEXT_S` | `180` | Seconds before the request that the room note looks back. A value that is no positive number gets the default. |
| `IRIS_ROOM_CONTEXT_MAX` | `12` | Utterances in the room note at most (the newest, each cut to 200 characters). A value that is no positive number gets the default. |
| `IRIS_JUDGE_DIR` | `~/.local/share/iris/judge` | Where the relay appends one line per judged session (one `iris-judge` passed on after the listener's rule ignored it) to `outcomes.jsonl`: `heard_ms`, `mode`, `outcome` (`voiceprint-dropped`, `ignored` or `handled`) and `at`. No transcript. |
| `IRIS_DIALOG_FILE` | `<IRIS_JUDGE_DIR>/dialog.json` | Where the relay writes the recent conversation after every finished exchange of a wake or follow session (work exchanges left out; a heard or armed session's is not exported), for `iris-judge` ([Wake-free listening](../wake-free.md#a-conversation-with-iris)): the exchanges of the last `HISTORY_TTL_S` seconds, newest last, each text cut to 300 characters, written atomically with mode 0600. A write that fails is logged once per kind and never stops the relay. |
| `IRIS_FOLLOW_CHAIN` | `2` | Follow-ups in a row that were answered (a model reply to a follow session was spoken) without her name in between, after which a model reply no longer reopens the follow window (see step 6 of [Data flow](../data-flow.md#data-flow)). A value that is no positive number gets the default. |
| `IRIS_QUESTION_CHAIN` | `4` | Replies in a row that ended in a question, without her name in between, that still reopen the follow window when the follow chain is used up. A value that is no positive number gets the default. |
| `IRIS_FAST` | unset | `0` turns [the fast tier](../fast-tier.md#the-fast-tier) off: every request the local commands do not take goes straight to Hermes. |
| `IRIS_FAST_URL` | `http://127.0.0.1:8099/v1/chat/completions` | The fast tier's model endpoint (OpenAI chat completions, streamed): a model server on the machine or its network. |
| `IRIS_FAST_MODEL` | `qwen3.8-27b` | The fast tier's model. |
| `IRIS_ROUTE` | unset | `0` picks the earlier fast tier prompt, which does not mention the route header (see [The fast tier](../fast-tier.md#the-fast-tier)): the model answers or replies `ESCALATE`. A header it writes anyway is still read. Any other value keeps the header prompt. |
| `IRIS_LOOKUP_MODEL` | `claude-haiku-5-5` | The Hermes model a `=> lookup` request runs on (sent as `model` in the `/v1/runs` body). Empty: lookups run on Hermes's default model. |
| `IRIS_LOOKUP_PROVIDER` | `anthropic` | That model's provider (sent as `provider`). Empty: the model is sent with no provider. |
| `FAST_KEEPALIVE_S` | `240` | Seconds without a request to the fast tier's model after which the relay sends it one minimal request to keep it loaded (see [The fast tier](../fast-tier.md#the-fast-tier)). `0` turns the keepalive off. |
| `IRIS_WEATHER_LATLON` | unset | "latitude,longitude" of his place for the fast tier's weather report (Open-Meteo, no key). Unset, a weather question goes to Hermes. |
| `IRIS_PLACE` | `his place` | The name of that place in the report. |

The relay's unit reads `~/.config/iris/env` (`EnvironmentFile=`); the place for the weather
lives there, and the template is `deploy/voice/iris.env.example`.
| `SOLOIST_DEVICE_ID_FILE` | `~/.local/share/soloist/.device_id` | File holding the Spotify Connect device id of the desk speaker. The relay reads it on every request, so an id that appears later is picked up, and puts it into the Hermes instructions; if the file is missing or holds anything but one plain token, the instructions name the device "Iris" instead. The id is never logged. |
| `IRIS_BG_DIR` | `~/.hermes/background` | Where the `iris-background` skill keeps one `<id>.json` per background job (the skill reads the same variable). The relay reads them for the note on running and just-ended jobs in a new request, and records a job whose worker died as failed (see [Background jobs](../background-jobs.md#background-jobs)). |

The API key and the room id are read on first use (at start, in `main`), never at import,
and the key is never printed. Fixed in the code: at most 4 parallel runs, 24 messages of
history per run, cut back to the newest 12 once it passes 24 (exchanges older than 15
minutes are not sent), at most three sentences of a Hermes reply read out, with `IRIS_WAIT_CLIPS=1` the clip for the
kind of tool a run starts first (or, failing that, the "on it" clip at 3.5 s of work), the "Hermes is slow" line after 40 s without text, a reply
spoken only within 120 s of the request, a wait of 30 s for the `iris-tts` socket before
the fallback is spawned, a yes/no question lapses
as "no" 120 s after it was last spoken (a reminder says it again, which renews the time;
a question whose prompt was never spoken lapses 120 s plus one 20 s hold after it was
asked, and its queued prompt is then skipped), a later reply holds back for an earlier
request only while that request is younger than 20 s (counted from its start, or from the
last sentence it handed to the speaker), an `armed` session answers a
question of Iris's own only if it has at most 6 words and arrives within 20 s of the
question being spoken, and never answers a Hermes approval.

The background threads survive failures: a failed Matrix post, text-to-speech or player
start is logged and the next one proceeds; a run watcher that errors still frees its slot
(Iris says she lost track of the run) and starts any waiting request; a spool file that
cannot be read is moved to `voice-notes/` as `<name>.json.bad` and reported once.
