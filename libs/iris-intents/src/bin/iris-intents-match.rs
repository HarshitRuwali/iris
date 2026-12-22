//! `iris-intents-match`: asks the grammar about utterances, one JSON object per line on standard
//! input, one JSON answer per line on standard output, keys sorted. It reads no model and no
//! environment; the alias table is the one embedded in the crate unless `--aliases FILE` names
//! another, and learned aliases are read only from `--learned FILE`.
//!
//! The parity test of the Python relay runs the Python matcher and this command on the same
//! lines and compares the answers; the command is also the quick way to ask what Iris would do
//! with a phrase:
//!
//! ```text
//! echo '{"text": "Set the volume to 40%", "origin": "wake", "playing": false}' | iris-intents-match
//! ```
//!
//! Every request has an `op` (default `match`):
//!
//! | `op` | fields | answer |
//! |---|---|---|
//! | `match` | `text`, `origin`, `playing` | the intent or `null` |
//! | `heard` | `text`, `playing` | the intent a session without a wake phrase may run, or `null` |
//! | `context` | `text`, `origin`, `subject`, `lamp_party`, `last_step` | the follow-up intent or `null` |
//! | `short` | `text`, `subject` | the short question for a garbled follow-up, or `null` |
//! | `listener` | `raw`, `text`, `origin` | `{"intent": ..., "why": ...}` |
//! | `normalize` | `text` | the normalised text |
//! | `alias` | `text` | the normalised text with the aliases applied |
//! | `duration` | `args` | the seconds a timer's arguments ask for, or `null` |
//! | `call_minutes` | `args` | the minutes a call's arguments ask for, or `null` |
//! | `barge` | `text` | `stop`, `hold`, `resume` or `null` |
//! | `reference` | `text` | the intent when it is one of the usual commands, or `null` |
//! | `rewrite` | `text`, `origin`, `playing` | the words the match was made on when they are not the words said, or `null` |
//! | `family` | `text` (an intent's name) | the family that tells an undo from a new command |
//! | `usual_commands` | none | the reference of the usual commands, as the fast tier's prompt holds it |
//! | `vocabulary` | none | the grammar's word lists: `looks`, `party_modes`, `night_looks`, `number_words`, `units`, `heard_ok`, `media_words` |
//!
//! An intent is `{"args": {...}, "name": ..., "text": ...}`; an argument that took no part in the
//! match is `null`. A line that cannot be answered gets `{"error": "..."}`.

use std::io::{self, BufRead, Write};
use std::path::PathBuf;

use iris_intents::{
    barge_phrase, call_minutes, duration_seconds, listener_intent, normalize, rewrite_of,
    short_unmatched, transport_or_volume, usual_commands, Aliases, Intent, LearnedAliases, Matcher,
    Origin, Subject, HEARD_IN_CONTEXT, HEARD_OK, LOOKS, MEDIA_WORDS, MUSIC_CONTEXT_INTENTS,
    NIGHT_LOOKS, NUMBER_WORDS, PARTY_MODES, UNITS,
};
use serde_json::{json, Map, Value};

/// What a request needs to be answered.
type Answer = Result<Value, String>;

fn intent_json(intent: Option<Intent>) -> Value {
    let Some(intent) = intent else {
        return Value::Null;
    };
    let args: Map<String, Value> = intent
        .args
        .iter()
        .map(|(k, v)| {
            (
                (*k).to_string(),
                v.as_ref().map_or(Value::Null, |s| json!(s)),
            )
        })
        .collect();
    let mut out = Map::new();
    out.insert("args".to_string(), Value::Object(args));
    out.insert("name".to_string(), json!(intent.name));
    out.insert("text".to_string(), json!(intent.text));
    Value::Object(out)
}

fn text_of(req: &Value) -> Result<&str, String> {
    req.get("text")
        .and_then(Value::as_str)
        .ok_or_else(|| "a request needs a `text` string".to_string())
}

fn origin_of(req: &Value) -> Result<Origin, String> {
    let word = req.get("origin").and_then(Value::as_str).unwrap_or("wake");
    Origin::parse(word).ok_or_else(|| format!("unknown origin {word:?}"))
}

fn flag(req: &Value, key: &str) -> bool {
    req.get(key).and_then(Value::as_bool).unwrap_or(false)
}

/// The focus a request names; `None` for a word that is no focus (nothing follows then).
fn subject_of(req: &Value) -> Option<Subject> {
    req.get("subject")
        .and_then(Value::as_str)
        .and_then(Subject::parse)
}

/// The `args` object of a request.
fn args_of(req: &Value) -> Result<&Map<String, Value>, String> {
    req.get("args")
        .and_then(Value::as_object)
        .ok_or_else(|| "a request needs an `args` object".to_string())
}

fn listener(req: &Value, text: &str) -> Answer {
    let raw = req.get("raw").unwrap_or(&Value::Null);
    let origin = origin_of(req)?;
    Ok(
        match listener_intent(raw, text, origin, flag(req, "in_context")) {
            Ok(intent) => json!({"intent": intent_json(Some(intent)), "why": ""}),
            Err(why) => json!({"intent": null, "why": why}),
        },
    )
}

fn context(req: &Value, text: &str, matcher: &Matcher) -> Answer {
    let origin = origin_of(req)?;
    let last = req.get("last_step").and_then(Value::as_str);
    let found = subject_of(req).and_then(|subject| {
        matcher.context_match(text, origin, subject, flag(req, "lamp_party"), last)
    });
    Ok(intent_json(found))
}

/// The word lists the grammar's slots take. The lists with an order of their own keep it; the
/// others are sorted, because only their members matter.
fn vocabulary() -> Value {
    fn sorted<'a>(words: &[&'a str]) -> Vec<&'a str> {
        let mut words = words.to_vec();
        words.sort_unstable();
        words
    }
    json!({
        "looks": LOOKS,
        "party_modes": PARTY_MODES,
        "night_looks": NIGHT_LOOKS,
        "number_words": sorted(NUMBER_WORDS),
        "units": sorted(UNITS),
        "heard_ok": sorted(HEARD_OK),
        "heard_in_context": sorted(HEARD_IN_CONTEXT),
        "music_context_intents": sorted(MUSIC_CONTEXT_INTENTS),
        "media_words": sorted(MEDIA_WORDS),
    })
}

/// The requests about one text: what it means, what a session without a wake phrase would run.
fn about_text(op: &str, req: &Value, matcher: &Matcher) -> Answer {
    let text = text_of(req)?;
    Ok(match op {
        "match" => intent_json(matcher.matches(text, origin_of(req)?, flag(req, "playing"))),
        "heard" => {
            intent_json(matcher.heard_command(text, flag(req, "playing"), flag(req, "in_context")))
        }
        "alias" => json!(matcher.alias(&normalize(text))),
        _ => json!(normalize(text)),
    })
}

/// The requests about what the relay makes of a text beside the match itself.
fn about_relay(op: &str, req: &Value, matcher: &Matcher) -> Answer {
    let text = text_of(req)?;
    Ok(match op {
        "barge" => json!(barge_phrase(text).map(|b| b.as_str())),
        "reference" => intent_json(matcher.reference_intent(text)),
        "family" => json!(transport_or_volume(text)),
        _ => {
            let found = matcher.matches(text, origin_of(req)?, flag(req, "playing"));
            json!(rewrite_of(text, found.as_ref()))
        }
    })
}

/// The requests that need the focus or the listener's intent.
fn about_focus(op: &str, req: &Value, matcher: &Matcher) -> Answer {
    let text = text_of(req)?;
    match op {
        "context" => context(req, text, matcher),
        "short" => {
            let prompt = subject_of(req).and_then(|subject| short_unmatched(text, subject));
            Ok(prompt.map_or(Value::Null, |p| json!(p)))
        }
        _ => listener(req, text),
    }
}

/// The requests about the grammar's lists and the arguments of an intent.
fn about_lists(op: &str, req: &Value) -> Answer {
    if op == "vocabulary" {
        return Ok(vocabulary());
    }
    let args = args_of(req)?;
    let read = |k: &str| args.get(k)?.as_str();
    let value = if op == "duration" {
        duration_seconds(read)
    } else {
        call_minutes(read)
    };
    Ok(value.map_or(Value::Null, |v| json!(v)))
}

fn answer(req: &Value, matcher: &Matcher) -> Answer {
    let op = req.get("op").and_then(Value::as_str).unwrap_or("match");
    match op {
        "match" | "heard" | "alias" | "normalize" => about_text(op, req, matcher),
        "context" | "short" | "listener" => about_focus(op, req, matcher),
        "barge" | "reference" | "rewrite" | "family" => about_relay(op, req, matcher),
        "usual_commands" => Ok(json!(usual_commands())),
        "vocabulary" | "duration" | "call_minutes" => about_lists(op, req),
        other => Err(format!("unknown op {other:?}")),
    }
}

/// The matcher the command options describe.
fn matcher_from(args: &[String]) -> Result<Matcher, String> {
    let mut aliases = Aliases::builtin();
    let mut learned = LearnedAliases::none();
    let mut args = args.iter();
    while let Some(flag) = args.next() {
        let value = args.next().ok_or_else(|| format!("{flag} needs a file"))?;
        match flag.as_str() {
            "--aliases" => {
                aliases =
                    Aliases::load(&PathBuf::from(value)).map_err(|e| format!("{value}: {e}"))?;
            }
            "--learned" => learned = LearnedAliases::new(PathBuf::from(value), None),
            _ => return Err(format!("unknown option {flag}")),
        }
    }
    Ok(Matcher::new(aliases, learned))
}

const USAGE: &str = "usage: iris-intents-match [--aliases FILE] [--learned FILE]

Reads one JSON request per line on standard input and prints one JSON answer per line.
A request is {\"text\": ..., \"origin\": \"wake\", \"playing\": false}, or has an \"op\":
match (the default), heard, context, short, listener, normalize, alias, barge, reference,
rewrite, family, usual_commands, duration, call_minutes or vocabulary. The answer to a match is the intent, {\"args\": {...},
\"name\": ..., \"text\": ...}, or null.

  --aliases FILE   an alias table of your own instead of the one built in
  --learned FILE   learned aliases (none are read unless this is given)
  -h, --help       this text";

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args.iter().any(|a| a == "-h" || a == "--help") {
        println!("{USAGE}");
        return;
    }
    let matcher = match matcher_from(&args) {
        Ok(matcher) => matcher,
        Err(why) => {
            let _ = writeln!(io::stderr(), "iris-intents-match: {why}");
            let _ = writeln!(io::stderr(), "{USAGE}");
            std::process::exit(2);
        }
    };
    let mut out = io::stdout().lock();
    for line in io::stdin().lock().lines().map_while(Result::ok) {
        let reply = match serde_json::from_str::<Value>(&line) {
            Ok(req) => answer(&req, &matcher).unwrap_or_else(|why| json!({ "error": why })),
            Err(e) => json!({ "error": format!("not JSON: {e}") }),
        };
        if writeln!(out, "{reply}").is_err() {
            break;
        }
    }
    let _ = out.flush();
}
