# iris-intents

The phrase grammar of Iris's local commands, written once in Rust: music and volume, timers and
reminders, the lamp, call mode, thanks, goodbye and stop. It answers what the relay's Python
module `iris_intents.py` answers, and a parity run proves it. The listener uses its early-close
part today; the relay will use the rest when it moves to Rust.

- `Matcher::matches(text, origin, playing)`: the relay's `match`. The text becomes an `Intent`
  (`name`, `args`, `text`; an argument that took no part in the match is `None`) or `None`, which
  goes to Hermes. It applies the alias table (twice, so two mishearings in one phrase are both
  repaired), takes free text (a song or artist name, what a reminder is about) from the words as
  heard, repairs a look name one edit off in a lamp phrase, and reads "bent" commands and learned
  aliases, which need `playing`.
- `Matcher::heard_command(text, playing)`, `allowed`, `has_media_word`, `origin_refusal` and
  `listener_intent(raw, text, origin)`: the origin rules, and the check the relay makes of the
  intent the listener sends. A session without a wake phrase needs the media word in the words
  that were said, not in the command an alias stands for. `duration_seconds` and `call_minutes`
  read a timer's or a call's arguments.
- `Matcher::context_match(text, origin, subject, lamp_party, last_step)` (and the free function
  `context_match`, which reads the embedded alias table), `short_unmatched`, `subject_of` and
  `repeatable_subject`: the follow-ups that only mean something after the last action ("chill",
  "add five minutes", "again").
- `Aliases` (`aliases.json`, embedded; `data/aliases.json` is the one file the relay's Python
  reads too) and `LearnedAliases` (`aliases.learned.json`, reloaded when it changes).
- `barge_phrase`: whether a whole utterance is a stop, hold or resume phrase; `usual_commands` and
  `Matcher::reference_intent`: the reference of the usual commands the fast tier's prompt holds and
  the guesses it allows; `rewrite_of` and `transport_or_volume`: whether a command was read through an
  alias, and its family; `phrases`: compound requests, bent skips, yes and no, filler.
- `normalize`: the text every matcher reads. `LOOKS`, `PARTY_MODES`, `HEARD_OK`, `MEDIA_WORDS`
  and the other closed lists the slots take.
- `match_intent`, `relay_intent`, `live_prefix`, `closable_prefix` and `bare_opener` (the
  listener's `EarlyIntent`): the same rows read for a partial transcript, with a one-edit slip
  allowed in a command word, to close a capture early.

`iris-intents-match` is the crate's command: one JSON request per line on standard input, one
JSON answer per line on standard output (see its header for the requests). It reads no model and
no environment. The parity test of the Python relay runs it against the Python module.

`cargo test -p iris-intents` checks the crate against `libs/iris-intents/tests/fixtures/cases.json`,
the phrase tables that the relay's `test_intents.py` reads too. How the two grammars are kept equal, and what
to change when a phrase is added: [docs/voice/fast-path.md](../../docs/voice/fast-path.md#one-grammar-two-readers).
