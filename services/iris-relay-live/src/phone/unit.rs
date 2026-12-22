//! The recogniser settings the desk listener runs with, read from its systemd unit and the
//! drop-ins beside it, so the phone hears what the desk hears. They are read again before every
//! recording: a drop-in that names another model counts without a restart of the relay (`ear` loads
//! it beside the one that works).

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use iris_core::text::{lines, trim};
use regex::Captures;

use crate::config::{Phone, LISTEN_KEYS};
use crate::rx;

/// What the recogniser is started with.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Setup {
    /// The model directory.
    pub model: String,
    /// What its environment gets besides the relay's own.
    pub env: BTreeMap<String, String>,
}

/// `value` with `%h` and `%%` resolved, then `$NAME` and `${NAME}`; an unknown name stays.
fn expand(value: &str, home: &str, names: &BTreeMap<String, String>) -> String {
    let mut out = String::with_capacity(value.len());
    let mut chars = value.chars().peekable();
    while let Some(c) = chars.next() {
        match (c, chars.peek()) {
            ('%', Some('h')) => out.push_str(home),
            ('%', Some('%')) => out.push('%'),
            _ => {
                out.push(c);
                continue;
            }
        }
        chars.next();
    }
    let Some(variable) = rx!(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?") else {
        return out;
    };
    let named = |found: &Captures<'_>| {
        names
            .get(&found[1])
            .unwrap_or(&found[0].to_string())
            .clone()
    };
    variable.replace_all(&out, named).into_owned()
}

/// The model directory and the settings of the unit `text`: a later line wins, as in systemd. The
/// directory is the third argument of `iris-listen` in the last `ExecStart=` that runs it.
fn parse(text: &str, home: &str) -> (Option<String>, BTreeMap<String, String>) {
    let set = rx!(r#"^Environment\s*=\s*"?([A-Za-z_][A-Za-z0-9_]*)=(.*?)"?$"#);
    let run =
        rx!(r#"iris-listen\s+(?:"[^"]*"|[^\s"']+)\s+(?:"[^"]*"|[^\s"']+)\s+("[^"]*"|[^\s"']+)"#);
    let text: Vec<&str> = lines(text).into_iter().map(trim).collect();
    let none = BTreeMap::new();
    let env: BTreeMap<String, String> = text
        .iter()
        .filter_map(|line| set?.captures(line))
        .map(|c| (c[1].to_string(), expand(&c[2], home, &none)))
        .collect();
    let starts = text.iter().rev().filter(|l| l.starts_with("ExecStart="));
    let model = starts
        .filter_map(|line| run?.captures(line))
        .next()
        .map(|c| expand(c[1].trim_matches('"'), home, &env));
    let kept = env
        .into_iter()
        .filter(|(k, _)| LISTEN_KEYS.contains(&k.as_str()));
    (model, kept.collect())
}

/// The text of the first unit of `units` that can be read, with that of its drop-ins in the order
/// of their names.
fn read(units: &[PathBuf]) -> String {
    let text = |file: &Path| std::fs::read_to_string(file).unwrap_or_default();
    let found = units
        .iter()
        .map(|u| (u, text(u)))
        .find(|(_, t)| !t.is_empty());
    let Some((unit, mut all)) = found else {
        return String::new();
    };
    let mut beside = unit.clone().into_os_string();
    beside.push(".d");
    let entries = std::fs::read_dir(beside).into_iter().flatten().flatten();
    let mut dropins: Vec<PathBuf> = entries.map(|e| e.path()).collect();
    dropins.retain(|p| p.extension().is_some_and(|e| e == "conf"));
    dropins.sort();
    for file in dropins {
        all.push('\n');
        all.push_str(&text(&file));
    }
    all
}

/// The settings to use now, `None` when nothing names a model directory. A variable of the
/// relay's own environment wins over the unit's.
pub fn wanted(phone: &Phone) -> Option<Setup> {
    let (model, mut env) = parse(&read(&phone.units), &phone.home.to_string_lossy());
    env.retain(|name, _| !phone.given.contains(&name.as_str()));
    let model = Some(phone.model.clone())
        .filter(|m| !m.is_empty())
        .or(model);
    model.map(|model| Setup { model, env })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_unit_as_it_is_written() {
        let unit = concat!(
            "[Service]\nEnvironment=M=%h/m\n# Environment=M=/no\n",
            "Environment=\"HOTWORDS_FILE=%h/a b.txt\"\nEnvironment=HOTWORDS_SCORE=4.0\n",
            "Environment=OTHER=100%%\n",
            "ExecStart=/bin/sh -c 'exec %h/bin/iris-listen \"$M/kws\" %h/k.txt \"${M}/p/$NO\"'\n",
            "# ExecStart=/bin/sh -c 'iris-listen a b c'\n",
        );
        let (model, env) = parse(unit, "/home/x");
        assert_eq!(model.as_deref(), Some("/home/x/m/p/$NO"));
        assert_eq!(env.len(), 2);
        assert_eq!(env["HOTWORDS_FILE"], "/home/x/a b.txt");
        let dropin = "Environment=M=/better\nEnvironment=HOTWORDS_SCORE=1\n";
        let (model, env) = parse(&format!("{unit}{dropin}"), "/home/x");
        assert_eq!(model.as_deref(), Some("/better/p/$NO"));
        assert_eq!(env["HOTWORDS_SCORE"], "1");
        assert_eq!(parse("garbage \0\n=\nExecStart=/bin/true\n", "/").0, None);
        assert_eq!(expand("100% %x %", "/h", &env), "100% %x %");
    }
}
