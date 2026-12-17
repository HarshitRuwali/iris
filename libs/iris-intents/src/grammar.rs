//! The listener's small-things grammar: the same plain commands the relay runs locally in
//! `iris_intents.py` of iris-voice-relay (time, date, music transport and volume, play
//! by name, artist or playlist, timers, thanks, goodbye, stop talking), matched on the transcript so the
//! listener can close a capture early (`early_decision` in iris-listen) and tell the relay what it
//! heard (`"intent"` in the spool json).
//!
//! The patterns are a port of the relay's: the same intent names, the same argument names
//! (`n`, `u`, `half`, `what`, `q`), the same guards (`NOT_A_NAME`, `NOT_A_TRACK_REQUEST`, no
//! "my ..." / playlist / album / radio on `play_artist`, a playlist's name free text on
//! `play_playlist`), the same order (`play_music` before
//! `play_artist` before `play_named`) and the same whole-utterance rule: a pattern must cover
//! the whole text after the wake and filler words are stripped, so anything compound is left
//! alone. The one difference is on purpose: a command word (not a slot value) of five letters
//! or more may be off by one edit per five letters ("pasue the music", "resum"), because the
//! speech model slips on those; "skip this off" is not a slip of "skip this song". Slot values
//! (numbers, units, names) stay exact. Such a match is `fuzzy` ([`Intent::fuzzy`]): it keeps a
//! partial transcript alive but is never closed on and never written as `"intent"`, because a
//! slip can turn one command into another ("play sons of anarchy" would be `play_artist`,
//! "stop the time" `timer_cancel`). The exact matcher is tried first and is the relay's. The
//! phrase tables in the fixture file `cases.json` hold both grammars to the same answers.
//!
//! A match that fills a free-text slot (`play_named`, `play_artist`, `play_playlist`, the `what`
//! of a reminder)
//! is never closed on early either: the slot takes any words, so a pause inside the name ("play
//! Bohemian ... Rhapsody") or the reminder is indistinguishable from its end. Those are left to
//! the normal end of the utterance.
//!
//! The patterns are written in a tiny word-level notation: words separated by spaces,
//! `(a|b c)` for a choice, `(...)?` for an optional part, `{n}` `{pct}` `{u}` `{half}` `{what}`
//! `{artist}` `{name}` `{playlist}` `{plead}` `{verb}` `{look}` `{nlook}` `{pmode}` for slots, and `$PLAYER` `$TRACK` `$DUR`
//! `$MINS` `$ENDS` `$SUFFIX` `$LAMP` `$LAMPW` `$LITTLE` `$PMODE` for shared parts (`{rest}` takes
//! any words after a command's start and fills no group).
//!
//! The lamp commands (`lamp_on` ... `lamp_music`) are in the relay's table too. Their slots take
//! a closed list of words ([`LOOKS`], [`NIGHT_LOOKS`], [`PARTY_MODES`], the relay's `LOOKS` and
//! `PARTY_MODES`), so they are never free-text and may be closed on, unless the command is the
//! start of a different one ([`starts_another`]: "turn the lamp" begins "turn the lamp off",
//! "lamp music" begins "lamp music off"). They are not in
//! [`HEARD_OK`]: a session without a wake phrase may be the TV, so only a `Wake` or `Follow`
//! session runs them.

use std::sync::OnceLock;

use crate::text::{normalize, TRAIL};
use crate::{Origin, MEDIA_WORDS};

/// A command the grammar recognised: the relay's intent name, its slot values in the order
/// they were said, and whether the text is a finished command.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Intent {
    /// The relay's row name: `time`, `date`, `pause`, `set_volume`, `timer_set`, ...
    pub name: &'static str,
    /// The slots that were filled, by the relay's group names: `n` (a count or a percent), `u`
    /// (the unit), `half` (`half an hour`), `what` (a reminder), `q` (a track or artist name),
    /// `look` (a look of the lamp), `mode` (a party mode of the lamp).
    pub args: Vec<(&'static str, String)>,
    /// The terminal rule: every slot is filled and the text does not end in a continuation
    /// word (`and`, `then`, `also`, `but`, `or`) or an article that wants a noun (`the`, `a`,
    /// `an`, `my`, `some`). "set a timer for 5 minutes" is complete, "... 5 minutes and" and
    /// "pause the" are not. Other last words that often want a noun ("what song is this",
    /// "play stand by me") do not count: they end real commands.
    pub complete: bool,
    /// Found only by the one-edit tolerance on a command word, not by the relay's exact matcher.
    pub fuzzy: bool,
    /// A free-text slot (`q` or `what`) took words: the text may still be going on inside it.
    pub free: bool,
}

impl Intent {
    /// The value of the slot named `key`, if it was filled.
    pub fn arg(&self, key: &str) -> Option<&str> {
        self.args
            .iter()
            .find(|(k, _)| *k == key)
            .map(|(_, v)| v.as_str())
    }

    /// Whether a capture holding exactly this may be closed on early: a finished command that
    /// the relay's matcher would produce too and that ends in no free-text slot. Never a
    /// call command: "call mode" is the start of "call mode off", and "for ten minutes" must
    /// not be cut. Nor `lamp_toggle`: "turn the lamp" is the start of "turn the lamp off".
    pub fn closable(&self) -> bool {
        self.complete
            && !self.fuzzy
            && !self.free
            && !CALL_INTENTS.contains(&self.name)
            && self.name != PREFIX_INTENT
    }

    /// The intent as the spool json writes it: `{"name":"set_volume","args":{"n":"40"}}`.
    pub fn json(&self) -> String {
        let args: Vec<String> = self
            .args
            .iter()
            .map(|(k, v)| format!("{k:?}:{v:?}"))
            .collect();
        format!(
            "{{\"name\":{:?},\"args\":{{{}}}}}",
            self.name,
            args.join(",")
        )
    }
}

/// The intents of call mode.
const CALL_INTENTS: &[&str] = &["call_start", "call_end"];

/// The intent that is the start of longer commands ("turn the lamp" begins "turn the lamp off"
/// and "turn the lamp to 40 percent"): the relay runs it from a finished session, but a pause
/// inside the longer command must not close the capture on it.
const PREFIX_INTENT: &str = "lamp_toggle";

// ---- normalising the text ---------------------------------------------------------------

/// A text that ends in one of these is still going.
const CONTINUATION: &[&str] = &["and", "then", "also", "but", "or"];
/// A last word that always has a noun to come ("pause the", "play my"). The relay's patterns
/// let "the" and a few more stand before an optional word, so such a text still matches, but
/// it is cut off.
const ARTICLES: &[&str] = &["the", "a", "an", "my", "some"];
/// One word that opens a longer command that means something else: "play" is the start of
/// "play <name>", "stop" of "stop the music", "cancel" of "cancel the timer". A capture that
/// is only one of these is never closed early ([`bare_opener`]).
const OPENERS: &[&str] = &["play", "stop", "cancel"];

/// The words of the command in `text`, wake and filler words stripped.
fn tokens(text: &str) -> Vec<String> {
    normalize(text)
        .split_whitespace()
        .map(String::from)
        .collect()
}

// ---- comparing words --------------------------------------------------------------------

/// Cell `(i, j)` of the optimal-string-alignment table for `a` and `b`.
fn osa_cell(d: &[Vec<usize>], a: &[u8], b: &[u8], i: usize, j: usize) -> usize {
    let sub = d[i - 1][j - 1] + usize::from(a[i - 1] != b[j - 1]);
    let best = sub.min(d[i - 1][j] + 1).min(d[i][j - 1] + 1);
    let swapped = i > 1 && j > 1 && a[i - 1] == b[j - 2] && a[i - 2] == b[j - 1];
    if swapped {
        best.min(d[i - 2][j - 2] + 1)
    } else {
        best
    }
}

/// Edit distance between two words where inserting, deleting, replacing or swapping two
/// neighbouring letters each cost one.
fn osa(a: &[u8], b: &[u8]) -> usize {
    let mut d = vec![vec![0usize; b.len() + 1]; a.len() + 1];
    d[0] = (0..=b.len()).collect();
    for (i, row) in d.iter_mut().enumerate() {
        row[0] = i;
    }
    for i in 1..=a.len() {
        for j in 1..=b.len() {
            d[i][j] = osa_cell(&d, a, b, i, j);
        }
    }
    d[a.len()][b.len()]
}

/// Whether the spoken word `tok` is the grammar's word `pat`: equal, or, with `tolerant` and a
/// word of five letters or more, within one edit per five letters of `pat`.
fn word_eq(pat: &str, tok: &str, tolerant: bool) -> bool {
    if pat == tok {
        return true;
    }
    let tol = pat.len() / 5;
    tolerant
        && tol > 0
        && pat.len().abs_diff(tok.len()) <= tol
        && osa(pat.as_bytes(), tok.as_bytes()) <= tol
}

/// A count of one to three digits.
pub(crate) fn is_count(t: &str) -> bool {
    (1..=3).contains(&t.len()) && t.bytes().all(|b| b.is_ascii_digit())
}

/// A percent from 0 to 100 without a leading zero: the relay's `100|[1-9]?\d`.
pub(crate) fn is_pct(t: &str) -> bool {
    let b = t.as_bytes();
    let digits = b.iter().all(u8::is_ascii_digit);
    digits && (t == "100" || b.len() == 1 || (b.len() == 2 && b[0] != b'0'))
}

/// The count words a timer takes, with the relay's list (`NUMBER_WORDS`).
pub const NUMBER_WORDS: &[&str] = &[
    "a",
    "an",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "fifteen",
    "twenty",
    "twenty five",
    "thirty",
    "forty",
    "forty five",
    "fifty",
    "sixty",
    "ninety",
];
/// The units a timer takes.
pub const UNITS: &[&str] = &[
    "second", "seconds", "sec", "secs", "minute", "minutes", "min", "mins", "hour", "hours", "hr",
    "hrs",
];
/// "half an hour", the other way to say how long a timer is.
const HALF: [&str; 3] = ["half", "an", "hour"];

/// Words that open a name where they are really another command or a choice for Hermes
/// (the relay's `NOT_A_NAME`; "the next", "the previous" and "the last" are checked apart).
const NOT_A_NAME: &[&str] = &[
    "some",
    "something",
    "anything",
    "more",
    "again",
    "it",
    "this",
    "that",
    "my",
    "next",
    "previous",
    "last",
    "music",
    "song",
    "songs",
    "track",
    "tracks",
    "tunes",
];
/// Words that make a "play ..." request a playlist, album, show or artist, which is
/// Hermes's (the relay's `NOT_A_TRACK_REQUEST`).
const NOT_A_TRACK_REQUEST: &[&str] = &[
    "playlist",
    "album",
    "podcast",
    "radio",
    "station",
    "episode",
    "audiobook",
    "liked",
    "artist",
];

/// The looks of the lamp a command may name: the relay's `LOOKS` (`dim` is left out: "lamp dim"
/// is a request for dimmer).
pub const LOOKS: &[&str] = &[
    "warm", "cozy", "cosy", "night", "candle", "white", "neutral", "daylight", "cool", "reading",
    "focus", "sunset", "ocean", "forest", "rose", "lavender", "red", "green", "blue", "purple",
    "pink", "orange", "yellow", "cyan", "default",
];
/// The looks that may be said as `<look> light` ("night light"): `night`, `reading`, `candle`.
pub const NIGHT_LOOKS: &[&str] = &["night", "reading", "candle"];
/// A look that may be said alone to the lamp in focus (the relay's `BARE_LOOK`): every look
/// but the two that are also plain words about a result.
fn is_bare_look(word: &str) -> bool {
    LOOKS.contains(&word) && word != "cool" && word != "focus"
}
/// The lamp's party modes: the relay's `PARTY_MODES`.
pub const PARTY_MODES: &[&str] = &["party", "disco", "chill", "rainbow", "breathe"];

/// Whether any of `rest` is one of `words`.
fn any_word(rest: &[&str], words: &[&str], tolerant: bool) -> bool {
    rest.iter()
        .any(|t| words.iter().any(|w| word_eq(w, t, tolerant)))
}

/// Words a playlist name said before "playlist" may not begin with: the relay's `LEAD_NAME`.
const NOT_A_PLAYLIST_LEAD: &[&str] = &["the", "my", "some", "songs", "music", "tracks", "from"];

/// Verbs that do something else to a playlist: never a misheard "play" ([`Slot::Verb`]), the
/// relay's `NOT_A_PLAYLIST_VERB`.
const NOT_A_PLAYLIST_VERB: &[&str] = &[
    "add", "remove", "delete", "clear", "copy", "move", "save", "share", "merge", "import",
    "export", "rename", "show", "find", "open", "list", "create", "make", "stop", "pause", "skip",
    "next", "not", "dont", "no",
];

/// How many words at the start of `rest` are a place in the queue ("next", "the previous",
/// "another"), 0 if none: not a playlist's name. The relay's `PLAYLIST_REFERENCE`.
fn place_in_queue(rest: &[&str]) -> usize {
    let lead = usize::from(rest.first() == Some(&"the") && rest.len() > 1);
    match rest.get(lead) {
        Some(&("next" | "previous" | "last")) => lead + 1,
        Some(&"another") if lead == 0 => 1,
        _ => 0,
    }
}

/// The relay's `NOT_A_NAME`: the name may not begin with one of [`NOT_A_NAME`] followed by
/// more words, nor with "the next", "the previous" or "the last" followed by more words.
fn not_a_name(rest: &[&str], tolerant: bool) -> bool {
    let one = rest.len() >= 2 && any_word(&rest[..1], NOT_A_NAME, tolerant);
    let ordinal = ["next", "previous", "last"];
    let two = rest.len() >= 3 && rest[0] == "the" && any_word(&rest[1..2], &ordinal, tolerant);
    !(one || two)
}

/// The relay's guards on the artist of `play_artist`: not "my ...", not "spotify" alone, and
/// no playlist, album, podcast, radio, station, episode, audiobook or liked.
fn not_my_playlist(rest: &[&str], tolerant: bool) -> bool {
    let mine = rest.len() >= 2 && rest[0] == "my";
    let spotify = rest == ["spotify"];
    let banned = &NOT_A_TRACK_REQUEST[..NOT_A_TRACK_REQUEST.len() - 1];
    !(mine || spotify || any_word(rest, banned, tolerant))
}

// ---- the pattern notation ---------------------------------------------------------------

/// A slot in a pattern: where a value is taken from the text.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum Slot {
    /// A timer count: digits or a count word. Group `n`.
    Num,
    /// A volume percent. Group `n`.
    Pct,
    /// A timer unit. Group `u`.
    Unit,
    /// "half an hour". Group `half`.
    Half,
    /// What a reminder is for: any words. Group `what`.
    What,
    /// An artist: any words, under the `play_artist` guards. Group `q`.
    Artist,
    /// A track name: any words, under the `play_named` guards. Group `q`.
    Name,
    /// A playlist name: any words. Group `q`.
    Playlist,
    /// A playlist name said before the word "playlist": any words but "from", not beginning with
    /// a determiner or "songs ..." (the relay's `LEAD_NAME`). Group `q`.
    PlaylistLead,
    /// One word that is not a verb that does something else to a playlist
    /// ([`NOT_A_PLAYLIST_VERB`]): a misheard "play". Fills no group.
    Verb,
    /// Whatever words are left, none included, taken by no group: the tail of a command that
    /// is recognised by how it starts (`call_start`).
    Rest,
    /// A look of the lamp, one word of [`LOOKS`]. Group `look`.
    Look,
    /// `night`, `reading` or `candle`, as in "night light". Group `look`.
    NightLook,
    /// A look that may be said alone to the lamp in focus: [`LOOKS`] but `cool` and `focus`,
    /// which are also what is said about a result. Group `look`.
    BareLook,
    /// A party mode, one word of [`PARTY_MODES`]. Group `mode`.
    PartyMode,
}

impl Slot {
    /// The relay's group name for the slot.
    fn key(self) -> &'static str {
        match self {
            Slot::Num | Slot::Pct => "n",
            Slot::Unit => "u",
            Slot::Half => "half",
            Slot::What => "what",
            Slot::Artist | Slot::Name | Slot::Playlist | Slot::PlaylistLead => "q",
            Slot::Verb => "verb",
            Slot::Rest => "rest",
            Slot::Look | Slot::NightLook | Slot::BareLook => "look",
            Slot::PartyMode => "mode",
        }
    }

    /// The slot a `{name}` in a pattern stands for.
    fn from_name(name: &str) -> Slot {
        const NAMES: &[(&str, Slot)] = &[
            ("n", Slot::Num),
            ("pct", Slot::Pct),
            ("u", Slot::Unit),
            ("half", Slot::Half),
            ("what", Slot::What),
            ("artist", Slot::Artist),
            ("name", Slot::Name),
            ("playlist", Slot::Playlist),
            ("plead", Slot::PlaylistLead),
            ("verb", Slot::Verb),
            ("rest", Slot::Rest),
            ("look", Slot::Look),
            ("nlook", Slot::NightLook),
            ("blook", Slot::BareLook),
            ("pmode", Slot::PartyMode),
        ];
        NAMES
            .iter()
            .find(|(n, _)| *n == name)
            .map(|(_, slot)| *slot)
            .unwrap_or_else(|| panic!("unknown slot {{{name}}} in an intent pattern"))
    }

    /// Whether a free-text slot may start at `rest` (its guards).
    fn guard_ok(self, rest: &[&str], tolerant: bool) -> bool {
        match self {
            Slot::Name => {
                not_a_name(rest, tolerant) && !any_word(rest, NOT_A_TRACK_REQUEST, tolerant)
            }
            Slot::Artist => not_my_playlist(rest, tolerant),
            // the relay's `(?!PLAYLIST_REFERENCE$)`: "play playlist next" names no list
            Slot::Playlist => {
                let at = place_in_queue(rest);
                at == 0 || at != rest.len()
            }
            Slot::PlaylistLead => {
                // "switch to the next playlist" is the player's: the relay's
                // `(?!PLAYLIST_REFERENCE playlist(?: |$))`
                let at = place_in_queue(rest);
                if at > 0 && rest.get(at) == Some(&"playlist") {
                    return false;
                }
                // the relay's `(?!(?:the|my|some|songs|music|tracks|from) )`: a word that is
                // the request's own, with more words after it
                !(rest.len() >= 2 && NOT_A_PLAYLIST_LEAD.contains(&rest[0]))
            }
            _ => true,
        }
    }
}

/// A parsed pattern part.
#[derive(Clone, Debug)]
pub(crate) enum Node {
    Word(String),
    Slot(Slot),
    /// A choice between sequences, optional when followed by `?` in the pattern.
    Group {
        alts: Vec<Vec<Node>>,
        optional: bool,
    },
}

/// Reads a pattern string into [`Node`]s.
struct Parser<'a> {
    chars: &'a [char],
    i: usize,
}

impl Parser<'_> {
    fn peek(&self) -> Option<char> {
        self.chars.get(self.i).copied()
    }

    /// Alternatives separated by `|`, up to a `)` or the end.
    fn alts(&mut self) -> Vec<Vec<Node>> {
        let mut out = vec![self.seq()];
        while self.peek() == Some('|') {
            self.i += 1;
            out.push(self.seq());
        }
        out
    }

    /// Parts one after the other, up to a `|`, a `)` or the end.
    fn seq(&mut self) -> Vec<Node> {
        let mut nodes = Vec::new();
        loop {
            while self.peek() == Some(' ') {
                self.i += 1;
            }
            match self.peek() {
                None | Some(')') | Some('|') => return nodes,
                Some('(') => nodes.push(self.group()),
                Some('{') => nodes.push(self.slot()),
                Some(_) => nodes.push(self.word()),
            }
        }
    }

    fn group(&mut self) -> Node {
        self.i += 1;
        let alts = self.alts();
        assert_eq!(self.peek(), Some(')'), "unclosed ( in an intent pattern");
        self.i += 1;
        let optional = self.peek() == Some('?');
        self.i += usize::from(optional);
        Node::Group { alts, optional }
    }

    fn slot(&mut self) -> Node {
        let name = self.take_while(|c| c != '}');
        assert_eq!(self.peek(), Some('}'), "unclosed {{ in an intent pattern");
        self.i += 1;
        Node::Slot(Slot::from_name(&name[1..]))
    }

    fn word(&mut self) -> Node {
        Node::Word(self.take_while(|c| !" (){|}".contains(c)))
    }

    fn take_while(&mut self, keep: impl Fn(char) -> bool) -> String {
        let start = self.i;
        while self.peek().is_some_and(&keep) {
            self.i += 1;
        }
        self.chars[start..self.i].iter().collect()
    }
}

/// The nodes of one pattern, with the shared parts (`$PLAYER`, `$TRACK`, `$DUR`, `$MINS`, `$ENDS`, `$SUFFIX`)
/// written out.
pub(crate) fn parse(pattern: &str) -> Vec<Node> {
    let text = pattern
        .replace(
            "$PLAYER",
            "(music|song|songs|track|tracks|playback|spotify|player)",
        )
        .replace("$TRACK", "(song|track)")
        .replace("$LAMPW", "(the|my)? (lamp|lamps|light|lights)")
        .replace("$LAMP", "(lamp|lamps|light|lights)")
        .replace("$LITTLE", "(a bit|a little|a little bit)?")
        .replace("$PMODE", "(party|disco|chill|rainbow|breathe)")
        .replace("$DUR", "({n} {u}|{half})")
        .replace("$MINS", "(for {n} (minute|minutes|min|mins))?")
        .replace("$ENDS", "(now|thanks|thank you|please)?")
        .replace(
            "$SUFFIX",
            "((on|from|in|with|using) (my)? spotify)? (on the (desk)? speaker)?",
        );
    let chars: Vec<char> = text.chars().collect();
    let mut parser = Parser {
        chars: &chars,
        i: 0,
    };
    let mut alts = parser.alts();
    assert!(
        parser.peek().is_none() && alts.len() == 1,
        "stray ) or | in {pattern:?}"
    );
    alts.remove(0)
}

/// Every intent in the relay's order, with its patterns (the relay's `INTENTS`). A pattern
/// must cover the whole text.
const TABLE: &[(&str, &[&str])] = &[
    (
        "time",
        &[
            "what time is it (right now|now)?",
            "what is the (current)? time (right now|now)?",
            "(tell me)? (the)? (current)? time",
        ],
    ),
    (
        "date",
        &[
            "what (day|date) is it (today)?",
            "what is (the|todays)? (date|day) (today)?",
            "what is today",
            "(tell me)? (the|todays) date (today)?",
        ],
    ),
    (
        "pause",
        &[
            "pause (the)? $PLAYER?",
            // "sto": the speech model drops the p of "stop" before "the" ("Sto the songs.")
            "(stop|sto) (the)? $PLAYER",
            "(stop|sto) playing (the)? (music|song|songs)?",
        ],
    ),
    (
        "resume",
        &[
            "(resume|unpause) (the)? $PLAYER? (playing)?",
            "continue (playing)? (the)? (music|song|track|spotify|it)",
        ],
    ),
    (
        "play_music",
        &[
            "play",
            "play (the)? (music|song|track|playback)",
            "play (me)? (some|my|the|a few|a)? (music|song|songs|tunes|something) \
             ((from|on|in|with|using) (my)? spotify)?",
            "play (some|my)? spotify (music|songs)?",
            "put on (some|my)? (music|songs|tunes)",
        ],
    ),
    (
        "next",
        &[
            "(the)? next $TRACK",
            "skip (this|the|that)? $TRACK",
            "(play|go to|skip to) (the)? next $TRACK",
        ],
    ),
    (
        "previous",
        &[
            "(the)? previous (song|track)?",
            "go back (a|one|to the previous|to the last) $TRACK",
            "(play)? (the)? (last|previous) $TRACK",
        ],
    ),
    (
        "now_playing",
        &[
            "what is (currently)? playing (right now|now)?",
            "what (song|track) is (this|that|playing) (right now|now)?",
            "(what|which) (song|track) is this",
            "what is this (song|track)",
        ],
    ),
    (
        "volume_up",
        &[
            "volume up",
            "(a bit|a little|a little bit)? louder",
            "turn it up (a bit|a little)?",
            "turn (the)? (volume|music) up",
            "turn up the (volume|music)",
            "(raise|increase) the volume",
        ],
    ),
    (
        "volume_down",
        &[
            "volume down",
            "(a bit|a little|a little bit)? (quieter|softer)",
            "turn it down (a bit|a little)?",
            "turn (the)? (volume|music) down",
            "turn down the (volume|music)",
            "(lower|decrease|reduce) the volume",
        ],
    ),
    (
        "set_volume",
        &[
            "(set)? (the)? volume (to|at)? {pct} (percent)?",
            "(turn|put|bring) (the)? volume (to|at) {pct} (percent)?",
        ],
    ),
    ("mute", &["mute (the)? (music|player|spotify)?"]),
    ("unmute", &["unmute (the)? (music|player|spotify)?"]),
    (
        // one of his own playlists, before play_artist and play_named, which leave a playlist
        // request alone. The last pattern is a misheard "play" ("leave from the playlist X"):
        // one optional word that is not a verb that changes a playlist
        "play_playlist",
        &[
            "play (me)? (some|the)? (songs|music|tracks)? from (the|my)? playlist {playlist} $SUFFIX",
            "play (me)? (some|the)? (songs|music|tracks)? from (the|my)? {plead} playlist $SUFFIX",
            "play (the|my)? playlist {playlist} $SUFFIX",
            "play (the|my)? {plead} playlist $SUFFIX",
            "(switch|change) (it|the music|the playlist)? to (the|my)? playlist {playlist} $SUFFIX",
            "(switch|change) (it|the music|the playlist)? to (the|my)? {plead} playlist $SUFFIX",
            "put on (the|my)? playlist {playlist} $SUFFIX",
            "put on (the|my)? {plead} playlist $SUFFIX",
            "({verb})? (songs|music)? from (the|my)? playlist {playlist} $SUFFIX",
        ],
    ),
    (
        // after play_music, so "... from spotify" is not an artist
        "play_artist",
        &[
            "play (me)? (some|a few|a couple of)? (of)? (the)? \
             (song|songs|music|track|tracks|tunes|something|anything) (by|from|of) \
             {artist} $SUFFIX",
        ],
    ),
    (
        // after every other play command, so "play the next song" is "next"
        "play_named",
        &["play (me)? (the)? $TRACK? {name} $SUFFIX"],
    ),
    (
        "timer_set",
        &[
            "(set|start|put on)? (a|an)? (timer|alarm) for $DUR",
            "(set|start|put on)? (a|an)? $DUR timer",
            "remind me in $DUR to {what}",
            "remind me to {what} in $DUR",
            "in $DUR remind me to {what}",
        ],
    ),
    (
        "timer_cancel",
        &["(cancel|stop|clear|delete) (the|my|that)? (timer|timers|alarm|alarms|reminder|reminders)"],
    ),
    (
        "timer_left",
        &[
            "how (long|much time) (is)? (left|remaining) (on (the|my) timer)?",
            "(what is|how much|how long) left on (the|my) timer",
            "time left on (the|my) timer",
        ],
    ),
    (
        "lamp_on",
        &[
            "$LAMPW on",
            "(turn|switch|put) on $LAMPW",
            "(turn|switch|put) $LAMPW on",
        ],
    ),
    (
        "lamp_off",
        &[
            "$LAMPW off",
            "(turn|switch|put) off $LAMPW",
            "(turn|switch|put) $LAMPW off",
        ],
    ),
    (
        "lamp_toggle",
        &["(turn|switch|toggle) $LAMPW"],
    ),
    (
        "lamp_brighter",
        &[
            "$LAMPW $LITTLE brighter",
            "(make|turn) $LAMPW $LITTLE brighter",
            "(turn up|brighten|raise|increase) $LAMPW (brightness)?",
        ],
    ),
    (
        "lamp_dimmer",
        &[
            "$LAMPW $LITTLE dimmer",
            "(make|turn) $LAMPW $LITTLE dimmer",
            "(turn down|dim|lower|decrease|reduce) $LAMPW (brightness)?",
            "$LAMPW dim",
        ],
    ),
    (
        "lamp_level",
        &[
            "(set)? $LAMPW (brightness)? (to|at)? {pct} (percent)?",
            "(turn|put|bring|set) $LAMPW (brightness)? (to|at) {pct} (percent)?",
        ],
    ),
    (
        "lamp_look",
        &[
            "$LAMPW (to)? {look}",
            "(make|turn|set|change|switch) $LAMPW (to|to be)? (a)? {look} (colour|color)?",
            "(turn on|switch on|put on)? (the)? {nlook} (light|lamp)",
        ],
    ),
    (
        "lamp_party",
        &[
            "(lets)? (start|begin|turn on)? (the)? party (mode)? (on)?",
            "(start|begin|turn on|put the lamp in)? (the)? {pmode} mode (on)? (on the lamp)?",
            "$LAMPW {pmode} (mode)?",
        ],
    ),
    (
        "lamp_party_stop",
        &[
            "(stop|end|finish) (the)? $PMODE (mode)?",
            "$PMODE (mode)? (is)? (off|over)",
            "(stop|end) (the)? $LAMP music (mode)?",
            "$LAMPW music (mode)? off",
        ],
    ),
    (
        "lamp_music",
        &[
            "music mode (on)? (the)? $LAMP",
            "$LAMPW music (mode)?",
            "(make)? $LAMPW (react|respond|listen) to (the)? (music|sound)",
        ],
    ),
    (
        "thanks",
        &["(thanks|thank you|cheers|many thanks) (a lot|so much|very much)?"],
    ),
    (
        "goodbye",
        &["bye (bye)?", "goodbye", "good night", "see you (later)?"],
    ),
    ("good_morning", &["(a)? (very)? good morning", "morning"]),
    (
        "stop_speech",
        &[
            "stop (it|talking)?",
            "(never mind|nevermind)",
            "cancel (that)?",
            "shut up",
            "be quiet",
            "quiet",
            "enough",
        ],
    ),
    (
        // call mode (the relay holds its speech until the call ends). A command that STARTS
        // with one of these is call_start, whatever follows: the far end keeps talking.
        "call_start",
        &[
            "(i am|im)? on (a call|the phone) $MINS {rest}",
            "call mode on $MINS {rest}",
            "(im)? taking a call $MINS {rest}",
        ],
    ),
    (
        "call_end",
        &[
            "(the)? (calls|call is) over $ENDS",
            "call over $ENDS",
            "(the)? call ended $ENDS",
            "(im)? off the (call|phone) $ENDS",
            "call mode off $ENDS",
            "end call mode $ENDS",
        ],
    ),
];

/// The intent names of the grammar's rows, in the relay's order.
pub fn intent_names() -> Vec<&'static str> {
    TABLE.iter().map(|(name, _)| *name).collect()
}

/// One intent with its parsed patterns.
pub(crate) struct Rule {
    pub(crate) name: &'static str,
    pub(crate) patterns: Vec<Vec<Node>>,
}

/// The parsed [`TABLE`], built once.
pub(crate) fn rules() -> &'static [Rule] {
    static RULES: OnceLock<Vec<Rule>> = OnceLock::new();
    RULES.get_or_init(|| {
        TABLE
            .iter()
            .map(|(name, patterns)| Rule {
                name,
                patterns: patterns.iter().map(|p| parse(p)).collect(),
            })
            .collect()
    })
}

/// The slot values of a match, by the relay's group names. The relay's `groupdict()`: every
/// named group of the pattern that matched is a key, and a group that took no part (the `half`
/// of "5 minutes", the `n` of "I'm on a call") is `None`.
pub(crate) type Args = std::collections::BTreeMap<&'static str, Option<String>>;

/// The group names of a pattern, each once, in the order they are written.
fn groups_of(nodes: &[Node]) -> Vec<&'static str> {
    let mut found: Vec<&'static str> = Vec::new();
    for node in nodes {
        let inner = match node {
            Node::Word(_) => Vec::new(),
            Node::Slot(Slot::Rest | Slot::Verb) => Vec::new(),
            Node::Slot(slot) => vec![slot.key()],
            Node::Group { alts, .. } => alts.iter().flat_map(|a| groups_of(a)).collect(),
        };
        for key in inner {
            if !found.contains(&key) {
                found.push(key);
            }
        }
    }
    found
}

/// The [`Args`] of `pattern` when it matched with the slot values `caps`.
pub(crate) fn args_of(pattern: &[Node], caps: Caps) -> Args {
    let mut args: Args = groups_of(pattern).into_iter().map(|g| (g, None)).collect();
    for (key, value) in caps {
        args.insert(key, Some(value));
    }
    args
}

/// Every group name a row's patterns can fill, once each (the relay's `ROWS`).
pub(crate) fn row_groups(name: &str) -> Option<Vec<&'static str>> {
    let rule = rules().iter().find(|r| r.name == name)?;
    let mut found: Vec<&'static str> = Vec::new();
    for key in rule.patterns.iter().flat_map(|p| groups_of(p)) {
        if !found.contains(&key) {
            found.push(key);
        }
    }
    Some(found)
}

// ---- matching ---------------------------------------------------------------------------

/// Slot values taken so far.
pub(crate) type Caps = Vec<(&'static str, String)>;
/// What comes after a part: given the position it ended at, whether the rest matches.
type Next<'k> = &'k mut dyn FnMut(usize, &mut Caps) -> bool;

/// How a [`Run`] reads the words.
#[derive(Clone, Copy, Debug)]
pub(crate) struct Mode {
    /// Running out of words in the middle of the pattern counts as a match: the text could
    /// still grow into one.
    prefix: bool,
    /// A command word may be one edit per five letters off ([`word_eq`]).
    tolerant: bool,
    /// A prefix may be inside a free-text slot (`false`: a free slot never matches, which
    /// leaves the parts of a command that can still be closed on).
    free: bool,
}

/// One matching run of a pattern over the words.
struct Run<'a> {
    toks: &'a [&'a str],
    mode: Mode,
}

impl Run<'_> {
    /// Whether the pattern may end at `pos`: all words are used (or, for a prefix, what is
    /// left starts a trailing "for me", "please" or "iris" the relay strips).
    fn finished(&self, pos: usize) -> bool {
        pos == self.toks.len() || (self.mode.prefix && trail_prefix(&self.toks[pos..]))
    }

    fn seq(&self, nodes: &[Node], pos: usize, caps: &mut Caps, k: Next) -> bool {
        match nodes.split_first() {
            None => k(pos, caps),
            Some((first, rest)) => {
                self.node(first, pos, caps, &mut |p, c| self.seq(rest, p, c, &mut *k))
            }
        }
    }

    fn node(&self, n: &Node, pos: usize, caps: &mut Caps, k: Next) -> bool {
        if self.mode.prefix && pos >= self.toks.len() {
            return true;
        }
        match n {
            Node::Word(w) => self.word(w, pos, caps, k),
            Node::Slot(s) => self.slot(*s, pos, caps, k),
            Node::Group { alts, optional } => {
                alts.iter().any(|a| self.seq(a, pos, caps, &mut *k)) || (*optional && k(pos, caps))
            }
        }
    }

    /// A prefix may end in half a word: the word at `pos`, the last one, starts one of `words`.
    fn partial(&self, pos: usize, words: &[&str]) -> bool {
        let last = self.mode.prefix && pos + 1 == self.toks.len();
        last && words.iter().any(|w| w.starts_with(self.toks[pos]))
    }

    fn word(&self, w: &str, pos: usize, caps: &mut Caps, k: Next) -> bool {
        match self.toks.get(pos) {
            Some(t) if word_eq(w, t, self.mode.tolerant) => k(pos + 1, caps),
            Some(_) => self.partial(pos, &[w]),
            None => false,
        }
    }

    /// Record `text` as the slot `key`, then try the rest; undo it when the rest fails.
    fn take(&self, key: &'static str, text: String, next: usize, caps: &mut Caps, k: Next) -> bool {
        caps.push((key, text));
        if k(next, caps) {
            return true;
        }
        caps.pop();
        false
    }

    fn slot(&self, s: Slot, pos: usize, caps: &mut Caps, k: Next) -> bool {
        match s {
            Slot::Num => self.number(pos, caps, k),
            Slot::Pct => self.one_word(s, is_pct, &[], pos, caps, k),
            Slot::Unit => self.one_word(s, |t| UNITS.contains(&t), UNITS, pos, caps, k),
            Slot::Half => self.half(pos, caps, k),
            Slot::Look => self.one_word(s, |t| LOOKS.contains(&t), LOOKS, pos, caps, k),
            Slot::NightLook => {
                self.one_word(s, |t| NIGHT_LOOKS.contains(&t), NIGHT_LOOKS, pos, caps, k)
            }
            Slot::BareLook => self.one_word(s, is_bare_look, LOOKS, pos, caps, k),
            Slot::PartyMode => {
                self.one_word(s, |t| PARTY_MODES.contains(&t), PARTY_MODES, pos, caps, k)
            }
            Slot::What | Slot::Artist | Slot::Name | Slot::Playlist | Slot::PlaylistLead => {
                self.free(s, pos, caps, k)
            }
            Slot::Verb => match self.toks.get(pos) {
                Some(t) if !NOT_A_PLAYLIST_VERB.contains(t) => k(pos + 1, caps),
                _ => false,
            },
            Slot::Rest => (pos..=self.toks.len()).any(|end| k(end, caps)),
        }
    }

    /// A slot of one word that passes `ok`; `words` are what a half-said last word may start.
    fn one_word(
        &self,
        s: Slot,
        ok: fn(&str) -> bool,
        words: &[&str],
        pos: usize,
        caps: &mut Caps,
        k: Next,
    ) -> bool {
        match self.toks.get(pos) {
            Some(t) if ok(t) => self.take(s.key(), t.to_string(), pos + 1, caps, k),
            Some(_) => self.partial(pos, words),
            None => false,
        }
    }

    /// A timer count: digits, or a count word, "twenty five" before "twenty".
    fn number(&self, pos: usize, caps: &mut Caps, k: Next) -> bool {
        let Some(&t) = self.toks.get(pos) else {
            return false;
        };
        let two = self.toks.get(pos + 1).map(|t2| format!("{t} {t2}"));
        if is_count(t) && self.take("n", t.to_string(), pos + 1, caps, k) {
            return true;
        }
        if let Some(two) = two.filter(|w| NUMBER_WORDS.contains(&w.as_str())) {
            if self.take("n", two, pos + 2, caps, k) {
                return true;
            }
        }
        (NUMBER_WORDS.contains(&t) && self.take("n", t.to_string(), pos + 1, caps, k))
            || self.partial(pos, NUMBER_WORDS)
    }

    /// "half an hour".
    fn half(&self, pos: usize, caps: &mut Caps, k: Next) -> bool {
        for (i, w) in HALF.iter().enumerate() {
            match self.toks.get(pos + i) {
                None => return self.mode.prefix,
                Some(t) if t == w => {}
                Some(_) => return self.partial(pos + i, &[*w]),
            }
        }
        self.take("half", HALF.join(" "), pos + 3, caps, k)
    }

    /// A slot of any words, shortest first, under the slot's guards.
    fn free(&self, s: Slot, pos: usize, caps: &mut Caps, k: Next) -> bool {
        let rest = &self.toks[pos..];
        if !s.guard_ok(rest, self.mode.tolerant) {
            return false;
        }
        if self.mode.prefix {
            return self.mode.free;
        }
        // a name before "playlist" never holds "from" (it ends the request's own words)
        let most = match s {
            Slot::PlaylistLead => rest.iter().position(|w| *w == "from").unwrap_or(rest.len()),
            _ => rest.len(),
        };
        (1..=most).any(|n| self.take(s.key(), rest[..n].join(" "), pos + n, caps, k))
    }
}

/// Whether `rest` is the start of a trailing "for me", "please" or "iris".
fn trail_prefix(rest: &[&str]) -> bool {
    TRAIL.iter().any(|phrase| {
        let words: Vec<&str> = phrase.split(' ').collect();
        let init = rest.len().saturating_sub(1);
        let last_ok = rest
            .last()
            .zip(words.get(init))
            .is_some_and(|(r, w)| w.starts_with(r));
        rest.len() <= words.len() && rest[..init] == words[..init] && last_ok
    })
}

/// The slot values when `pattern` matches `toks` (or, with `mode.prefix`, could still; the
/// values are then only those of a full match, if there is one).
pub(crate) fn run(pattern: &[Node], toks: &[&str], mode: Mode) -> Option<Caps> {
    let r = Run { toks, mode };
    let mut found = Vec::new();
    let ok = r.seq(pattern, 0, &mut Vec::new(), &mut |pos, caps| {
        let done = r.finished(pos);
        if done {
            found = caps.clone();
        }
        done
    });
    ok.then_some(found)
}

pub(crate) const EXACT: Mode = Mode {
    prefix: false,
    tolerant: false,
    free: true,
};
const TOLERANT: Mode = Mode {
    tolerant: true,
    ..EXACT
};
const LIVE: Mode = Mode {
    prefix: true,
    tolerant: true,
    free: true,
};
/// A prefix read with the relay's exact words: no slip in a command word.
const EXACT_LIVE: Mode = Mode {
    tolerant: false,
    ..LIVE
};
/// A prefix that can still become a command that may be closed on: no free-text slot.
const CLOSABLE_LIVE: Mode = Mode {
    free: false,
    ..LIVE
};

/// The [`Args`] of the first of `patterns` that covers all of `toks` exactly (the relay's
/// `first_match`).
pub(crate) fn first_pattern(patterns: &[Vec<Node>], toks: &[&str]) -> Option<Args> {
    patterns
        .iter()
        .find_map(|p| run(p, toks, EXACT).map(|caps| args_of(p, caps)))
}

/// The first row whose name `wanted` accepts and that has a pattern covering all of `toks`
/// exactly: its name and the [`Args`] of that pattern.
pub(crate) fn exact_row(
    toks: &[&str],
    wanted: impl Fn(&str) -> bool,
) -> Option<(&'static str, Args)> {
    rules()
        .iter()
        .filter(|r| wanted(r.name))
        .find_map(|r| first_pattern(&r.patterns, toks).map(|args| (r.name, args)))
}

/// The first rule with a pattern that matches `toks` under `mode`. `open`: the text goes on.
fn find(toks: &[&str], mode: Mode, open: bool) -> Option<Intent> {
    rules().iter().find_map(|rule| {
        rule.patterns
            .iter()
            .find_map(|p| run(p, toks, mode))
            .map(|args| Intent {
                name: rule.name,
                free: args.iter().any(|(k, _)| matches!(*k, "q" | "what")),
                args,
                complete: !open,
                fuzzy: mode.tolerant,
            })
    })
}

/// The text's words with a trailing run of continuation words taken off, and whether there was
/// one.
fn command_words(text: &str) -> (Vec<String>, bool) {
    let mut words = tokens(text);
    let mut open = false;
    while words
        .last()
        .is_some_and(|w| CONTINUATION.contains(&w.as_str()))
    {
        words.pop();
        open = true;
    }
    (words, open)
}

/// The intent in `text`, when the whole utterance (after wake and filler words) is one of the
/// plain commands, else `None`. The relay's exact matcher goes first; only when it finds
/// nothing is a command word allowed its one slip, and the intent is then `fuzzy`. A text that
/// ends in a continuation word still matches, with [`Intent::complete`] false ("pause the
/// music and").
pub fn match_intent(text: &str) -> Option<Intent> {
    match_with(text, true)
}

/// [`match_intent`], with the slip in a command word allowed only when `tolerant`.
fn match_with(text: &str, tolerant: bool) -> Option<Intent> {
    let (words, mut open) = command_words(text);
    let toks: Vec<&str> = words.iter().map(String::as_str).collect();
    open |= toks.last().is_some_and(|w| ARTICLES.contains(w));
    find(&toks, EXACT, open).or_else(|| tolerant.then(|| find(&toks, TOLERANT, open)).flatten())
}

/// The relay's `WAKE_ONLY`: a bare "play" is the start of a longer request unless the session
/// carried a wake phrase.
pub(crate) const WAKE_ONLY: &[&str] = &["play"];
/// The only intents a session without a wake phrase (`armed`, `heard`) may run.
pub const HEARD_OK: &[&str] = &[
    "pause",
    "resume",
    "next",
    "previous",
    "now_playing",
    "volume_up",
    "volume_down",
    "set_volume",
    "mute",
    "unmute",
];

/// The intents a session without a wake phrase may also run, but only inside a music context (the
/// relay's `HEARD_IN_CONTEXT`): the name of a playlist is free text.
pub const HEARD_IN_CONTEXT: &[&str] = &["play_playlist"];
/// The intents that, run by a `Wake` or `Follow` session, open the music context (the relay's
/// `MUSIC_CONTEXT_INTENTS`).
pub const MUSIC_CONTEXT_INTENTS: &[&str] = &[
    "play_music",
    "play_named",
    "play_artist",
    "play_playlist",
    "resume",
    "next",
    "previous",
];

/// What the relay's `match(text, origin)` plus its origin rules (`allowed`, `heard_command`)
/// would run for a session of `origin`: the same intent and arguments, or `None` when the
/// relay would send the text to Hermes or drop it. Only exact, finished matches count: a
/// `fuzzy` one is the listener's guess and the relay's matcher would not make it. A bare
/// "play" needs the `Wake` origin; an `Armed` or `Heard` session (maybe the TV) runs only the
/// music and volume intents of `HEARD_OK`, and only with a media word ([`MEDIA_WORDS`]) in the
/// text.
pub fn relay_intent(text: &str, origin: Origin) -> Option<Intent> {
    let words = tokens(text);
    if origin != Origin::Wake && words == WAKE_ONLY {
        return None;
    }
    let intent = match_intent(text).filter(|i| i.complete && !i.fuzzy)?;
    // room talk in a follow window must not start call mode
    if intent.name == "call_start" && origin != Origin::Wake {
        return None;
    }
    let no_wake = matches!(origin, Origin::Armed | Origin::Heard);
    let media = words.iter().any(|w| MEDIA_WORDS.contains(&w.as_str()));
    (!no_wake || (HEARD_OK.contains(&intent.name) && media)).then_some(intent)
}

/// Whether `text`, a partial transcript, could still grow into a command: it is the start of
/// one of the patterns (a half-said last word counts), or empty. False once it cannot
/// ("what is the weather"), and for a text that already ends in a continuation word.
pub fn live_prefix(text: &str) -> bool {
    could_grow(text, LIVE)
}

/// [`live_prefix`] for commands that may be closed on: a text that has entered a free-text
/// slot ("play bohemian", "remind me in 5 minutes to call") is not one.
pub fn closable_prefix(text: &str) -> bool {
    could_grow(text, CLOSABLE_LIVE)
}

fn could_grow(text: &str, mode: Mode) -> bool {
    let words = tokens(text);
    let toks: Vec<&str> = words.iter().map(String::as_str).collect();
    toks.is_empty()
        || rules()
            .iter()
            .any(|r| r.patterns.iter().any(|p| run(p, &toks, mode).is_some()))
}

/// The words tried after a finished command by [`starts_another`]: every word the patterns
/// write, a value for each kind of slot, and a word no pattern knows (what a free-text slot
/// would take).
fn next_words() -> &'static [String] {
    static WORDS: OnceLock<Vec<String>> = OnceLock::new();
    WORDS.get_or_init(|| {
        let mut words: Vec<String> = ["5", "40", "ten", "bohemian"]
            .iter()
            .chain(UNITS)
            .chain(LOOKS)
            .chain(NIGHT_LOOKS)
            .chain(PARTY_MODES)
            .map(|w| w.to_string())
            .collect();
        words.extend(pattern_words());
        words.sort();
        words.dedup();
        words
    })
}

/// Every word the patterns of the rows write out, in no order, with repeats.
pub(crate) fn pattern_words() -> Vec<String> {
    let mut words = Vec::new();
    let mut pending: Vec<&[Node]> = rules()
        .iter()
        .flat_map(|r| r.patterns.iter().map(Vec::as_slice))
        .collect();
    while let Some(nodes) = pending.pop() {
        for node in nodes {
            match node {
                Node::Word(w) => words.push(w.clone()),
                Node::Slot(_) => {}
                Node::Group { alts, .. } => pending.extend(alts.iter().map(Vec::as_slice)),
            }
        }
    }
    words
}

/// Whether `longer` is a finished, exact command other than `found`: another name, or other
/// slot values.
fn another(found: &Intent, longer: &str) -> bool {
    match_with(longer, false)
        .filter(|i| i.complete)
        .is_some_and(|i| i.name != found.name || i.args != found.args)
}

/// Whether `text`, a finished command, is also the start of a different one: one or two more
/// words ([`next_words`]) make the longer text a finished, exact command with another name or
/// other slot values. "play the song" is ("play the song alarm" plays a song by name), "play
/// music" is ("play music by queen"), "lamp music" is ("lamp music off"); "pause the music" and
/// "set volume to 40" are not ("... 40 percent" is the same command). A second word is tried
/// only after a first that keeps the text the start of a command, read exactly. A capture
/// that holds such a text is not closed on early: a pause inside the longer command would cut
/// it and run the shorter one.
pub fn starts_another(text: &str) -> bool {
    let Some(found) = match_intent(text).filter(|i| i.complete && !i.fuzzy) else {
        return false;
    };
    next_words().iter().any(|first| {
        let one = format!("{text} {first}");
        another(&found, &one)
            || (could_grow(&one, EXACT_LIVE)
                && next_words()
                    .iter()
                    .any(|second| another(&found, &format!("{one} {second}"))))
    })
}

/// Whether `text` is nothing but "play", "stop" or "cancel": a command word that opens a
/// longer command meaning something else, so it is not safe to act on after a short pause.
pub fn bare_opener(text: &str) -> bool {
    let words = tokens(text);
    matches!(words.as_slice(), [w] if OPENERS.contains(&w.as_str()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn name(text: &str) -> Option<&'static str> {
        match_intent(text).map(|i| i.name)
    }

    #[test]
    fn every_pattern_in_the_table_parses() {
        assert_eq!(rules().len(), TABLE.len());
        assert!(rules().iter().all(|r| !r.patterns.is_empty()));
    }

    #[test]
    fn the_grammar_keeps_the_relays_order_of_the_play_commands() {
        let table: Vec<&str> = TABLE.iter().map(|(n, _)| *n).collect();
        let before = |a: &str, b: &str| {
            table.iter().position(|n| *n == a) < table.iter().position(|n| *n == b)
        };
        assert!(before("play_music", "play_artist") && before("play_artist", "play_named"));
        assert!(before("play_music", "next") && before("next", "play_named"));
    }

    #[test]
    fn the_slots_are_filled_as_the_relay_fills_them() {
        let vol = |t: &str| match_intent(t).and_then(|i| i.arg("n").map(String::from));
        assert_eq!(vol("Set volume to 40 percent").as_deref(), Some("40"));
        assert_eq!(vol("volume 40%").as_deref(), Some("40"));
        assert_eq!(vol("volume 100").as_deref(), Some("100"));
        assert_eq!(name("volume 101"), None);
        assert_eq!(name("volume 05"), None);
        let q = |t: &str| match_intent(t).and_then(|i| i.arg("q").map(String::from));
        let yellow = "Iris, play Yellow by Coldplay on Spotify, please.";
        assert_eq!(q(yellow).as_deref(), Some("yellow by coldplay"));
        assert_eq!(q("play some music by Queen").as_deref(), Some("queen"));
        assert_eq!(
            q("Play Love Story on the desk speaker").as_deref(),
            Some("love story")
        );
        assert_eq!(name("play the next song"), Some("next"));
    }

    #[test]
    fn timers_take_digits_words_and_half_an_hour() {
        let t = match_intent("Set a timer for 10 minutes.").expect("a timer");
        assert_eq!(t.args, [("n", "10".into()), ("u", "minutes".into())]);
        let t = match_intent("timer for twenty five minutes").expect("a timer");
        assert_eq!(t.arg("n"), Some("twenty five"));
        let t = match_intent("set a timer for an hour").expect("a timer");
        assert_eq!((t.arg("n"), t.arg("u")), (Some("an"), Some("hour")));
        let t = match_intent("remind me to call mom in half an hour").expect("a reminder");
        assert_eq!(
            (t.arg("what"), t.arg("half")),
            (Some("call mom"), Some("half an hour"))
        );
        let t = match_intent("In 2 hours remind me to stretch.").expect("a reminder");
        assert_eq!(t.arg("what"), Some("stretch"));
        assert_eq!(name("set a timer for fourteen minutes"), None);
    }

    #[test]
    fn a_command_word_may_slip_by_one_edit_per_five_letters() {
        assert_eq!(name("sto the songs"), Some("pause"));
        assert_eq!(name("pasue the music"), Some("pause"));
        assert_eq!(name("resum"), Some("resume"));
        assert_eq!(name("resue the music"), Some("resume"));
        assert_eq!(name("volum up"), Some("volume_up"));
        assert_eq!(name("set a timr for 5 minutes"), Some("timer_set"));
        assert_eq!(name("what is the curent time"), Some("time"));
    }

    #[test]
    fn a_slip_never_turns_one_command_into_another() {
        assert_eq!(name("skip this off"), None);
        assert_eq!(name("skip this son"), None);
        assert_eq!(name("pause the mucus"), None);
        assert_eq!(name("stap the songs"), None, "four letters may not slip");
        assert_eq!(name("set a timer for 5 minuets"), None, "slots stay exact");
        assert_eq!(name("volume four"), None);
    }

    #[test]
    fn the_terminal_rule_wants_every_slot_and_no_loose_end() {
        let done = |t: &str| match_intent(t).map(|i| i.complete);
        assert_eq!(done("set a timer for 5 minutes"), Some(true));
        assert_eq!(done("set a timer for 5 minutes and"), Some(false));
        assert_eq!(done("set a timer for 5 minutes and then"), Some(false));
        assert_eq!(done("pause the music and"), Some(false));
        assert_eq!(done("pause the music but"), Some(false));
        assert_eq!(done("pause the music"), Some(true));
        assert_eq!(done("pause the"), Some(false));
        assert_eq!(done("play the"), Some(false));
        assert_eq!(done("play bohemian rhapsody"), Some(true));
        // an unfinished slot has no intent yet
        assert_eq!(done("remind me to call mom in"), None);
        assert_eq!(done("remind me in 5 minutes to"), None);
        assert_eq!(done("set a timer for 5"), None);
        assert_eq!(done("set a timer for"), None);
        assert_eq!(done("volume to"), None);
    }

    #[test]
    fn a_last_word_that_often_wants_a_noun_does_not_make_a_command_unfinished() {
        for t in [
            "what song is this",
            "which track is this",
            "what track is that",
            "cancel that",
            "play stand by me",
            "play hold me",
            "play it",
        ] {
            let i = match_intent(t).unwrap_or_else(|| panic!("{t:?} gave no intent"));
            assert!(i.complete, "{t:?}");
        }
    }

    #[test]
    fn only_a_match_with_a_free_slot_is_marked_free() {
        let free = |t: &str| match_intent(t).map(|i| i.free);
        assert_eq!(free("play bohemian rhapsody"), Some(true));
        assert_eq!(free("play some music by queen"), Some(true));
        assert_eq!(free("remind me to call mom in 10 minutes"), Some(true));
        assert_eq!(free("remind me in 10 minutes to call mom"), Some(true));
        assert_eq!(free("play the song"), Some(false));
        assert_eq!(free("set a timer for 5 minutes"), Some(false));
        assert_eq!(free("what song is this"), Some(false));
    }

    #[test]
    fn a_match_can_be_closed_on_only_when_exact_finished_and_without_a_free_slot() {
        let closable = |t: &str| match_intent(t).map(|i| i.closable());
        assert_eq!(closable("what time is it"), Some(true));
        assert_eq!(closable("what song is this"), Some(true));
        assert_eq!(closable("set a timer for an hour"), Some(true));
        assert_eq!(closable("play the song"), Some(true));
        assert_eq!(closable("play Bohemian"), Some(false), "free slot");
        assert_eq!(closable("remind me in 10 minutes to call"), Some(false));
        assert_eq!(closable("pause the music and"), Some(false), "loose end");
        assert_eq!(closable("pasue the music"), Some(false), "slipped");
    }

    #[test]
    fn a_slipped_match_is_marked_fuzzy_and_an_exact_one_is_not() {
        let fuzzy = |t: &str| match_intent(t).map(|i| i.fuzzy);
        assert_eq!(fuzzy("pause the music"), Some(false));
        assert_eq!(fuzzy("pasue the music"), Some(true));
        assert_eq!(fuzzy("resum"), Some(true));
        assert_eq!(fuzzy("resume"), Some(false));
        assert_eq!(fuzzy("set a timr for 5 minutes"), Some(true));
    }

    #[test]
    fn the_exact_matcher_wins_over_a_slip_that_would_change_the_meaning() {
        // "songs" ~ "sons": the slip would make this play_artist "anarchy"
        let i = match_intent("play sons of anarchy").expect("a name");
        assert_eq!(
            (i.name, i.arg("q"), i.fuzzy),
            ("play_named", Some("sons of anarchy"), false)
        );
        // "timer" ~ "time", "pause" ~ "cause" and "paying" ~ "playing", "quiet" ~ "quit":
        // other commands, found only by the slip
        for (t, slipped) in [
            ("stop the time", "timer_cancel"),
            ("cancel the time", "timer_cancel"),
            ("cause the music", "pause"),
            ("stop paying", "pause"),
            ("quit", "stop_speech"),
            ("quite", "stop_speech"),
        ] {
            let i = match_intent(t).unwrap_or_else(|| panic!("{t:?} gave no intent"));
            assert_eq!((i.name, i.fuzzy), (slipped, true), "{t:?}");
            assert_eq!(relay_intent(t, Origin::Wake), None, "{t:?}");
        }
    }

    #[test]
    fn the_intent_for_the_relay_is_the_relays_exact_match() {
        let n = |t: &str, o| relay_intent(t, o).map(|i| i.name);
        assert_eq!(n("what time is it", Origin::Wake), Some("time"));
        assert_eq!(n("play sons of anarchy", Origin::Wake), Some("play_named"));
        for t in ["pasue the music", "pause the music and", "tell me a joke"] {
            assert_eq!(n(t, Origin::Wake), None, "{t:?}");
        }
        // a fuzzy match is the listener's guess, not the relay's
        assert_eq!(
            match_intent("pasue the music").map(|i| i.name),
            Some("pause")
        );
    }

    #[test]
    fn a_session_without_a_wake_phrase_runs_only_music_commands_with_a_media_word() {
        let n = |t: &str, o| relay_intent(t, o).map(|i| i.name);
        for o in [Origin::Armed, Origin::Heard] {
            assert_eq!(n("what time is it", o), None, "{o:?}");
            assert_eq!(n("play some music", o), None, "{o:?}");
            assert_eq!(n("set a timer for 5 minutes", o), None, "{o:?}");
            assert_eq!(n("thanks", o), None, "{o:?}");
            assert_eq!(n("stop", o), None, "{o:?}");
            assert_eq!(n("pause", o), None, "no media word: {o:?}");
            assert_eq!(n("next", o), None, "{o:?}");
            assert_eq!(n("pause the music", o), Some("pause"), "{o:?}");
            assert_eq!(n("next song", o), Some("next"), "{o:?}");
            assert_eq!(n("louder", o), Some("volume_up"), "{o:?}");
            assert_eq!(n("volume 40", o), Some("set_volume"), "{o:?}");
            assert_eq!(n("what song is this", o), Some("now_playing"), "{o:?}");
        }
        for o in [Origin::Wake, Origin::Follow] {
            assert_eq!(n("what time is it", o), Some("time"), "{o:?}");
            assert_eq!(n("thanks", o), Some("thanks"), "{o:?}");
            assert_eq!(n("pause", o), Some("pause"), "{o:?}");
            assert_eq!(n("play some music", o), Some("play_music"), "{o:?}");
        }
    }

    #[test]
    fn a_bare_play_needs_a_wake_phrase_in_the_session() {
        let n = |t: &str, o| relay_intent(t, o).map(|i| i.name);
        assert_eq!(n("play", Origin::Wake), Some("play_music"));
        assert_eq!(n("Play.", Origin::Wake), Some("play_music"));
        for o in [Origin::Follow, Origin::Armed, Origin::Heard] {
            assert_eq!(n("play", o), None, "{o:?}");
            assert_eq!(n("Hey Iris, play", o), None, "{o:?}");
        }
        assert_eq!(n("play music", Origin::Follow), Some("play_music"));
    }

    #[test]
    fn the_date_needs_its_article() {
        assert_eq!(name("date"), None);
        assert_eq!(name("the date"), Some("date"));
        assert_eq!(name("todays date"), Some("date"));
        assert_eq!(name("tell me the date"), Some("date"));
        assert_eq!(name("what is the date"), Some("date"));
        assert_eq!(name("what is date"), Some("date"));
    }

    #[test]
    fn a_prefix_that_can_still_be_closed_on_has_not_entered_a_free_slot() {
        for t in [
            "",
            "play",
            "play the",
            "play music",
            "set a timer for 5",
            "remind me in 5 minutes to",
            "pasue the",
        ] {
            assert!(closable_prefix(t), "{t:?} can still be closed on");
        }
        for t in [
            "play bohemian",
            "play bohemian rhapsody by",
            "remind me in 5 minutes to call",
            "remind me to call mom",
            "play some music by queen",
            "what is the weather",
        ] {
            assert!(!closable_prefix(t), "{t:?} cannot");
        }
        assert!(live_prefix("play bohemian") && live_prefix("remind me to call mom"));
    }

    #[test]
    fn a_lone_opener_is_flagged_so_it_is_not_acted_on_early() {
        for t in ["play", "Play.", "stop", "Hey Iris, stop.", "cancel"] {
            assert!(bare_opener(t), "{t:?}");
        }
        for t in ["stop the music", "play music", "pause", "stop it", ""] {
            assert!(!bare_opener(t), "{t:?}");
        }
    }

    #[test]
    fn a_prefix_is_live_while_it_can_still_grow_into_a_command() {
        let live = [
            "",
            "set",
            "set a",
            "set a timer",
            "set a timer for",
            "set a timer for 5",
            "set a timer for 5 min",
            "set a timer for twen",
            "set a timer for twenty five",
            "play",
            "pause",
            "pause the",
            "paus",
            "what",
            "what is the",
            "what time",
            "volume",
            "volume to",
            "remind me",
            "remind me in 5 minutes to call",
            "turn it",
            "okay iris",
            "hey iris set a",
            "pause the music for",
            "play bohemian rhapsody by",
            "half",
            "set a timer for half an",
        ];
        for t in live {
            assert!(live_prefix(t), "{t:?} should be live");
        }
    }

    #[test]
    fn a_prefix_is_dead_once_it_cannot_grow_into_a_command() {
        let dead = [
            "what is the weather",
            "what is the weather like",
            "tell me a joke",
            "pause the music and check",
            "pause the music and",
            "volume 150",
            "set a timer for 5 minutes and",
            "good evening",
            "turn the tv up",
        ];
        for t in dead {
            assert!(!live_prefix(t), "{t:?} should be dead");
        }
    }

    #[test]
    fn the_call_commands_are_recognised_by_how_they_start() {
        for t in [
            "I'm on a call",
            "I am on the phone.",
            "Call mode on",
            "Taking a call",
            "I'm on a call for 10 minutes",
            "I'm on a call yeah so anyway",
            "I'm on a call with John",
            "on the phone for 10 minutes yeah",
            "I'm on a call for John",
        ] {
            assert_eq!(name(t), Some("call_start"), "{t:?}");
        }
        for t in [
            "Call's over.",
            "call is over",
            "I'm off the phone",
            "end call mode",
            "The call is over",
            "the call's over now",
            "call's over, thanks",
            "call is over thank you",
        ] {
            assert_eq!(name(t), Some("call_end"), "{t:?}");
        }
        for t in [
            "call mom",
            "Call John",
            "call me later",
            "call mode",
            "the call is over there",
        ] {
            assert_eq!(name(t), None, "{t:?}");
        }
        let i = match_intent("I'm on a call for 10 minutes yeah").expect("a call");
        assert_eq!(i.arg("n"), Some("10"));
        let i = match_intent("I'm on a call for John").expect("a call");
        assert_eq!(i.json(), r#"{"name":"call_start","args":{}}"#);
        let i = match_intent("on the phone for twenty five minutes").expect("a call");
        assert_eq!(
            i.json(),
            r#"{"name":"call_start","args":{"n":"twenty five"}}"#
        );
        let i = match_intent("call's over").expect("an end");
        assert_eq!(i.json(), r#"{"name":"call_end","args":{}}"#);
    }

    #[test]
    fn call_commands_are_never_closed_on_early_and_only_a_wake_starts_a_call() {
        for t in [
            "call mode on",
            "I'm on a call for ten minutes",
            "call's over",
            "end call mode",
        ] {
            let i = match_intent(t).expect(t);
            assert!(i.complete && !i.closable(), "{t:?}");
        }
        assert!(match_intent("what time is it").is_some_and(|i| i.closable()));
        let n = |t: &str, o| relay_intent(t, o).map(|i| i.name);
        assert_eq!(n("I'm on the phone", Origin::Wake), Some("call_start"));
        for o in [Origin::Follow, Origin::Armed, Origin::Heard] {
            assert_eq!(n("I'm on the phone", o), None, "{o:?}");
        }
        assert_eq!(n("call's over", Origin::Follow), Some("call_end"));
        assert!(live_prefix("I'm on a call and then"));
    }

    #[test]
    fn the_intent_is_written_as_json() {
        let i = match_intent("set the volume to 40%").expect("an intent");
        assert_eq!(i.json(), r#"{"name":"set_volume","args":{"n":"40"}}"#);
        let i = match_intent("what time is it").expect("an intent");
        assert_eq!(i.json(), r#"{"name":"time","args":{}}"#);
        let i = match_intent("play Love Story").expect("an intent");
        assert_eq!(
            i.json(),
            r#"{"name":"play_named","args":{"q":"love story"}}"#
        );
    }

    /// Lamp phrases (from the relay's `POSITIVE` list) with the intent and arguments its patterns
    /// fill: a look, a party mode or a percent.
    type LampCase = (
        &'static str,
        &'static str,
        &'static [(&'static str, &'static str)],
    );
    const LAMP_ARGS: &[LampCase] = &[
        ("lamp on", "lamp_on", &[]),
        ("Turn off the lights", "lamp_off", &[]),
        ("lamp brighter", "lamp_brighter", &[]),
        ("dim the lights", "lamp_dimmer", &[]),
        ("lamp 40 percent", "lamp_level", &[("n", "40")]),
        ("Set the lamp to 40%", "lamp_level", &[("n", "40")]),
        ("lamp warm", "lamp_look", &[("look", "warm")]),
        ("lamp default", "lamp_look", &[("look", "default")]),
        ("make the light red", "lamp_look", &[("look", "red")]),
        ("night light", "lamp_look", &[("look", "night")]),
        (
            "turn on the reading light",
            "lamp_look",
            &[("look", "reading")],
        ),
        ("party mode", "lamp_party", &[]),
        ("Start the party", "lamp_party", &[]),
        ("disco mode", "lamp_party", &[("mode", "disco")]),
        ("the lamp rainbow", "lamp_party", &[("mode", "rainbow")]),
        ("stop the party", "lamp_party_stop", &[]),
        ("music mode on the lamp", "lamp_music", &[]),
    ];

    #[test]
    fn the_lamp_commands_fill_the_relays_arguments() {
        for (text, want, args) in LAMP_ARGS {
            let got = match_intent(text).unwrap_or_else(|| panic!("{text:?} gave no intent"));
            assert_eq!(got.name, *want, "{text:?}");
            let slots: Vec<(&str, &str)> = got.args.iter().map(|(k, v)| (*k, v.as_str())).collect();
            assert_eq!(&slots, args, "{text:?}");
            assert!(
                got.closable(),
                "{text:?} may be closed on: no free-text slot"
            );
        }
        let i = match_intent("lamp warm").expect("an intent");
        assert_eq!(i.json(), r#"{"name":"lamp_look","args":{"look":"warm"}}"#);
    }

    #[test]
    fn the_lamp_toggle_takes_the_plural_and_is_never_closed_on_early() {
        for t in [
            "turn the lamp",
            "switch the lights",
            "toggle the lamp",
            "turn the lamps",
        ] {
            let i = match_intent(t).expect(t);
            assert_eq!(i.name, "lamp_toggle", "{t:?}");
            assert!(i.complete && !i.fuzzy && !i.closable(), "{t:?}");
        }
        // the longer commands it begins are closed on as usual, the plural included
        for (t, want) in [
            ("turn the lamp off", "lamp_off"),
            ("turn on the lamps", "lamp_on"),
            ("switch the lights off", "lamp_off"),
        ] {
            let i = match_intent(t).expect(t);
            assert_eq!(i.name, want, "{t:?}");
            assert!(i.closable(), "{t:?}");
        }
        let n = |t: &str, o| relay_intent(t, o).map(|i| i.name);
        assert_eq!(n("turn the lamp", Origin::Wake), Some("lamp_toggle"));
        assert_eq!(n("turn the lamp", Origin::Heard), None, "it may be the TV");
    }

    #[test]
    fn the_lamp_takes_only_the_words_of_its_lists() {
        for t in [
            "lamp dim",
            "make it red",
            "make the lights great again",
            "lamp 150 percent",
            "turn on the light switch",
            "turn off the lights and lock the door",
            "stop the lamp",
            "red light",
            "party at my house",
            "play party music from my playlist",
        ] {
            let got = match_intent(t).map(|i| i.name);
            assert!(
                !got.is_some_and(|n| n != "lamp_dimmer" && n.starts_with("lamp_")),
                "{t:?} matched {got:?}"
            );
        }
        assert_eq!(name("lamp dim"), Some("lamp_dimmer"));
        assert_eq!(name("play party music"), Some("play_named"));
        assert_eq!(name("stop"), Some("stop_speech"));
        assert_eq!(name("stop the music"), Some("pause"));
        assert_eq!(name("party"), Some("lamp_party"));
        assert_eq!(name("music"), None);
    }

    #[test]
    fn the_lamp_answers_a_wake_or_follow_session_and_never_the_tv() {
        let n = |t: &str, o| relay_intent(t, o).map(|i| i.name);
        for (text, want, _) in LAMP_ARGS {
            for o in [Origin::Wake, Origin::Follow] {
                assert_eq!(n(text, o), Some(*want), "{text:?} {o:?}");
            }
            for o in [Origin::Armed, Origin::Heard] {
                assert_eq!(n(text, o), None, "{text:?} {o:?}: it may be the TV");
            }
        }
        assert!(!HEARD_OK.iter().any(|n| n.starts_with("lamp_")));
    }

    #[test]
    fn a_half_said_lamp_command_is_live_until_it_cannot_grow() {
        for t in [
            "turn off the",
            "lamp",
            "make the lights a bit",
            "party m",
            "lamp 4",
        ] {
            assert!(live_prefix(t), "{t:?}");
        }
        assert!(!live_prefix("turn off the tv"), "not the lamp");
        assert!(closable_prefix("lamp warm") && closable_prefix("make the lights"));
    }

    #[test]
    fn the_text_is_normalised_like_the_relay_does() {
        assert_eq!(
            tokens("Hey Iris, what's the time?"),
            ["what", "is", "the", "time"]
        );
        assert_eq!(
            tokens("Can you pause the music for me please"),
            ["pause", "the", "music"]
        );
        assert_eq!(
            tokens("Set the volume to 40%"),
            ["set", "the", "volume", "to", "40", "percent"]
        );
        assert_eq!(tokens("What’s playing?"), ["what", "is", "playing"]);
        assert!(tokens("okay").is_empty());
    }
}
