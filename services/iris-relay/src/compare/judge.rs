//! Which shadow session goes with which journal event, and whether the two agree.

use super::journal::{Event, GateEvidence, Kind};
use crate::line::ShadowLine;

/// Whether the gate would judge a session at all: its reason is not `none`, `off` or `-`.
fn gate_judged(gate: &str) -> bool {
    !matches!(gate, "none" | "off" | "-")
}

/// A session the shadow routed to a command, the model or Hermes: one the relay handled.
fn handled(route: &str) -> bool {
    matches!(route, "local" | "compound" | "ask" | "fast" | "gateway")
}

/// A drop in the journal pairs with a shadow session of the same origin and word count that the
/// shadow also dropped, or with a file the shadow found gone: the relay deletes what it drops.
fn drop_pairs(s: &ShadowLine, origin: &str, words: u64, route: &str) -> bool {
    s.route == "gone"
        || (s.test == "no" && s.origin == origin && s.words == words && s.route == route)
}

/// The kinds of event that go with a session of a plain (not test) file.
fn plain_pairs(kind: &Kind, s: &ShadowLine) -> bool {
    match kind {
        Kind::Session { chars } => handled(&s.route) && s.text_len == *chars,
        Kind::Skipped { words } => s.route == "skipped:filler" && s.words == *words,
        Kind::LocalOnly => matches!(s.origin.as_str(), "heard" | "armed") && s.route == "local",
        Kind::Answer => s.answer != "none",
        _ => false,
    }
}

fn kind_pairs(kind: &Kind, s: &ShadowLine) -> bool {
    match kind {
        Kind::Dropped { origin, words } => drop_pairs(s, origin, *words, "dropped:no-command"),
        Kind::CallDropped { origin, words } => drop_pairs(s, origin, *words, "dropped:call"),
        Kind::GateDrop { origin } => s.origin == *origin && gate_judged(&s.gate),
        Kind::Test => s.test == "yes",
        Kind::Unreadable => s.route.starts_with("unreadable"),
        _ => s.test == "no" && plain_pairs(kind, s),
    }
}

/// Whether the shadow's session and the journal's event can be the same session.
pub(super) fn can_pair(s: &ShadowLine, e: &Event) -> bool {
    e.kind.as_ref().is_some_and(|kind| kind_pairs(kind, s))
}

/// The result for one paired session.
pub(super) enum Verdict {
    Agree {
        unchecked: Vec<&'static str>,
    },
    Differ {
        fields: Vec<&'static str>,
        shadow: String,
        python: String,
    },
    Cannot(&'static str),
}

/// What the checks of one session found.
#[derive(Default)]
struct Findings {
    /// Fields on which the two differ.
    fields: Vec<&'static str>,
    /// Fields the journal gave no evidence about.
    unchecked: Vec<&'static str>,
    /// How many checks had evidence and agreed.
    checked: usize,
}

impl Findings {
    fn agrees(&mut self) {
        self.checked += 1;
    }

    fn differs(&mut self, field: &'static str) {
        self.fields.push(field);
    }

    fn blind(&mut self, field: &'static str) {
        self.unchecked.push(field);
    }
}

/// The route and command the shadow expects for what the journal shows: when the relay logged a
/// bent command it was playing music, and the shadow's second answer applies.
fn expected(s: &ShadowLine, e: &Event) -> (String, String) {
    let playing = s.if_playing.split_once(':').filter(|_| e.bent);
    match playing {
        Some((route, intent)) if s.test == "yes" => {
            let route = route.split(':').next().unwrap_or(route);
            (format!("test:{route}"), intent.to_string())
        }
        Some((route, intent)) => (route.to_string(), intent.to_string()),
        None => (s.route.clone(), s.intent.clone()),
    }
}

/// The route the journal shows for a test session, as the shadow writes it.
fn seen_test_route(e: &Event) -> Option<&'static str> {
    let routes = [
        (e.several.is_some(), "test:compound"),
        (!e.local.is_empty(), "test:local"),
        (e.test_dropped, "test:dropped"),
    ];
    routes
        .iter()
        .find(|(applies, _)| *applies)
        .map(|(_, route)| *route)
}

/// The route the journal shows for a handled session, as the shadow writes it.
fn seen_route(e: &Event, test: bool) -> Option<String> {
    if test {
        return seen_test_route(e).map(str::to_string);
    }
    if matches!(e.kind, Some(Kind::LocalOnly)) {
        return Some("local".to_string());
    }
    e.route().map(str::to_string)
}

/// The voiceprint gate: the relay's reason against the shadow's.
fn judge_gate(s: &ShadowLine, e: &Event, found: &mut Findings) {
    match (&e.gate, gate_judged(&s.gate)) {
        (Some(GateEvidence { reason: Some(r) }), _) if *r == s.gate => found.agrees(),
        (Some(GateEvidence { reason: Some(_) }), _) => found.differs("gate"),
        (Some(GateEvidence { reason: None }), true) => found.agrees(),
        (Some(GateEvidence { reason: None }), false) if s.gate == "off" => found.blind("gate"),
        (Some(GateEvidence { reason: None }), false) => found.differs("gate"),
        (None, false) => found.agrees(),
        (None, true) => found.blind("gate"),
    }
}

/// A lone `local <name>` after a session the shadow sends to the fast tier or Hermes may be the
/// next session's: a heard or armed session that ran a command has no opening line, and the fast
/// tier's own lines arrive later than the next session's.
fn borrowed_local(s: &ShadowLine, e: &Event, route: &str) -> bool {
    matches!(e.kind, Some(Kind::Session { .. }))
        && s.test == "no"
        && matches!(route, "fast" | "gateway" | "ask")
        && !e.local.is_empty()
        && e.focus_name.is_none()
        && !e.declined
        && e.several.is_none()
}

/// Several commands: how many the journal says, or which, in a test.
fn judge_compound(s: &ShadowLine, e: &Event, intent: &str, found: &mut Findings) {
    let names = e.names();
    let wanted: Vec<&str> = intent.split('+').collect();
    if s.test == "yes" && !names.is_empty() {
        found.agrees();
        if names.iter().map(String::as_str).ne(wanted.iter().copied()) {
            found.differs("intent");
        }
    } else if let Some(n) = e.several {
        found.agrees();
        if wanted.len() as u64 != n {
            found.differs("intent");
        }
    }
}

/// The command a session ran.
fn judge_intent(s: &ShadowLine, e: &Event, route: &str, intent: &str, found: &mut Findings) {
    let names = e.names();
    match route.strip_prefix("test:").unwrap_or(route) {
        "local" if !names.is_empty() => {
            if names.iter().any(|name| name == intent) {
                found.agrees();
            } else if matches!(s.origin.as_str(), "heard" | "armed") {
                // a heard or armed session has no opening line: the `local` line is attributed
                // to it by order, and a neighbour that borrowed one (`borrowed_local`) shifts it
                // by one, so another name is no evidence of another command
                found.blind("intent");
            } else {
                found.agrees();
                found.differs("intent");
            }
        }
        "compound" => judge_compound(s, e, intent, found),
        _ => {}
    }
}

/// Where the session went, for one the relay handled; a drop or a skip is its own evidence.
fn judge_route(s: &ShadowLine, e: &Event, route: &str, intent: &str, found: &mut Findings) {
    let handled_kind = matches!(
        e.kind,
        Some(Kind::Session { .. } | Kind::LocalOnly | Kind::Test)
    );
    if !handled_kind {
        found.agrees();
        return;
    }
    match seen_route(e, s.test == "yes") {
        Some(seen) if seen == route => found.agrees(),
        Some(_) if borrowed_local(s, e, route) => found.blind("route"),
        Some(_) => found.differs("route"),
        None => found.blind("route"),
    }
    judge_intent(s, e, route, intent, found);
}

/// The listener's own intent: why the relay ignored it, and whether its matcher disagreed.
fn judge_listener(s: &ShadowLine, e: &Event, found: &mut Findings) {
    match (s.listener.strip_prefix("ignored:"), &e.listener_ignored) {
        (Some(why), Some(seen)) if why == seen => found.agrees(),
        (_, Some(_)) => found.differs("listener"),
        (Some(_), None) => found.blind("listener"),
        (None, None) => {}
    }
    match (s.agree.as_str(), e.listener_differs) {
        ("no", true) | ("yes", false) if e.route().is_some() => found.agrees(),
        ("yes", true) => found.differs("agree"),
        ("no", false) => found.blind("agree"),
        _ => {}
    }
}

/// What the journal shows of a session, in the shape the shadow's view is shown.
fn python_view(s: &ShadowLine, e: &Event) -> String {
    let names = e.names();
    let command = if names.is_empty() {
        "-".to_string()
    } else {
        names.join("+")
    };
    let gate = match &e.gate {
        None => "none".to_string(),
        Some(GateEvidence { reason: Some(r) }) => r.clone(),
        Some(GateEvidence { reason: None }) => "judged".to_string(),
    };
    let route = seen_route(e, s.test == "yes").unwrap_or_else(|| "-".to_string());
    format!("route={route} intent={command} gate={gate}")
}

/// Judge one paired session.
pub(super) fn judge(s: &ShadowLine, e: &Event) -> Verdict {
    let mut found = Findings::default();
    let (route, intent) = expected(s, e);
    judge_gate(s, e, &mut found);
    judge_route(s, e, &route, &intent, &mut found);
    judge_listener(s, e, &mut found);
    if !found.fields.is_empty() {
        return Verdict::Differ {
            fields: found.fields,
            shadow: format!("route={route} intent={intent} gate={}", s.gate),
            python: python_view(s, e),
        };
    }
    if found.checked == 0 {
        return Verdict::Cannot("the journal shows nothing about this session to compare");
    }
    Verdict::Agree {
        unchecked: found.unchecked,
    }
}

/// A short description of a journal event for the lines that have no shadow session.
pub(super) fn describe(e: &Event) -> String {
    match &e.kind {
        Some(Kind::Session { chars }) => format!("session chars={chars}"),
        Some(Kind::Skipped { words }) => format!("skipped words={words}"),
        Some(Kind::Dropped { origin, words }) => format!("dropped origin={origin} words={words}"),
        Some(Kind::CallDropped { origin, words }) => {
            format!("call-dropped origin={origin} words={words}")
        }
        Some(Kind::LocalOnly) => format!("local-only command={}", e.names().join("+")),
        Some(Kind::Test) => "test".to_string(),
        Some(Kind::Unreadable) => "unreadable".to_string(),
        Some(Kind::GateDrop { origin }) => format!("gate-dropped origin={origin}"),
        Some(Kind::Answer) => "answer".to_string(),
        None => "unknown".to_string(),
    }
}

/// Why a journal event has no shadow session.
pub(super) fn journal_only_reason(e: &Event) -> &'static str {
    match &e.kind {
        Some(Kind::Dropped { .. } | Kind::CallDropped { .. }) => {
            "the relay deletes a session it drops, so voice-notes/ never held it"
        }
        Some(Kind::GateDrop { .. } | Kind::Answer) => {
            "no shadow session of that kind (it began before the shadow or was not kept)"
        }
        _ => "no shadow session for it (before the shadow started, or not kept)",
    }
}
