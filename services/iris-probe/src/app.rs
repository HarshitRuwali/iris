//! What each command does.

use crate::cli::{self, Command};
use crate::eval::{self, Observation};
use crate::history::{self, CaseResult, Change, Run, Status};
use crate::matrix::{self, Config, Homeserver};
use crate::scorecard;
use crate::suite::{self, Case, Driver};
use crate::voice;
use iris_core::paths::{self, Env};
use iris_matrix::{Client, Target};
use serde_json::{json, Value};
use std::io::Write;
use std::path::PathBuf;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// Exit status: every case passed.
pub const EXIT_OK: u8 = 0;
/// Exit status: a case failed, or a check did not hold.
pub const EXIT_FAILED: u8 = 1;
/// Exit status: usage or configuration error.
pub const EXIT_USAGE: u8 = 2;

/// How long the scorecard post may take.
const POST_TIMEOUT: Duration = Duration::from_secs(60);
/// A pause after a voice case, so the next one reads a journal that has settled.
const VOICE_GAP: Duration = Duration::from_secs(2);

/// What asking one case came to.
pub enum Outcome {
    /// It ran, and this is what was seen.
    Ran(Observation),
    /// It was not run, and why.
    Skipped(String),
    /// It could not be asked (the homeserver or the journal failed).
    Broken(String),
}

fn say(out: &mut dyn Write, text: &str) {
    let _ = writeln!(out, "{text}");
    let _ = out.flush();
}

fn config_path(env: &Env) -> Result<PathBuf, String> {
    if let Some(path) = env.get("IRIS_PROBE_CONFIG").filter(|p| !p.is_empty()) {
        return Ok(PathBuf::from(path));
    }
    let home = paths::home_dir(env).map_err(|e| e.to_string())?;
    Ok(home.join(".config/iris/probe-matrix.json"))
}

fn suite_path(env: &Env, given: Option<&str>) -> Result<PathBuf, String> {
    if let Some(path) = given {
        return Ok(PathBuf::from(path));
    }
    let home = paths::home_dir(env).map_err(|e| e.to_string())?;
    Ok(home.join(".config/iris/probe-suite.toml"))
}

fn history_path(env: &Env) -> Result<PathBuf, String> {
    let data = paths::data_dir(env).map_err(|e| e.to_string())?;
    Ok(data.join("probe/history.jsonl"))
}

fn spool_path(env: &Env) -> Result<PathBuf, String> {
    let data = paths::data_dir(env).map_err(|e| e.to_string())?;
    Ok(voice::spool_dir(&data))
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

/// The cases a run keeps: `only` by id, then `driver`.
pub fn select(
    cases: Vec<Case>,
    only: &[String],
    driver: Option<Driver>,
) -> Result<Vec<Case>, String> {
    for id in only {
        if !cases.iter().any(|c| &c.id == id) {
            return Err(format!("--only {id}: no such case in the suite"));
        }
    }
    let kept: Vec<Case> = cases
        .into_iter()
        .filter(|c| only.is_empty() || only.contains(&c.id))
        .filter(|c| driver.is_none_or(|d| c.driver == d))
        .collect();
    if kept.is_empty() {
        return Err("no case is left after --only and --driver".to_owned());
    }
    Ok(kept)
}

/// Turn what happened to a case into its result.
pub fn result_of(case: &Case, outcome: Outcome) -> CaseResult {
    let mut result = CaseResult {
        id: case.id.clone(),
        driver: case.driver.name().to_owned(),
        status: Status::Pass,
        first_s: None,
        messages: 0,
        edits: 0,
        reasons: Vec::new(),
        reply: None,
    };
    match outcome {
        Outcome::Ran(obs) => {
            result.reasons = eval::judge(case, &obs);
            result.status = if result.reasons.is_empty() {
                Status::Pass
            } else {
                Status::Fail
            };
            result.first_s = obs.first_s;
            result.messages = obs.messages.len();
            result.edits = obs.edits;
            let text = eval::reply_text(case, &obs);
            if !text.is_empty() {
                result.reply = Some(text.chars().take(300).collect());
            }
        }
        Outcome::Skipped(why) => {
            result.status = Status::Skipped;
            result.reasons = vec![why];
        }
        Outcome::Broken(why) => {
            result.status = Status::Fail;
            result.reasons = vec![why];
        }
    }
    result
}

fn case_line(result: &CaseResult) -> String {
    let mut value = serde_json::to_value(result).unwrap_or(Value::Null);
    if let Some(object) = value.as_object_mut() {
        object.insert("type".to_owned(), json!("case"));
    }
    value.to_string()
}

/// Ask every case in order through `ask`, printing each result as it is known.
pub fn run_cases(
    cases: &[Case],
    ask: &mut dyn FnMut(&Case) -> Outcome,
    out: &mut dyn Write,
) -> Vec<CaseResult> {
    cases
        .iter()
        .map(|case| {
            let result = result_of(case, ask(case));
            say(out, &case_line(&result));
            result
        })
        .collect()
}

/// The real drivers.
struct Live {
    matrix: Option<(Homeserver, Config)>,
    spool: PathBuf,
    voice_given_up: bool,
}

impl Live {
    fn ask(&mut self, case: &Case) -> Outcome {
        match case.driver {
            Driver::Matrix => match &self.matrix {
                Some((server, config)) => match matrix::ask(server, config, case) {
                    Ok(obs) => Outcome::Ran(obs),
                    Err(e) => Outcome::Broken(format!("matrix: {e}")),
                },
                None => Outcome::Broken("matrix: no credentials loaded".to_owned()),
            },
            Driver::Voice => self.ask_voice(case),
        }
    }

    fn ask_voice(&mut self, case: &Case) -> Outcome {
        if self.voice_given_up {
            return Outcome::Skipped(
                "the voice spool stayed busy, so voice cases were skipped".to_owned(),
            );
        }
        if !voice::wait_idle(&self.spool, voice::BUSY_LIMIT, Duration::from_secs(2)) {
            self.voice_given_up = true;
            return Outcome::Skipped(
                "a real request kept the voice spool busy for 10 minutes".to_owned(),
            );
        }
        let mut journal = voice::read_journal;
        let asked = voice::ask(case, &self.spool, &mut journal, voice::Timing::LIVE);
        std::thread::sleep(VOICE_GAP);
        match asked {
            Ok(voice::Asked::Done(obs)) => Outcome::Ran(obs),
            Ok(voice::Asked::Overlapped) => Outcome::Skipped(
                "a real request started while the case ran, so it was skipped".to_owned(),
            ),
            Err(e) => Outcome::Broken(format!("voice: {e}")),
        }
    }
}

fn load_cases(
    env: &Env,
    suite: Option<&str>,
    only: &[String],
    driver: Option<Driver>,
) -> Result<Vec<Case>, String> {
    let path = suite_path(env, suite)?;
    let cases = suite::load(&path).map_err(|e| e.to_string())?;
    select(cases, only, driver)
}

fn dry_run(cases: &[Case], config: Option<&Config>, spool: &std::path::Path, out: &mut dyn Write) {
    if let Some(config) = config {
        say(
            out,
            &json!({"type": "config", "homeserver": config.homeserver,
                    "user_id": config.user_id, "room_id": config.room_id,
                    "iris_user_id": config.iris_user_id})
            .to_string(),
        );
    }
    if cases.iter().any(|c| c.driver == Driver::Voice) {
        say(out, &json!({"type": "spool", "path": spool}).to_string());
    }
    for case in cases {
        say(
            out,
            &json!({"type": "dry-run", "id": case.id, "driver": case.driver.name(),
                    "text": case.text, "local": case.local,
                    "expect_later": case.later.as_ref().map(|l| l.regex.as_str())})
            .to_string(),
        );
    }
}

fn post(env: &Env, text: &str) -> Result<(), String> {
    let client = Client::from_env(env).map_err(|e| e.to_string())?;
    client
        .send(&Target::home(), text, true, POST_TIMEOUT)
        // a post the gateway queued for a homeserver it cannot reach is accepted: it sends it later
        .map(|_delivery| ())
        .map_err(|e| e.to_string())
}

fn run(
    env: &Env,
    options: (Option<String>, Vec<String>, Option<Driver>, bool, bool),
    out: &mut dyn Write,
    err: &mut dyn Write,
) -> u8 {
    let (suite, only, driver, post_it, is_dry) = options;
    let cases = match load_cases(env, suite.as_deref(), &only, driver) {
        Ok(cases) => cases,
        Err(e) => {
            say(err, &format!("iris-probe: {e}"));
            return EXIT_USAGE;
        }
    };
    let config = if cases.iter().any(|c| c.driver == Driver::Matrix) {
        let loaded =
            config_path(env).and_then(|p| matrix::load_config(&p).map_err(|e| e.to_string()));
        match loaded {
            Ok(config) => Some(config),
            Err(e) => {
                say(err, &format!("iris-probe: {e}"));
                return EXIT_USAGE;
            }
        }
    } else {
        None
    };
    let spool = match spool_path(env) {
        Ok(spool) => spool,
        Err(e) => {
            say(err, &format!("iris-probe: {e}"));
            return EXIT_USAGE;
        }
    };
    if cases.iter().any(|c| c.driver == Driver::Voice) && !spool.is_dir() {
        say(
            err,
            &format!(
                "iris-probe: the voice spool {} is not a directory",
                spool.display()
            ),
        );
        return EXIT_USAGE;
    }
    if is_dry {
        dry_run(&cases, config.as_ref(), &spool, out);
        return EXIT_OK;
    }
    let mut live = Live {
        matrix: config.map(|c| (Homeserver::new(&c), c)),
        spool,
        voice_given_up: false,
    };
    let results = run_cases(&cases, &mut |case| live.ask(case), out);
    finish(env, results, post_it, out, err)
}

fn finish(
    env: &Env,
    results: Vec<CaseResult>,
    post_it: bool,
    out: &mut dyn Write,
    err: &mut dyn Write,
) -> u8 {
    let record = Run {
        at: now_secs(),
        version: env!("CARGO_PKG_VERSION").to_owned(),
        cases: results,
    };
    let path = history_path(env);
    let past = path
        .as_ref()
        .ok()
        .and_then(|p| history::load(p).ok())
        .unwrap_or_default();
    let changes = history::compare(&past, &record.cases);
    let kept = path
        .and_then(|p| history::append(&p, &record).map_err(|e| format!("{}: {e}", p.display())));
    if let Err(e) = kept {
        say(
            err,
            &format!("iris-probe: the history was not written: {e}"),
        );
    }
    let card = scorecard::format(&record, &changes);
    say(out, &summary_line(&record, &changes, &card));
    let mut code = if record.count(Status::Fail) > 0 {
        EXIT_FAILED
    } else {
        EXIT_OK
    };
    if post_it {
        if let Err(e) = post(env, &card) {
            say(
                err,
                &format!("iris-probe: the scorecard was not posted: {e}"),
            );
            code = EXIT_FAILED;
        }
    }
    code
}

fn summary_line(run: &Run, changes: &[Change], card: &str) -> String {
    let regressed: Vec<&str> = changes
        .iter()
        .filter_map(|c| match c {
            Change::Regressed(id) => Some(id.as_str()),
            Change::Slower(..) => None,
        })
        .collect();
    let slower: Vec<&str> = changes
        .iter()
        .filter_map(|c| match c {
            Change::Slower(id, ..) => Some(id.as_str()),
            Change::Regressed(_) => None,
        })
        .collect();
    json!({
        "type": "run", "at": run.at, "version": run.version,
        "passed": run.count(Status::Pass), "failed": run.count(Status::Fail),
        "skipped": run.count(Status::Skipped), "p50_first_s": scorecard::p50(run),
        "regressed": regressed, "slower": slower, "scorecard": card,
    })
    .to_string()
}

/// One line of `iris-probe check`: whether it held, what was checked, and the detail.
type Row = (bool, &'static str, String);

/// The account, the token and the room, as the homeserver sees them.
fn check_server(config: &Config) -> Vec<Row> {
    let server = Homeserver::new(config);
    let mut rows = Vec::new();
    rows.push(match server.whoami() {
        Ok(who) if who == config.user_id => (true, "token", format!("signed in as {who}")),
        Ok(who) => (
            false,
            "token",
            format!("belongs to {who}, the file says {}", config.user_id),
        ),
        Err(e) => (false, "token", e.to_string()),
    });
    match server.joined(&config.room_id) {
        Ok(members) => {
            for (who, name) in [
                (&config.user_id, "probe account"),
                (&config.iris_user_id, "Iris"),
            ] {
                let here = members.contains(who);
                let verb = if here { "is in" } else { "is NOT in" };
                rows.push((
                    here,
                    "room",
                    format!("{name} {who} {verb} {}", config.room_id),
                ));
            }
        }
        Err(e) => rows.push((false, "room", e.to_string())),
    }
    rows
}

/// The voice spool and the relay's journal, on this machine.
fn check_local(env: &Env) -> Vec<Row> {
    let spool = match spool_path(env) {
        Ok(spool) => match voice::writable(&spool) {
            Ok(()) => (true, "spool", format!("{} is writable", spool.display())),
            Err(e) => (false, "spool", format!("{}: {e}", spool.display())),
        },
        Err(e) => (false, "spool", e),
    };
    let journal = match voice::read_journal(now_secs()) {
        Ok(_) => (
            true,
            "journal",
            "the relay's journal can be read".to_owned(),
        ),
        Err(e) => (false, "journal", e),
    };
    vec![spool, journal]
}

fn print_rows(rows: &[Row], out: &mut dyn Write) -> bool {
    for (ok, what, detail) in rows {
        let mark = if *ok { "ok  " } else { "FAIL" };
        say(out, &format!("{mark} {what}: {detail}"));
    }
    rows.iter().all(|(ok, ..)| *ok)
}

fn check(env: &Env, out: &mut dyn Write) -> u8 {
    let path = match config_path(env) {
        Ok(path) => path,
        Err(e) => {
            print_rows(&[(false, "config", e)], out);
            return EXIT_USAGE;
        }
    };
    let (config, private) = match matrix::read_config(&path) {
        Ok(found) => found,
        Err(e) => {
            print_rows(&[(false, "config", e.to_string())], out);
            return EXIT_USAGE;
        }
    };
    let mode = if private {
        "0600, no access for others".to_owned()
    } else {
        "must be 0600 (chmod 600)".to_owned()
    };
    let mut rows: Vec<Row> = vec![
        (true, "config", format!("{} is readable", path.display())),
        (private, "mode", mode),
    ];
    rows.extend(check_server(&config));
    rows.extend(check_local(env));
    if print_rows(&rows, out) {
        EXIT_OK
    } else {
        EXIT_FAILED
    }
}

fn show_history(env: &Env, n: usize, out: &mut dyn Write, err: &mut dyn Write) -> u8 {
    let runs = match history_path(env)
        .and_then(|p| history::load(&p).map_err(|e| format!("{}: {e}", p.display())))
    {
        Ok(runs) => runs,
        Err(e) => {
            say(err, &format!("iris-probe: {e}"));
            return EXIT_USAGE;
        }
    };
    if runs.is_empty() {
        say(out, "no runs recorded yet");
        return EXIT_OK;
    }
    for run in runs.iter().skip(runs.len().saturating_sub(n)) {
        let passed = run.count(Status::Pass);
        let ran = passed + run.count(Status::Fail);
        let mut text = format!("{} {passed}/{ran} pass", history::iso_utc(run.at));
        let skipped = run.count(Status::Skipped);
        if skipped > 0 {
            text.push_str(&format!(", {skipped} skipped"));
        }
        if let Some(p) = scorecard::p50(run) {
            text.push_str(&format!(", p50 {p:.1} s"));
        }
        let failed: Vec<&str> = run
            .cases
            .iter()
            .filter(|c| c.status == Status::Fail)
            .map(|c| c.id.as_str())
            .collect();
        if !failed.is_empty() {
            text.push_str(&format!(", failed: {}", failed.join(" ")));
        }
        say(out, &text);
    }
    EXIT_OK
}

/// Run the command line `args` (without the program name) and return the exit status.
pub fn execute(args: &[String], env: &Env, out: &mut dyn Write, err: &mut dyn Write) -> u8 {
    match cli::parse(args) {
        Ok(Command::Help) => {
            let _ = write!(out, "{}", cli::HELP);
            EXIT_OK
        }
        Ok(Command::Version) => {
            say(out, &format!("iris-probe {}", env!("CARGO_PKG_VERSION")));
            EXIT_OK
        }
        Ok(Command::Check) => check(env, out),
        Ok(Command::History { n }) => show_history(env, n, out, err),
        Ok(Command::Run {
            suite,
            only,
            driver,
            post,
            dry_run,
        }) => run(env, (suite, only, driver, post, dry_run), out, err),
        Err(e) => {
            let _ = write!(err, "{}", cli::HELP);
            say(err, &format!("iris-probe: {e}"));
            EXIT_USAGE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use iris_core::scratch::Scratch;

    fn cases() -> Vec<Case> {
        suite::parse(
            "[[case]]\nid='a'\ndriver='matrix'\ntext='one'\nmust=['ok']\n\
             [[case]]\nid='b'\ndriver='voice'\ntext='two'\nlocal='time'\n\
             [[case]]\nid='c'\ndriver='matrix'\ntext='three'\n",
        )
        .unwrap()
    }

    fn reply_obs(text: &str) -> Observation {
        Observation {
            first_s: Some(2.0),
            messages: vec![eval::Message {
                t: 2.0,
                text: text.to_owned(),
            }],
            ..Observation::default()
        }
    }

    #[test]
    fn select_filters_by_id_and_driver_and_rejects_unknown_ids() {
        let all = cases();
        assert_eq!(
            select(all.clone(), &["a".to_owned()], None).unwrap().len(),
            1
        );
        assert_eq!(
            select(all.clone(), &[], Some(Driver::Matrix))
                .unwrap()
                .len(),
            2
        );
        assert!(select(all.clone(), &["zzz".to_owned()], None)
            .unwrap_err()
            .contains("no such case"));
        assert!(select(all, &["b".to_owned()], Some(Driver::Matrix))
            .unwrap_err()
            .contains("no case is left"));
    }

    #[test]
    fn run_cases_judges_each_case_and_prints_one_line_each() {
        let all = cases();
        let mut asked = Vec::new();
        let mut out = Vec::new();
        let results = run_cases(
            &all,
            &mut |case| {
                asked.push(case.id.clone());
                match case.id.as_str() {
                    "a" => Outcome::Ran(reply_obs("all ok")),
                    "b" => Outcome::Skipped("busy".to_owned()),
                    _ => Outcome::Broken("matrix: refused".to_owned()),
                }
            },
            &mut out,
        );
        assert_eq!(asked, ["a", "b", "c"]);
        let statuses: Vec<Status> = results.iter().map(|r| r.status).collect();
        assert_eq!(statuses, [Status::Pass, Status::Skipped, Status::Fail]);
        let text = String::from_utf8(out).unwrap();
        let lines: Vec<Value> = text
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(lines.len(), 3);
        assert_eq!(lines[0]["type"], "case");
        assert_eq!(lines[0]["reply"], "all ok");
        assert_eq!(lines[2]["reasons"][0], "matrix: refused");
    }

    #[test]
    fn a_failed_expectation_is_a_failed_result_with_the_reason() {
        let result = result_of(&cases()[0], Outcome::Ran(reply_obs("nope")));
        assert_eq!(result.status, Status::Fail);
        assert!(result.reasons[0].contains("ok"));
    }

    fn env_in(dir: &Scratch) -> Env {
        Env::from_pairs(
            [
                ("HOME", dir.path().to_str().unwrap()),
                ("IRIS_DATA_DIR", dir.join("data").to_str().unwrap()),
            ],
            Some(1),
        )
    }

    /// Run the command line `line` in `env`; (exit code, stdout, stderr).
    fn capture(line: &str, env: &Env) -> (u8, String, String) {
        let args: Vec<String> = line.split_whitespace().map(str::to_owned).collect();
        let mut out = Vec::new();
        let mut err = Vec::new();
        let code = execute(&args, env, &mut out, &mut err);
        let text = |bytes: Vec<u8>| String::from_utf8(bytes).unwrap();
        (code, text(out), text(err))
    }

    fn run_args(dir: &Scratch, line: &str) -> (u8, String, String) {
        capture(line, &env_in(dir))
    }

    #[test]
    fn a_dry_run_lists_the_cases_and_sends_nothing() {
        let dir = Scratch::new("probe-app").unwrap();
        let suite = dir.join("suite.toml");
        std::fs::write(&suite, "[[case]]\nid='a'\ndriver='matrix'\ntext='hello'\n").unwrap();
        let creds = dir.join("creds.json");
        std::fs::write(
            &creds,
            r#"{"homeserver":"http://127.0.0.1:1","user_id":"@p:example.org","access_token":"tok-secret","iris_user_id":"@i:example.org","room_id":"!r:example.org"}"#,
        )
        .unwrap();
        let env = Env::from_pairs(
            [
                ("HOME", dir.path().to_str().unwrap()),
                ("IRIS_DATA_DIR", dir.join("data").to_str().unwrap()),
                ("IRIS_PROBE_CONFIG", creds.to_str().unwrap()),
            ],
            Some(1),
        );
        let line = format!("run --dry-run --suite {}", suite.display());
        let run_it = |env: &Env| capture(&line, env);
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&creds, std::fs::Permissions::from_mode(0o644)).unwrap();
        let (code, _, err) = run_it(&env);
        assert_eq!((code, err.contains("0600")), (EXIT_USAGE, true), "{err}");
        std::fs::set_permissions(&creds, std::fs::Permissions::from_mode(0o600)).unwrap();
        let (code, out, err) = run_it(&env);
        assert_eq!(code, EXIT_OK, "{err}");
        assert!(out.contains("\"type\":\"dry-run\""), "{out}");
        assert!(out.contains("hello"));
        assert!(!out.contains("tok-secret") && !err.contains("tok-secret"));
        assert!(!dir.join("data").exists(), "a dry run records nothing");
    }

    #[test]
    fn check_reports_a_missing_credentials_file() {
        let dir = Scratch::new("probe-app").unwrap();
        let (code, out, _) = run_args(&dir, "check");
        assert_eq!(code, EXIT_USAGE);
        assert!(out.starts_with("FAIL config: cannot read"), "{out}");
    }

    #[test]
    fn usage_and_missing_files_exit_two() {
        let dir = Scratch::new("probe-app").unwrap();
        assert_eq!(
            run_args(&dir, "run --suite /nonexistent.toml").0,
            EXIT_USAGE
        );
        assert_eq!(run_args(&dir, "dance").0, EXIT_USAGE);
        assert_eq!(run_args(&dir, "--help").0, EXIT_OK);
        let (code, out, _) = run_args(&dir, "history");
        assert_eq!((code, out.trim()), (EXIT_OK, "no runs recorded yet"));
    }

    #[test]
    fn history_prints_the_last_runs() {
        let dir = Scratch::new("probe-app").unwrap();
        let path = dir.join("data/probe/history.jsonl");
        for (at, status) in [
            (1, Status::Pass),
            (86_400, Status::Fail),
            (172_800, Status::Pass),
        ] {
            let mut r = result_of(&cases()[0], Outcome::Ran(reply_obs("ok")));
            r.status = status;
            history::append(
                &path,
                &Run {
                    at,
                    version: "0.1.0".to_owned(),
                    cases: vec![r],
                },
            )
            .unwrap();
        }
        let (code, out, _) = run_args(&dir, "history -n 2");
        assert_eq!(code, EXIT_OK);
        let lines: Vec<&str> = out.lines().collect();
        assert_eq!(lines.len(), 2);
        assert!(
            lines[0].starts_with("1970-01-02T00:00:00Z 0/1 pass") && lines[0].contains("failed: a"),
            "{out}"
        );
    }
}
