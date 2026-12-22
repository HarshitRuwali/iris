//! The command line of `iris_notify.py`: tick, status, test and dry-run.

use crate::config::{add_env_file, Config, SOURCES};
use crate::core::{self, log, presence_of, route, Notice, State};
use crate::deps::{Deps, Dry, Real};
use crate::sources::{self, weekly, wrap};
use crate::when;
use iris_core::argparse::{self, Arg, Parser};
use iris_core::paths::Env;
use iris_pyjson::py::{dict, Py};
use serde_json::Value;
use std::cell::RefCell;
use std::ffi::OsString;
use std::io::{self, Write};
use std::path::PathBuf;

mod help;

const TOP: Parser = Parser {
    name: "iris-notify",
    help: help::MAIN,
    args: &[],
};

const COMMANDS: [Parser; 4] = [
    Parser {
        name: "tick",
        help: help::TICK,
        args: &[],
    },
    Parser {
        name: "status",
        help: help::STATUS,
        args: &[Arg::flag("--json")],
    },
    Parser {
        name: "test",
        help: help::TEST,
        args: &[
            Arg::positional("kind")
                .choices(&["meeting", "alert", "t3", "wrap", "weekly", "speaker"]),
            Arg::flag("--work"),
        ],
    },
    Parser {
        name: "dry-run",
        help: help::DRY_RUN,
        args: &[],
    },
];

/// The settings from the environment and then ~/.config/iris/env. A file that cannot be read is
/// passed over, but one that is not UTF-8 is an error: it may hold the switch that says to do
/// nothing.
pub fn load_config() -> Result<Config, &'static str> {
    let mut env = iris_core::envfile::process_env();
    let home = env.get("HOME").map(PathBuf::from).unwrap_or_default();
    match std::fs::read_to_string(home.join(".config/iris/env")) {
        Ok(text) => add_env_file(&text, &mut env),
        Err(e) if e.kind() == io::ErrorKind::InvalidData => {
            return Err("~/.config/iris/env is not valid UTF-8: nothing done");
        }
        Err(_) => {}
    }
    Ok(Config::new(&env, &home))
}

/// One pass: collect from every enabled source, then deliver.
pub fn tick(cfg: &Config, deps: &dyn Deps, state: &mut State) -> Vec<core::Action> {
    if !cfg.enabled {
        return Vec::new();
    }
    let mut new = Vec::new();
    for name in SOURCES {
        if cfg.source_on(name) {
            new.extend(sources::collect(name, cfg, deps, state));
        }
    }
    core::flush(state, new, cfg, deps)
}

/// The notice `test KIND` sends.
fn sample(kind: &str, deps: &dyn Deps, state: &mut State, work: bool) -> Notice {
    let text = match kind {
        "wrap" => wrap::build(deps, state),
        "weekly" => weekly::build(deps),
        "meeting" => "Test: a meeting starts in 15 minutes.".to_owned(),
        "alert" => "Test alert: nothing is wrong.".to_owned(),
        "speaker" => "Test: the speaker is silent.".to_owned(),
        _ => "Test: a T3 thread finished.".to_owned(),
    };
    let mut notice = Notice::new(kind, text);
    notice.work = work;
    notice
}

fn ago(now: f64, then: Option<f64>) -> String {
    let Some(then) = then.filter(|t| *t != 0.0) else {
        return "never".to_owned();
    };
    let minutes = ((now - then) / 60.0).floor() as i64;
    if minutes < 120 {
        format!("{minutes} min ago")
    } else {
        format!("{} h ago", minutes / 60)
    }
}

/// Everything `status` shows.
fn facts(cfg: &Config, deps: &dyn Deps, state: &mut State) -> Py {
    let now = deps.now();
    let t = when::at(now);
    let time = (t.hour, t.minute);
    let (presence, voice) = presence_of(&deps.presence(), now);
    let probe = Notice::new("alert", "probe".to_owned());
    let (target, why) = route(&probe, cfg, presence, voice, now, time);
    let section = |name: &str| state.data.get(name).cloned().unwrap_or(Value::Null);
    let (mt, tt, at) = (section("meetings"), section("t3"), section("alerts"));
    let (wrapped, weeklied, speaker) = (section("wrap"), section("weekly"), section("speaker"));
    let length = |v: &Value, key: &str| match v.get(key) {
        Some(Value::Array(a)) => a.len(),
        Some(Value::Object(o)) => o.len(),
        _ => 0,
    } as i64;
    let or = |v: &Value, key: &str, default: &str| {
        v.get(key).map_or_else(|| Py::from(default), Py::from)
    };
    let clock = |(h, m): (u32, u32)| format!("{h:02}:{m:02}");
    let sources = Py::Dict(
        SOURCES
            .iter()
            .map(|n| (n.to_string(), dict([("on", cfg.source_on(n).into())])))
            .collect(),
    );
    let voice_text = voice
        .filter(|v| *v != 0.0)
        .map_or_else(|| "never seen".to_owned(), |v| ago(now, Some(v)));
    let work_room = if deps.work_room().is_some() {
        "set"
    } else {
        "none: work notices are dropped"
    };
    let calendar = dict([
        ("status", or(&mt, "status", "not checked yet")),
        (
            "checked",
            ago(now, mt.get("fetched").and_then(Value::as_f64)).into(),
        ),
        ("events", length(&mt, "events").into()),
    ]);
    dict([
        ("enabled", cfg.enabled.into()),
        ("speaking", cfg.speak.into()),
        ("presence", presence.into()),
        ("last_voice", voice_text.into()),
        ("speakable_goes_to", target.into()),
        ("because", why.into()),
        (
            "quiet_now",
            core::in_quiet(time, cfg.quiet_from, cfg.quiet_to).into(),
        ),
        (
            "quiet_hours",
            format!("{} to {}", clock(cfg.quiet_from), clock(cfg.quiet_to)).into(),
        ),
        (
            "last_spoken",
            ago(now, state.data.get("last_spoken").and_then(Value::as_f64)).into(),
        ),
        ("waiting", (state.queue_len() as i64).into()),
        ("work_room", work_room.into()),
        ("sources", sources),
        ("calendar", calendar),
        ("t3_tracking", length(&tt, "running").into()),
        ("wrap_next", wrap::next_due(cfg, now).into()),
        ("wrap_last", or(&wrapped, "last_day", "never")),
        ("weekly_next", weekly::next_due(cfg, now).into()),
        ("weekly_last", or(&weeklied, "last_week", "never")),
        ("alerts_file", cfg.alerts_file().exists().into()),
        ("alerts_open", length(&at, "open").into()),
        (
            "speaker_silent",
            speaker.get("silent").map_or(Py::Null, Py::from),
        ),
        (
            "speaker_risk",
            (speaker.get("risk") == Some(&Value::Bool(true))).into(),
        ),
    ])
}

fn render_status(f: &Py) -> String {
    let show = |key: &str| f.get(key).map_or_else(String::new, Py::to_str);
    let on = |v: Option<&Py>| {
        if v.is_some_and(Py::truthy) {
            "on"
        } else {
            "off"
        }
    };
    let calendar = |key: &str| {
        f.get("calendar")
            .and_then(|c| c.get(key))
            .map_or_else(String::new, Py::to_str)
    };
    let mut lines = vec![
        format!(
            "iris-notify: {}, speaking {}",
            on(f.get("enabled")),
            on(f.get("speaking"))
        ),
        format!(
            "presence: {} (his voice: {})",
            show("presence"),
            show("last_voice")
        ),
        format!(
            "a speakable notice now goes to: {} ({})",
            show("speakable_goes_to"),
            show("because")
        ),
        format!(
            "quiet hours {}: {}",
            show("quiet_hours"),
            if f.get("quiet_now").is_some_and(Py::truthy) {
                "in effect"
            } else {
                "not now"
            }
        ),
        format!(
            "last spoken: {}; waiting to be delivered: {}",
            show("last_spoken"),
            show("waiting")
        ),
        format!("work room: {}", show("work_room")),
    ];
    for name in SOURCES {
        let extra = match name {
            "meetings" => format!(
                "calendar {}, checked {}, {} event(s) cached",
                calendar("status"),
                calendar("checked"),
                calendar("events")
            ),
            "t3" => format!("watching {} running thread(s)", show("t3_tracking")),
            "wrap" => format!(
                "next {}, last sent {}",
                show("wrap_next"),
                show("wrap_last")
            ),
            "weekly" => format!(
                "next {}, last sent {}",
                show("weekly_next"),
                show("weekly_last")
            ),
            "speaker" => match f.get("speaker_silent") {
                Some(Py::Bool(true)) => "silent now",
                Some(Py::Bool(false)) if f.get("speaker_risk").is_some_and(Py::truthy) => {
                    "audible, at risk of going silent"
                }
                Some(Py::Bool(false)) => "audible",
                _ => "not checked yet",
            }
            .to_owned(),
            _ if f.get("alerts_file").is_some_and(Py::truthy) => {
                format!("{} open", show("alerts_open"))
            }
            _ => "no alerts.jsonl (the alerts-log plugin is not installed)".to_owned(),
        };
        let item = f
            .get("sources")
            .and_then(|s| s.get(name))
            .and_then(|s| s.get("on"));
        lines.push(format!("  {name:<9}{:<4}{extra}", on(item)));
    }
    lines.join("\n")
}

fn say(out: &mut dyn Write, line: &str) {
    // A reader that went away is no reason to stop.
    let _ = writeln!(out, "{line}");
}

fn report(out: &mut dyn Write, actions: &[core::Action]) {
    for (action, kind, why) in actions {
        say(out, &format!("{kind}: {action} ({why})"));
    }
}

fn run_tick(cfg: &Config, deps: &dyn Deps) -> io::Result<i32> {
    let actions = {
        let Some(_lock) = core::lock(&cfg.lock_file())? else {
            log("another tick is running; skipped");
            return Ok(0);
        };
        let mut state = State::load(&cfg.state_file());
        let actions = tick(cfg, deps, &mut state);
        state.save(&cfg.state_file())?;
        actions
    };
    for (action, kind, why) in actions {
        log(&format!("{kind}: {action} ({why})"));
    }
    Ok(0)
}

fn run_dry(cfg: &Config, real: &dyn Deps, out: &mut dyn Write) {
    let mut state = State::load(&cfg.state_file());
    say(out, &render_status(&facts(cfg, real, &mut state)));
    say(out, "");
    say(out, "a tick now would:");
    let actions = {
        let dry = Dry {
            real,
            out: RefCell::new(&mut *out),
        };
        tick(cfg, &dry, &mut state)
    };
    if actions.is_empty() {
        say(out, "  do nothing (no source has anything to say)");
    }
    for (action, kind, why) in actions {
        say(out, &format!("  [{kind}] {action}: {why}"));
    }
    say(out, "");
    say(out, "the wrap (Matrix only), as it reads now:");
    say(out, &format!("  {}", wrap::build(real, &mut state)));
    say(out, "");
    say(out, "the weekly summary (Matrix only), as it reads now:");
    for line in weekly::build(real).lines() {
        say(out, &format!("  {line}"));
    }
}

fn run_test(
    cfg: &Config,
    deps: &dyn Deps,
    kind: &str,
    work: bool,
    out: &mut dyn Write,
) -> io::Result<i32> {
    let Some(_lock) = core::lock(&cfg.lock_file())? else {
        eprintln!("another tick is running; try again in a minute");
        return Ok(1);
    };
    let mut state = State::load(&cfg.state_file());
    let notice = sample(kind, deps, &mut state, work);
    let actions = core::flush(&mut state, vec![notice], cfg, deps);
    state.save(&cfg.state_file())?;
    report(out, &actions);
    Ok(0)
}

/// The program. Returns the exit code.
pub fn run(args: &[OsString], env: &Env, out: &mut dyn Write) -> i32 {
    let found = match argparse::parse_or_exit(&TOP, "command", &COMMANDS, args, out) {
        Ok(found) => found,
        Err(code) => return code,
    };
    let cfg = match load_config() {
        Ok(cfg) => cfg,
        Err(why) => {
            log(why);
            return 1;
        }
    };
    let deps = Real { cfg: &cfg, env };
    let done = match found.command {
        "tick" => run_tick(&cfg, &deps),
        "test" => run_test(
            &cfg,
            &deps,
            found.get("kind").unwrap_or_default(),
            found.has("--work"),
            out,
        ),
        "dry-run" => {
            run_dry(&cfg, &deps, out);
            Ok(0)
        }
        _ => {
            let mut state = State::load(&cfg.state_file());
            let facts = facts(&cfg, &deps, &mut state);
            let text = if found.has("--json") {
                facts.dumps(Some(2))
            } else {
                render_status(&facts)
            };
            say(out, &text);
            Ok(0)
        }
    };
    done.unwrap_or_else(|e| {
        eprintln!("iris-notify: {e}");
        1
    })
}

#[cfg(test)]
mod tests {
    use super::ago;

    #[test]
    fn ages_are_whole_minutes_and_then_whole_hours() {
        assert_eq!(ago(100_000.0, Some(100_000.0 - 119.0)), "1 min ago");
        assert_eq!(ago(100_000.0, Some(100_000.0 - 7_199.0)), "119 min ago");
        assert_eq!(ago(100_000.0, Some(100_000.0 - 7_200.0)), "2 h ago");
    }
}
