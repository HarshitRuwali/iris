//! Reading the Python relay's journal: every line becomes part of the session it belongs to.
//!
//! The relay's `log()` writes `HH:MM:SS <message>`. A line is one of: an opening line (it names
//! what the relay did with a session), a line written while the session was resolved (before the
//! opening line, so it belongs to the next session), a line written after (a handler's, or the
//! fast tier's), or something this reader does not know, which is counted and skipped.

use crate::line::{one_word, PREFIX};

/// The origins a session can have.
const ORIGINS: [&str; 4] = ["wake", "follow", "armed", "heard"];

/// What the relay's opening line for a session was.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) enum Kind {
    /// `session (N chars)`: a wake or follow request that went on to be handled.
    Session { chars: u64 },
    /// `session skipped (filler only, N words)`.
    Skipped { words: u64 },
    /// `<origin> session dropped (<why>, N words)`.
    Dropped { origin: String, words: u64 },
    /// `call mode: <origin> session dropped (N words)`.
    CallDropped { origin: String, words: u64 },
    /// `test session`.
    Test,
    /// `unreadable session moved to ...` or an `error:` line.
    Unreadable,
    /// The voiceprint line of a session the gate dropped (no opening line follows).
    GateDrop { origin: String },
    /// `answer yes to confirm`: the session answered an open question.
    Answer,
    /// A `heard` or `armed` session that ran a local command: there is no opening line, the
    /// session is known from the `local <name>` line alone.
    LocalOnly,
}

/// What the voiceprint line said about a session.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(super) struct GateEvidence {
    /// The reason, when the line carries one (an older relay's does not).
    pub(super) reason: Option<String>,
}

/// One session as the Python journal shows it.
#[derive(Clone, Debug, Default)]
pub(super) struct Event {
    pub(super) kind: Option<Kind>,
    pub(super) gate: Option<GateEvidence>,
    pub(super) local: Vec<String>,
    pub(super) declined: bool,
    pub(super) several: Option<u64>,
    /// The command the focus made of the session (`focus lamp: lamp_look`).
    pub(super) focus_name: Option<String>,
    pub(super) asked: bool,
    /// `test: <origin> session would be dropped`.
    pub(super) test_dropped: bool,
    pub(super) fast: bool,
    pub(super) run: bool,
    pub(super) bent: bool,
    pub(super) path: Option<String>,
    pub(super) listener_ignored: Option<String>,
    pub(super) listener_differs: bool,
}

impl Event {
    /// Whether a `local <name>` line can still belong to this session: it is a handled session
    /// with no command, route or hand-over seen yet. Anything else means the line is a later
    /// session's.
    fn accepts_local(&self) -> bool {
        matches!(self.kind, Some(Kind::Session { .. }))
            && self.local.is_empty()
            && !self.declined
            && self.several.is_none()
            && !self.asked
            && !self.fast
            && !self.run
            && self.path.is_none()
    }

    /// The command names the journal shows for the session.
    pub(super) fn names(&self) -> Vec<String> {
        if self.local.is_empty() {
            self.focus_name.iter().cloned().collect()
        } else {
            self.local.clone()
        }
    }

    /// The route the lines after the opening line show, or `None` when they show none.
    pub(super) fn route(&self) -> Option<&'static str> {
        let fast_path = matches!(self.path.as_deref(), Some("fast" | "lookup"));
        let routes = [
            (self.several.is_some(), "compound"),
            (
                !self.local.is_empty() || self.declined || self.focus_name.is_some(),
                "local",
            ),
            (self.asked, "ask"),
            (self.fast || fast_path, "fast"),
            (self.run || self.path.is_some(), "gateway"),
        ];
        routes
            .iter()
            .find(|(applies, _)| *applies)
            .map(|(_, route)| *route)
    }

    /// A line that adds to this session.
    fn apply(&mut self, add: Add) {
        match add {
            Add::Local(name) | Add::TestLocal(name) => self.local.push(name),
            Add::TestDropped => self.test_dropped = true,
            Add::Declined => self.declined = true,
            Add::Several(n) => self.several = Some(n),
            Add::Known => {}
            Add::Asked => self.asked = true,
            Add::Fast => self.fast = true,
            Add::Run => self.run = true,
            Add::Bent => self.bent = true,
            Add::Path(path) => self.path = Some(path),
            Add::ListenerDiffers => self.listener_differs = true,
        }
    }

    /// A line written while the session was resolved.
    fn note(&mut self, line: Before) {
        match line {
            Before::Gate(evidence) => self.gate = Some(evidence),
            Before::Ignored(why) => self.listener_ignored = Some(why),
            Before::Focus(name) => self.focus_name = Some(name),
            Before::Bent => self.bent = true,
        }
    }
}

/// The part of a journal line after the clock the relay's `log()` puts first, when it has one.
/// Lines from `journalctl` formats that add their own prefix are read after `]: `.
fn message(line: &str) -> Option<&str> {
    fn after_clock(text: &str) -> Option<&str> {
        let bytes = text.as_bytes();
        let shape = b"dd:dd:dd ";
        let fits = bytes.len() >= shape.len()
            && shape.iter().zip(bytes).all(|(want, got)| match want {
                b'd' => got.is_ascii_digit(),
                other => got == other,
            });
        fits.then(|| text.get(shape.len()..)).flatten()
    }
    let line = line.trim_end();
    after_clock(line).or_else(|| {
        line.split_once("]: ")
            .and_then(|(_, rest)| after_clock(rest))
    })
}

/// The number in `text` before `unit` ("12 chars"), when `text` is that.
fn count_before(text: &str, unit: &str) -> Option<u64> {
    text.strip_suffix(unit)?.trim().parse().ok()
}

/// One line of the journal, as far as the comparison reads it.
pub(super) enum Item {
    /// A line that opens a session, or stands for one.
    Opens(Kind, Option<GateEvidence>),
    /// A line the relay writes while it resolves a session, before the opening line: it belongs
    /// to the session that comes after it.
    Before(Before),
    /// A line that adds to the session before it.
    Adds(Add),
    /// Anything else.
    Other,
}

/// What a line written before the opening line says.
pub(super) enum Before {
    /// A voiceprint line: the gate judged the session.
    Gate(GateEvidence),
    /// `listener intent ignored (<why>)`.
    Ignored(String),
    /// `focus <subject>: <name>`.
    Focus(String),
    /// `local: a bent ... while music plays`.
    Bent,
}

/// What a line written after the opening line adds to a session.
pub(super) enum Add {
    Local(String),
    TestLocal(String),
    TestDropped,
    Declined,
    Several(u64),
    /// A line the relay writes that carries nothing the comparison uses.
    Known,
    Asked,
    Fast,
    Run,
    Bent,
    Path(String),
    ListenerDiffers,
}

/// `msg` without `prefix` and without a closing parenthesis, when it has both.
fn inner<'a>(msg: &'a str, prefix: &str) -> Option<&'a str> {
    msg.strip_prefix(prefix)?.strip_suffix(')')
}

/// The opening lines that need no reading of numbers.
fn plain_opening(msg: &str) -> Option<Kind> {
    match msg {
        "test session" => Some(Kind::Test),
        m if m.starts_with("unreadable session moved to ") || m.starts_with("error: ") => {
            Some(Kind::Unreadable)
        }
        m if is_answer(m) => Some(Kind::Answer),
        _ => None,
    }
}

/// `answer yes to <kind>` and `answer no to <kind>`.
fn is_answer(msg: &str) -> bool {
    msg.strip_prefix("answer ")
        .is_some_and(|rest| rest.starts_with("yes to ") || rest.starts_with("no to "))
}

fn session_kind(msg: &str) -> Option<Kind> {
    let chars = count_before(inner(msg, "session (")?, "chars")?;
    Some(Kind::Session { chars })
}

fn skipped_kind(msg: &str) -> Option<Kind> {
    let words = count_before(inner(msg, "session skipped (filler only, ")?, "words")?;
    Some(Kind::Skipped { words })
}

fn call_dropped_kind(msg: &str) -> Option<Kind> {
    let rest = msg.strip_prefix("call mode: ")?;
    let (origin, tail) = rest.split_once(" session dropped (")?;
    let words = count_before(tail.strip_suffix(')')?, "words")?;
    ORIGINS.contains(&origin).then(|| Kind::CallDropped {
        origin: origin.to_string(),
        words,
    })
}

fn dropped_kind(msg: &str) -> Option<Kind> {
    let (origin, tail) = msg.split_once(" session dropped (")?;
    let (_, counted) = tail.strip_suffix(')')?.rsplit_once(", ")?;
    let words = count_before(counted, "words")?;
    ORIGINS.contains(&origin).then(|| Kind::Dropped {
        origin: origin.to_string(),
        words,
    })
}

/// The opening line of a session, if `msg` is one.
fn read_opening(msg: &str) -> Option<Item> {
    plain_opening(msg)
        .or_else(|| session_kind(msg))
        .or_else(|| skipped_kind(msg))
        .or_else(|| call_dropped_kind(msg))
        .or_else(|| dropped_kind(msg))
        .map(|kind| Item::Opens(kind, None))
}

/// A voiceprint line: the gate's verdict on a session, which is the session's own opening line when
/// the gate dropped it.
fn read_voiceprint(msg: &str) -> Option<Item> {
    let rest = msg.strip_prefix("voiceprint: ")?;
    if rest.starts_with("no answer") || rest.starts_with("no score") {
        return Some(Item::Before(Before::Gate(GateEvidence { reason: None })));
    }
    let reason = rest
        .rsplit_once(" reason=")
        .map(|(_, r)| r.split_whitespace().next().unwrap_or("").to_string())
        .filter(|r| !r.is_empty());
    let origin = rest.split(' ').next().unwrap_or("").to_string();
    if rest.contains("dropped, not his voice") {
        return Some(Item::Opens(
            Kind::GateDrop { origin },
            Some(GateEvidence { reason }),
        ));
    }
    if rest.contains("his voice") {
        return Some(Item::Before(Before::Gate(GateEvidence { reason })));
    }
    Some(Item::Other)
}

fn read_message(msg: &str) -> Item {
    read_opening(msg)
        .or_else(|| read_voiceprint(msg))
        .or_else(|| read_before(msg).map(Item::Before))
        .or_else(|| read_addition(msg).map(Item::Adds))
        .unwrap_or(Item::Other)
}

/// A line the relay writes while it resolves a session.
fn read_before(msg: &str) -> Option<Before> {
    if let Some(rest) = msg.strip_prefix("listener intent ignored (") {
        let why = rest.strip_suffix(')')?;
        return Some(Before::Ignored(one_word(why)));
    }
    if msg.starts_with("local: a bent ") {
        return Some(Before::Bent);
    }
    let rest = msg.strip_prefix("focus ")?;
    let (subject, name) = rest.split_once(": ")?;
    let known = ["lamp", "music", "timer"].contains(&subject);
    (known && is_command_name(name)).then(|| Before::Focus(name.to_string()))
}

/// A command name as the relay writes it: lower-case letters and underscores.
fn is_command_name(name: &str) -> bool {
    !name.is_empty() && name.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
}

/// A `local: ...` line: how many commands a request held, a bent command, or the end of several.
fn read_local_colon(msg: &str) -> Option<Add> {
    let rest = msg.strip_prefix("local: ")?;
    if let Some(n) = rest
        .strip_suffix(" commands in one request")
        .and_then(|n| n.parse().ok())
    {
        return Some(Add::Several(n));
    }
    if rest.starts_with("a bent ") {
        return Some(Add::Bent);
    }
    let done = rest.starts_with(|c: char| c.is_ascii_digit()) && rest.contains(" commands done (");
    done.then_some(Add::Known)
}

/// The lines a test session writes instead of running a command.
fn read_test_line(msg: &str) -> Option<Add> {
    if let Some(rest) = msg.strip_prefix("test: local ") {
        let (name, tail) = rest.split_once(' ')?;
        return tail
            .starts_with("would run ")
            .then(|| Add::TestLocal(name.to_string()));
    }
    let dropped = msg.starts_with("test: ") && msg.ends_with(" session would be dropped");
    dropped.then_some(Add::TestDropped)
}

/// `local <name> (<ms> ms)` and `local <name> declined`.
fn read_local_command(msg: &str) -> Option<Add> {
    let rest = msg.strip_prefix("local ")?;
    let (name, tail) = rest.split_once(' ')?;
    if !is_command_name(name) {
        return None;
    }
    if tail == "declined" {
        return Some(Add::Declined);
    }
    let ran = tail.starts_with('(') && tail.ends_with("ms)");
    ran.then(|| Add::Local(name.to_string()))
}

/// The lines about the fast tier, a Hermes run, the listener's drift and the latency.
fn read_plain_addition(msg: &str) -> Option<Add> {
    if msg == "focus: asked again" {
        return Some(Add::Asked);
    }
    if msg.starts_with("listener intent differs (") {
        return Some(Add::ListenerDiffers);
    }
    if msg.starts_with("fast: ") {
        return Some(Add::Fast);
    }
    if msg.starts_with("run ") || msg.starts_with("queued (") {
        return Some(Add::Run);
    }
    let rest = msg.strip_prefix("latency: ")?;
    let path = rest
        .split_whitespace()
        .find_map(|field| field.strip_prefix("path="))?;
    Some(Add::Path(path.to_string()))
}

fn read_addition(msg: &str) -> Option<Add> {
    read_local_colon(msg)
        .or_else(|| read_test_line(msg))
        .or_else(|| read_local_command(msg))
        .or_else(|| read_plain_addition(msg))
}

/// The journal's sessions, in order, and how many lines were of no use.
#[derive(Default)]
pub(super) struct Journal {
    pub(super) events: Vec<Event>,
    /// Lines with the clock that the parser does not know (an older or newer relay, or noise).
    pub(super) unknown: u64,
    /// Lines without the clock (another unit, a continuation line, a journald notice).
    pub(super) unparsed: u64,
    pub(super) lines: u64,
}

impl Journal {
    /// Whether the last session is a failed one already.
    fn ends_unreadable(&self) -> bool {
        matches!(
            self.events.last().map(|e| &e.kind),
            Some(Some(Kind::Unreadable))
        )
    }

    /// A line that opens a session, with the lines that came before it.
    fn open(&mut self, kind: Kind, own_gate: Option<GateEvidence>, before: &mut Event) {
        let mut event = std::mem::take(before);
        event.kind = Some(kind);
        event.gate = own_gate.or(event.gate);
        self.events.push(event);
    }

    /// A `local <name>` line: it belongs to the session before it when that is still waiting
    /// for its command, else it is a `heard` or `armed` session that ran a command and has no
    /// opening line.
    fn local(&mut self, name: String, before: &mut Event) {
        if let Some(event) = self.events.last_mut().filter(|e| e.accepts_local()) {
            event.local.push(name);
            return;
        }
        let mut event = std::mem::take(before);
        event.kind = Some(Kind::LocalOnly);
        event.local.push(name);
        self.events.push(event);
    }

    /// One line of the journal.
    fn take(&mut self, item: Item, before: &mut Event) {
        match item {
            // `error: ...` and `unreadable session moved to ...` are one failed session
            Item::Opens(Kind::Unreadable, None) if self.ends_unreadable() => {}
            Item::Opens(kind, own_gate) => self.open(kind, own_gate, before),
            Item::Before(line) => before.note(line),
            Item::Adds(Add::Local(name)) => self.local(name, before),
            Item::Adds(add) => match self.events.last_mut() {
                Some(event) => event.apply(add),
                None => self.unknown += 1,
            },
            Item::Other => self.unknown += 1,
        }
    }
}

/// Read the journal `text`. The shadow's own lines in it are not the journal's and are skipped.
pub(super) fn read_journal(text: &str) -> Journal {
    let mut journal = Journal::default();
    // the lines written while a session was resolved, waiting for its opening line
    let mut before = Event::default();
    let relevant = text
        .lines()
        .filter(|raw| !raw.trim().is_empty() && !raw.starts_with(PREFIX));
    for raw in relevant {
        journal.lines += 1;
        match message(raw) {
            Some(msg) => journal.take(read_message(msg), &mut before),
            None => journal.unparsed += 1,
        }
    }
    journal
}
