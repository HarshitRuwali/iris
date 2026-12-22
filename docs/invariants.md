# Invariants

Rules the code is only correct under, which no type, test or check stated before. Each row says
what the rule is, where the code relies on it, what breaks if it fails, how strongly it is known,
and the test that checks it. Test output carries the sizes of the enumerated domains; this page
says what each check covers.

## Labels

| Label | Meaning |
|---|---|
| proved (exhaustive) | The domain is finite, or reduced to a finite one by the argument given, and the test enumerates all of it. |
| proved (argument) | The argument in the row holds for every input, and the test exercises it. |
| bounded | Checked for every input up to the stated bound; nothing is claimed past it. |
| sampled | Checked on chosen or generated inputs only. Not a proof. |
| refuted | A concrete counterexample exists in the current code (or existed, when the row says it was fixed). |
| unverified | Stated, not checked; the row says why. |

The enumerations use `libs/iris-core/src/enumerate.rs` (every sequence of up to `n` items of a
small alphabet, and every `char`). The alphabets are chosen per check to hold one item of each
class of input the code tells apart. Python is run as `python3 -I`, with the standard library
only, against the real Python code where one exists (the relay's own functions and patterns read
from its source, the gateway plugin's own `parse_target`). Without `python3` those checks print
why and pass.

Every test named here must exist, and every test in an `invariants.rs` must be named here:
`the_catalogue_names_every_invariant_test` in `libs/iris-core/tests/invariants.rs` fails
otherwise.

## Counterexamples found

| Where | Counterexample | Effect | State |
|---|---|---|---|
| iris-core publish | A file named like this process's next temp name (left by a dead process with the same pid) | `publish_new` failed with `AlreadyExists` and the listener dropped the session | Fixed: `write_temp` skips a taken temp name |
| iris-intents | `"w'hats the time"` normalises to `"whats the time"`, which matches `time`; the text itself matches nothing | `normalize` is not idempotent, so matching depends on whether a caller normalised first; Python and Rust alike | Pinned; an ignored test holds the stronger rule |
| iris-listen wake | `"I iris"` woke (loose rule, `Alone`); `"I iris, play music"` did not (her name was then mid-sentence) | A "Hi Iris, play music" written with "I" was dropped | Fixed: one or two words in front of her name that are a misspelled greeting count as leading words |
| iris-pyjson via serde_json | `2.4703282292062328e-324` | `serde_json` reads `0.0` (false), Python reads `5e-324` (true) | Fixed: the workspace `Cargo.toml` turns on `serde_json`'s `float_roundtrip` feature, which also gives back the floats Python wrote in `presence.json` unchanged |
| iris-spool `python_float` | `"1\u001c"` | Its doc said `float(text)`, which refuses this; it applies `float(text.strip())`, which is what the relay's `call_until` does | Doc corrected; behaviour was right |

## iris-core

| Invariant | Relied on | If false | Label | Test |
|---|---|---|---|---|
| `text::is_space(c)` is Python's `c.isspace()`, and `c` ends a line for `text::lines` exactly when it does for `str.splitlines()`, for every `char` | libs/iris-core/src/envfile.rs:119, every control file reader | A Rust reader and a Python one read the same file differently | proved (exhaustive) | `libs/iris-core/tests/invariants.rs` `space_and_line_ends_are_pythons_for_every_char` |
| `text::lines` and `text::trim` are `splitlines()` and `strip()` on whole texts, `\r\n` pairing and trailing line ends included | the same | As above | bounded: every text of up to five pieces of a letter, each kind of line end, two kinds of white space and a two-byte letter | `libs/iris-core/tests/invariants.rs` `lines_and_trim_are_pythons_for_every_short_text` |
| Every setting `EnvFile::parse` reads has a non-empty trimmed key and a value with no line end; one line sets at most one key; `get` gives the first value of a repeated key (`export #=v` sets the key `#`, as the Python loaders do) | libs/iris-core/src/envfile.rs:105, :137 | A secret read with the wrong value, or a value spanning lines | bounded: every text of up to five pieces of the parser's syntax; first-wins also by argument (`get` is `find` in file order) | `libs/iris-core/tests/invariants.rs` `every_short_env_file_parses_into_clean_settings` |
| A `Secret` never reaches `Debug`, `Display` or an error | libs/iris-core/src/envfile.rs | A key in a journal line | proved (argument): `Secret` has a redacting `Debug` and no `Display`, `EnvFile`'s `Debug` lists keys only, `ReadError` holds the path and the `io::Error` of `read`, which never holds file content. What callers do with `expose()` is not examined | `libs/iris-core/src/envfile.rs` `a_value_never_appears_in_debug_output_or_an_error` |
| Of writers publishing one name, exactly one wins, the name holds its whole content, the others get `Ok(false)`, and no temp file is left | libs/iris-core/src/atomic.rs:106, services/iris-listen/src/spool.rs:105 | A session lost or replaced, or half a session read | proved (argument): `link(2)` is atomic and fails with `EEXIST` on a taken name, so only the first link succeeds, and the temp file is removed after the link whatever it returned. The check nests up to four writers inside each other's write | `libs/iris-core/tests/invariants.rs` `writers_that_slip_in_before_the_link_leave_one_whole_winner` |
| A failed publish leaves no temp file | libs/iris-core/src/atomic.rs:91 | Temp files pile up in the spool | proved (argument) for `write_new`, which removes what it created when the write fails; it holds for any `WriteFile` only if that writer cleans up after itself, which is now part of the type's doc. The check shows a writer that does not | `libs/iris-core/tests/invariants.rs` `a_failed_publish_leaves_nothing_only_when_the_writer_cleans_up` |
| Every test this page names exists in the file it names, and every test of an `invariants.rs` is named here | this page | The page claims a check that does not run | proved (exhaustive): the check reads the page and every `invariants.rs` of the workspace | `libs/iris-core/tests/invariants.rs` `the_catalogue_names_every_invariant_test` |
| A temp name that is already taken never fails a publish | libs/iris-core/src/atomic.rs:91 | The listener drops a session | refuted, then fixed: up to eight taken names in a row are skipped, and the file with the taken name is left alone | `libs/iris-core/tests/temp_name_taken.rs` `a_temp_name_left_by_a_dead_process_is_skipped_not_fatal` |

## iris-matrix

| Invariant | Relied on | If false | Label | Test |
|---|---|---|---|---|
| The request line is byte for byte Python's `json.dumps({"target": t, "message": m})` plus a newline | libs/iris-matrix/src/wire.rs:49, the gateway plugin reads either client | The plugin reads another message, or measures another size | proved (exhaustive): both encoders map each character to its escape on its own and concatenate, so equality on one message holding every scalar value is equality on all messages | `libs/iris-matrix/tests/invariants.rs` `the_request_line_is_json_dumps_for_every_char` |
| `request_size` is the length of the line `request_line` writes | libs/iris-matrix/src/client.rs:153 | A message over the limit is sent, or one under it refused | proved (exhaustive): checked for a message of every single `char`; both are sums over characters | `libs/iris-matrix/tests/invariants.rs` `the_measured_size_is_the_size_of_the_line_for_every_char` |
| What `Target::room` and `Target::thread` build, the plugin's own `parse_target` reads back as the same room and event, and they accept a part only when it is one id | libs/iris-matrix/src/target.rs | A post lands in another room or thread | proved (argument): a room id cannot hold `:$`, so the plugin's split at the first `:$` falls between room and event. Checked for every room and event of up to four pieces of both sigils, `:`, a letter, a space and a control character | `libs/iris-matrix/tests/invariants.rs` `what_the_constructors_build_the_plugin_reads_back` |

## iris-spool and iris-pyjson

| Invariant | Relied on | If false | Label | Test |
|---|---|---|---|---|
| `python_float(t)` is Python's `float(t.strip())` and `call_until(t, now)` is the relay's own `call_until` | libs/iris-spool/src/control.rs:52, :78; services/iris-voice-relay/iris_voice_relay.py:1328 | A Rust reader thinks call mode is on when the relay thinks it is off | bounded: every text of up to four pieces of digits, `_`, `.`, `e`, both signs, the letters of `inf` and `nan`, a space and U+001C | `libs/iris-spool/tests/invariants.rs` `python_float_and_call_until_are_the_relays_for_every_short_text` |
| Every `.duck` the listener writes reads back as its volume in the spool reader and in the relay's own pattern | libs/iris-spool/src/control.rs:151, services/iris-voice-relay/iris_voice_relay.py:2943 | The music is restored to a wrong volume | proved (exhaustive): the listener writes `{v}\n` for `v` from 0 to 100 | `libs/iris-spool/tests/invariants.rs` `every_duck_the_listener_writes_reads_back_as_its_volume` |
| The spool reader and the relay read every `.duck` the same | the same | As above, for a file nobody writes | refuted: `"٥"` (an Arabic-Indic five) is 5 to the relay's `\d` and ignored by the spool reader. Bounded check that this is the only kind of difference, over every text of up to four pieces | `libs/iris-spool/tests/invariants.rs` `the_duck_readers_differ_only_on_digits_outside_ascii` |
| The relay's `sorted(SPOOL.glob("*.json"))[0]` and `names::list` take sessions in the same order, the order they arrived | services/iris-voice-relay/iris_voice_relay.py:6882, libs/iris-spool/src/names.rs:61 | Sessions answered out of order | proved (argument) for names of one length (string order is number order for equal-length digit strings), which every listener name is: `now_ms()` has 13 digits from 2001-09-09 to 2286-11-20. Refuted across lengths: `10.json` sorts before `9.json` as a string | `libs/iris-spool/tests/invariants.rs` `name_order_is_arrival_order_for_names_of_one_length` |
| `truthy(v)` of what `serde_json` parsed is Python's `bool(json.loads(text))` | libs/iris-spool/src/session.rs:30, libs/iris-matrix/src/wire.rs | A test or bare flag, or a gateway `ok`, read the other way | refuted, fixed: the numbers just above half the smallest subnormal (`2.4703282292062328e-324`) read as zero until the workspace turned on `float_roundtrip`; the sampled list of hard numbers otherwise agrees (`1e400` is refused by `serde_json` and read as infinity by Python) | `libs/iris-spool/tests/invariants.rs` `truthy_is_pythons_truth_for_the_hard_numbers_but_the_known_one`, `the_halfway_numbers_are_read_as_python_reads_them` |

The spool session reader's parity with the relay's `take_job` is checked on a generated corpus by
`libs/iris-spool/tests/python_parity.rs` (sampled).

## iris-listen

| Invariant | Relied on | If false | Label | Test |
|---|---|---|---|---|
| `match_wake` never panics and never returns a command longer than its input; her name in the middle of a sentence never wakes; a match has `Name` strength exactly when her name stands alone, first or last, or the rule is "Friday" | services/iris-listen/src/wake.rs:536, :539 | A TV line wakes her, or a wake acks as the wrong strength | bounded: every utterance of up to four tokens of her name, an address word, a filler, "a", an ordinary word, a sound-alike, "Friday", "it", "is" and a word that lower-cases to two characters, with space, comma or full stop between them (four-token ones with space or comma) | `services/iris-listen/tests/invariants.rs` `every_short_utterance_wakes_by_the_rules` |
| A wake by her name first, or alone by position, stays a `Name` wake, first, whatever word follows | services/iris-listen/src/wake.rs:510 | A command after her name is dropped | proved (argument): a word added at the end changes neither the leading words nor the index of the first name, so the position stays `First`, and a name among the words after the fillers always makes a rule match. Checked for every utterance of up to three tokens and every added token | `services/iris-listen/tests/invariants.rs` `words_after_a_name_first_never_weaken_the_wake` |
| A misspelled greeting in front of her name (one or two words that, read with her name, are within the loose spelling of "hey iris" or "hi iris") wakes her alone and with a command after it; a word that is no such greeting leaves her name mid-sentence | services/iris-listen/src/wake.rs (`lead_len`) | A "Hi Iris, play music" heard as "I iris, play music" is dropped | sampled: chosen utterances of both kinds; every utterance of up to three tokens with an added token is covered by the row above. `"play iris"` and `"Friday"` still lose their wake when a word follows, by design | `services/iris-listen/tests/invariants.rs` `a_misspelled_greeting_before_her_name_wakes_with_or_without_a_command` |
| `lev` is the edit distance: it equals the textbook table filled in full, is symmetric, is zero only for equal strings and keeps the triangle inequality | services/iris-listen/src/lib.rs:303, services/iris-listen/src/wake.rs:135 | The loose rule wakes on words two edits away | bounded: table, symmetry and zero for every pair of up to four letters of four, triangle for every triple of up to three letters of three | `services/iris-listen/tests/invariants.rs` `the_edit_distance_is_a_metric_on_short_strings` |
| A weak wake never plays the acknowledgement or turns the music down; a session that has seen a `Name` wake stays `Name` | services/iris-listen/src/lib.rs:615, :679 | The TV gets a "Yes?" and the music ducks | proved (exhaustive): `plan_bare_wake` reads only the call flag and the strength, and `merged` keeps the larger strength; all strengths, call states and name positions with several room counts are enumerated. The callers in `main.rs` are read, not enumerated | `services/iris-listen/tests/invariants.rs` `a_weak_wake_is_never_answered_out_loud` |
| Every duck is undone: no `.duck` is left, the worker only ever sets the duck level or a volume the music had, the music ends at the volume it started at, and when someone else set the volume, at the last volume they set | services/iris-listen/src/duck.rs:602, :642, :655 | The music stays quiet, or a volume someone set is overwritten | bounded: every sequence of up to five of duck, restore, the relay setting the volume, another app setting it, and the daemon's faults (`now` failing, `set` refused, `set` applied then reported failed, healed), then a healthy daemon, the restores and a restart. Not covered: a volume someone sets within one point of the duck level, which the worker cannot tell from its own, and the `Ducking` thread and its timing | `services/iris-listen/tests/invariants.rs` `every_duck_is_undone_on_every_short_path` |
| The listener reads back every `.duck` it writes, and reads other text as the relay does | services/iris-listen/src/duck.rs:261 | A restart restores a wrong volume | proved (exhaustive) for what it writes (0 to 100). Refuted for other text: the listener takes `+5` and `0050`, the relay takes `5\u001c` and `٥`; only the listener writes the file | `services/iris-listen/tests/invariants.rs` `the_listener_reads_every_duck_it_writes` |
| The listener never unmutes the microphone unless the unit sets `MIC_UNMUTE_CMD` | services/iris-listen/src/main.rs:895 | A mute set on purpose during a call is undone | proved (argument): the only shell command is `MIC_UNMUTE_CMD`, read only from the environment (the Rust check reads the sources), and no `iris-listen` unit sets it (the shell check reads `deploy/voice/iris-listen.service`) | `services/iris-listen/tests/invariants.rs` `nothing_unmutes_the_microphone_unless_the_unit_says_so`, `tests/mic-unmute-test.sh` |

## iris-intents

| Invariant | Relied on | If false | Label | Test |
|---|---|---|---|---|
| `normalize` returns only `[a-z0-9 ]` with single spaces and none at the ends, and is idempotent exactly when its result holds no word `whats` | libs/iris-intents/src/text.rs:114, libs/iris-intents/src/matcher.rs:137 | A second normalisation changes what matches | proved (argument): the result is lower-case ASCII letters, digits and single spaces with no edge word left (the edge stripping runs to a fixed point), so a second pass changes only a whole word `whats`, which it writes `what is`; a first pass leaves one when an apostrophe or underscore stood inside or before it. Checked for every text of up to four pieces of "what", "s", `'`, `_`, a space, her name, a filler, `%`, a letter that lower-cases to two and a plain letter | `libs/iris-intents/tests/invariants.rs` `normalize_is_idempotent_except_on_a_whats_it_made` |
| Matching a text and matching its normalised form give the same intent | the same | A request matches or not depending on who normalised it | refuted: `"w'hats the time"` matches nothing, `"whats the time"` matches `time`; the bounded check shows every difference comes from a `whats` the first pass made | `libs/iris-intents/tests/invariants.rs` `matching_a_normalised_text_is_matching_the_text`, `a_whats_made_by_normalising_is_matched_only_on_the_second_pass`, ignored `matching_never_depends_on_normalising_first` |
| Every timer count a pattern can produce gives the count times its unit, at most 999 hours, with no overflow; a call length is clamped to 1 to 180 minutes | libs/iris-intents/src/listener.rs:89, :109 | A timer for years, or an overflow | proved (exhaustive): every string of one to three ASCII digits and every count word with every unit; digits of other scripts reduce to ASCII because each character's value is read alone, checked for every `char` | `libs/iris-intents/tests/invariants.rs` `every_timer_count_gives_a_bounded_duration` |
| The alias table's two passes reach a fixed point: applying it again changes nothing | libs/iris-intents/src/aliases.rs:253 | A misheard word survives into the match | bounded: every text of up to three words of the table's own vocabulary plus one word outside it; no replacement holds a key (checked) | `libs/iris-intents/tests/invariants.rs` `applying_the_alias_table_twice_is_applying_it_once` |

## Checked elsewhere

These rules have checks of their own, which this page did not re-examine:

- Two relays never act on the same spool file: `services/iris-relay-live/tests/one_relay.rs`.
- The phone endpoint of either relay checks the token first, listens on the loopback address only and
  logs no transcript or reply: the `phone-*` scenarios of `libs/iris-scenarios/scenarios`, and
  `libs/iris-scenarios/tests/phone_privacy.rs`,
  `services/iris-relay-live/tests/phone_address.rs`.
- A Rust relay that keeps failing is replaced by the Python one, once and for good:
  `tests/relay-start-test.sh`.
- The Rust relay does what the Python one does in every recorded scenario: `services/iris-relay-live/tests/scenarios.rs`.
- The relay shadow never acts and writes only its state: `services/iris-relay/tests/safety.rs`.
- The relay lock is not held across I/O: `services/iris-voice-relay/tests/test_lock_io.py`.
- Every workspace crate is registered for versioning, and every test file is run by CI or listed
  in `tests/not-in-ci.txt`: `tests/release-config-test.sh`.
- The two intent matchers give the same answers: `services/iris-voice-relay/tests/test_intents_parity.py`.

## Not examined

- `libs/iris-google`: token scopes per tool, the closed tool allowlist, redaction in every
  error, no retry of a non-idempotent create.
- `services/iris-matrix-send`: text never read as an option, exit codes.
- `libs/iris-scenarios`: the sandbox passes no inherited environment.
- Journal line formats: which programs parse which lines, and whether every producer emits what
  every parser accepts.
- The Python relay's run slot release and the yes/no question that always resolves or lapses.
- Ring buffers and sample-index arithmetic in `services/iris-listen`, and the follow-window
  timing.
- The `Ducking` thread in `services/iris-listen/src/duck.rs` (polling, restore in flight).
- Rule order in the intent grammar: whether two rows can match one input and the first one wins
  by order.
- `parse(write(x))` for the spool session json: the listener writes it and `iris-spool` reads it,
  but neither crate depends on the other, and adding a dependency was out of scope here.
