//! `iris-judge bench`: the prompt and the filter scored over a case file.

use std::io::Write;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use iris_core::paths::Env;
use iris_core::text::{is_space, py_repr};
use serde_json::Value;

use crate::config::{Config, Paths};
use crate::model::{ask, Question};
use crate::pyfmt::{complain, os_error, say};
use crate::rules::{eligible, parse_verdict, Line, Mode, Turn, Verdict};

const HEADER: [&str; 10] = [
    "method",
    "cases",
    "TP",
    "FP",
    "FN",
    "precision",
    "recall",
    "p50 s",
    "p95 s",
    "LLM calls",
];

pub struct Case {
    pub text: String,
    pub for_iris: bool,
    pub context: Vec<String>,
    /// Oldest first.
    pub dialog: Option<Vec<Turn>>,
    note: String,
}

pub struct Options {
    pub cases: String,
    pub modes: String,
    pub rule: String,
    pub repeat: i64,
    pub ignore_dialog: bool,
    pub show_errors: bool,
}

fn turn(item: &Value) -> Option<Turn> {
    let reply = match item.get("reply") {
        None => "",
        Some(value) => value.as_str()?,
    };
    Some(Turn {
        age_s: item.get("ago")?.as_f64()?,
        said: item.get("said")?.as_str()?.to_string(),
        reply: reply.to_string(),
    })
}

fn dialog_of(case: &Value) -> Result<Option<Vec<Turn>>, ()> {
    let Some(raw) = case.get("dialog") else {
        return Ok(None);
    };
    let items = raw.as_array().ok_or(())?;
    let mut turns: Vec<Turn> = items.iter().map(turn).collect::<Option<_>>().ok_or(())?;
    turns.sort_by(|a, b| b.age_s.total_cmp(&a.age_s));
    Ok(Some(turns))
}

fn case_of(value: &Value) -> Result<Case, &'static str> {
    let text = value.get("text").and_then(Value::as_str);
    let for_iris = value.get("for_iris").and_then(Value::as_bool);
    let (Some(text), Some(for_iris)) = (text, for_iris) else {
        return Err("a case needs text and for_iris");
    };
    let shown = |v: &Value| v.as_str().map_or_else(|| v.to_string(), str::to_string);
    let context = value.get("context").and_then(Value::as_array);
    Ok(Case {
        text: text.to_string(),
        for_iris,
        context: context
            .map(|c| c.iter().map(shown).collect())
            .unwrap_or_default(),
        dialog: dialog_of(value).map_err(|()| "dialog is a list of {ago, said, reply}")?,
        note: value.get("note").map(shown).unwrap_or_default(),
    })
}

/// The cases of a jsonl file's text.
pub fn parse_cases(path: &str, text: &str) -> Result<Vec<Case>, String> {
    let lines = text.lines().enumerate();
    lines
        .filter(|(_, line)| !line.trim().is_empty())
        .map(|(at, line)| {
            let number = at + 1;
            let value: Value =
                serde_json::from_str(line).map_err(|e| format!("{path}:{number}: {e}"))?;
            case_of(&value).map_err(|e| format!("{path}:{number}: {e}"))
        })
        .collect()
}

/// The wake rule's verdict per case, from `iris-listen --match`.
fn rule_verdicts(binary: &str, cases: &[Case]) -> Result<Vec<bool>, String> {
    let lines: String = cases
        .iter()
        .map(|c| {
            let words: Vec<&str> = c.text.split(is_space).filter(|w| !w.is_empty()).collect();
            words.join(" ") + "\n"
        })
        .collect();
    let mut child = Command::new(binary)
        .arg("--match")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .map_err(|e| os_error(&e, Path::new(binary)))?;
    let stdin = child.stdin.take();
    let feeder = std::thread::spawn(move || {
        if let Some(mut stdin) = stdin {
            let _ = stdin.write_all(lines.as_bytes());
        }
    });
    let deadline = Instant::now() + Duration::from_secs(30);
    let waiter = std::thread::spawn(move || child.wait_with_output());
    while !waiter.is_finished() {
        if Instant::now() > deadline {
            return Err(format!("{binary} --match timed out after 30 seconds"));
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    let _ = feeder.join();
    let out = waiter
        .join()
        .map_err(|_| format!("{binary} --match was lost"))?
        .map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(format!("{binary} --match failed: {}", out.status));
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let verdicts: Vec<bool> = iris_core::text::lines(&text)
        .iter()
        .map(|row| row.split('\t').next() == Some("wake"))
        .collect();
    if verdicts.len() != cases.len() {
        return Err(format!(
            "{binary} --match answered {} lines for {} cases",
            verdicts.len(),
            cases.len()
        ));
    }
    Ok(verdicts)
}

/// Nearest-rank percentile `p` of `values`.
pub fn percentile(values: &[f64], p: usize) -> Option<f64> {
    let mut ordered = values.to_vec();
    ordered.sort_by(f64::total_cmp);
    let rank = (ordered.len().saturating_mul(p)).div_ceil(100).max(1);
    ordered.get(rank - 1).copied()
}

/// A number for a table cell; `-` when there is none.
pub fn cell(value: Option<f64>) -> String {
    value.map_or("-".to_string(), |v| format!("{v:.2}"))
}

pub fn markdown_table(header: &[&str], rows: &[Vec<String>]) -> String {
    let mut out = vec![
        format!("| {} |", header.join(" | ")),
        format!("|{}|", vec!["---"; header.len()].join("|")),
    ];
    out.extend(rows.iter().map(|row| format!("| {} |", row.join(" | "))));
    out.join("\n")
}

/// One table row from (predicted, expected) pairs.
fn tally(pairs: &[(bool, bool)], calls: usize, latencies: &[f64], label: &str) -> Vec<String> {
    let count = |p: bool, e: bool| pairs.iter().filter(|&&pair| pair == (p, e)).count();
    let (tp, fp, miss) = (count(true, true), count(true, false), count(false, true));
    let share = |of: usize| (of > 0).then(|| tp as f64 / of as f64);
    vec![
        label.to_string(),
        pairs.len().to_string(),
        tp.to_string(),
        fp.to_string(),
        miss.to_string(),
        cell(share(tp + fp)),
        cell(share(tp + miss)),
        cell(percentile(latencies, 50)),
        cell(percentile(latencies, 95)),
        calls.to_string(),
    ]
}

/// The context with invented ages, 6 s apart, the newest 6 s before the text.
fn bench_context(case: &Case) -> Vec<Line> {
    let count = case.context.len();
    let lines = case.context.iter().enumerate();
    lines
        .map(|(i, text)| Line {
            age_s: 6.0 * (count - i) as f64,
            text: text.clone(),
        })
        .collect()
}

/// Run one mode over the cases: the row and the wrong cases.
fn bench_mode(
    mode: Mode,
    cases: &[Case],
    config: &Config,
    options: &Options,
) -> (Vec<String>, Vec<String>) {
    let (mut pairs, mut wrong, mut latencies) = (Vec::new(), Vec::new(), Vec::new());
    for _ in 0..options.repeat {
        for case in cases {
            let mut predicted = false;
            let dialog = case.dialog.as_deref().filter(|_| !options.ignore_dialog);
            if dialog.is_some() || eligible(mode, &case.text) {
                let started = Instant::now();
                let reply = ask(&Question {
                    url: &config.url,
                    model: &config.model,
                    context: &bench_context(case),
                    text: &case.text,
                    dialog,
                    timeout_s: config.timeout_s,
                });
                latencies.push(started.elapsed().as_secs_f64());
                let reply = reply.unwrap_or_else(|e| {
                    complain(&format!("bench: model error: {}", e.message));
                    String::new()
                });
                predicted = parse_verdict(&reply) == Verdict::Yes;
            }
            pairs.push((predicted, case.for_iris));
            if predicted != case.for_iris {
                let kind = if predicted { "FP" } else { "FN" };
                let (text, note) = (py_repr(&case.text), &case.note);
                wrong.push(format!("- {} {kind}: {text} ({note})", mode.as_str()));
            }
        }
    }
    let label = format!("llm {}", mode.as_str());
    (tally(&pairs, latencies.len(), &latencies, &label), wrong)
}

fn modes_of(list: &str) -> Option<Vec<Mode>> {
    let words = list.split(',').map(iris_core::text::trim);
    words
        .filter(|w| !w.is_empty())
        .map(|w| match w {
            "name" => Some(Mode::Name),
            "all" => Some(Mode::All),
            _ => None,
        })
        .collect()
}

fn rule_row(options: &Options, cases: &[Case]) -> Result<Vec<String>, String> {
    let verdicts = rule_verdicts(&options.rule, cases)?;
    let once: Vec<(bool, bool)> = verdicts
        .into_iter()
        .zip(cases.iter().map(|c| c.for_iris))
        .collect();
    let pairs = once.repeat(usize::try_from(options.repeat).unwrap_or(0));
    Ok(tally(&pairs, 0, &[], "rule (iris-listen --match)"))
}

fn table(options: &Options, cases: &[Case], config: &Config, modes: &[Mode]) -> Result<(), String> {
    let (mut rows, mut wrong) = (Vec::new(), Vec::new());
    if !options.rule.is_empty() {
        rows.push(rule_row(options, cases)?);
    }
    for &mode in modes {
        let (row, bad) = bench_mode(mode, cases, config, options);
        rows.push(row);
        wrong.extend(bad);
    }
    let positives = cases.iter().filter(|c| c.for_iris).count();
    say(&format!(
        "{} cases ({positives} for Iris), repeat {}, model {}\n",
        cases.len(),
        options.repeat,
        config.model
    ));
    say(&markdown_table(&HEADER, &rows));
    if options.show_errors && !wrong.is_empty() {
        say("");
        for line in wrong {
            say(&line);
        }
    }
    Ok(())
}

/// The exit code.
pub fn run(env: &Env, options: &Options) -> u8 {
    let path = if options.cases.is_empty() {
        Paths::from_env(env).cases
    } else {
        options.cases.clone().into()
    };
    let text = match std::fs::read_to_string(&path) {
        Ok(text) => text,
        Err(e) => {
            complain(&format!(
                "bench: cannot read the cases: {}",
                os_error(&e, &path)
            ));
            return 2;
        }
    };
    let cases = match parse_cases(&path.to_string_lossy(), &text) {
        Ok(cases) => cases,
        Err(e) => {
            complain(&e);
            return 1;
        }
    };
    let config = Config::from_env(env);
    if config.url.is_empty() {
        complain("bench: IRIS_JUDGE_URL is empty");
        return 2;
    }
    let Some(modes) = modes_of(&options.modes) else {
        complain("bench: --modes takes name and all");
        return 2;
    };
    match table(options, &cases, &config, &modes) {
        Ok(()) => 0,
        Err(e) => {
            complain(&e);
            1
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn percentiles_are_nearest_rank() {
        assert_eq!(percentile(&[4.0, 3.0, 2.0, 1.0], 50), Some(2.0));
        assert_eq!(percentile(&[1.0, 2.0, 3.0, 4.0], 95), Some(4.0));
        assert_eq!(percentile(&[], 50), None);
    }

    #[test]
    fn the_shipped_cases_load() {
        let cases = parse_cases("cases", include_str!("../judge-cases.jsonl")).expect("cases");
        assert!(cases.len() >= 50);
        let positives = cases.iter().filter(|c| c.for_iris).count() * 10;
        assert!(positives > cases.len() * 4 && positives < cases.len() * 6);
    }
}
