//! Running the compiled `iris-google` against fake servers, in a cleared environment with a
//! temporary credential directory. Nothing here reads the real home directory.

#![allow(dead_code)]

use iris_core::scratch::Scratch;
use iris_google_access::scope::TokenKind;
use iris_google_access::testkit::{seed_account, Fixture, McpFake, McpOptions, ToolReply};
use serde_json::Value;
use std::io::Write;
use std::path::Path;
use std::process::{Child, Command, Stdio};

/// What a run printed and returned.
pub struct Run {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

impl Run {
    /// The JSON lines of stdout.
    pub fn records(&self) -> Vec<Value> {
        self.stdout
            .lines()
            .map(|line| serde_json::from_str(line).unwrap_or_else(|e| panic!("{line}: {e}")))
            .collect()
    }

    /// The records of one type.
    pub fn of(&self, kind: &str) -> Vec<Value> {
        self.records()
            .into_iter()
            .filter(|r| r["type"] == kind)
            .collect()
    }
}

/// The base environment: a temp home, the credential directory, and the endpoint overrides.
pub fn command(root: &Path, extra: &[(&str, String)]) -> Command {
    let mut command = Command::new(env!("CARGO_BIN_EXE_iris-google"));
    command
        .env_clear()
        .env("HOME", root)
        .env("IRIS_GOOGLE_DIR", root.join("google"))
        // no system zone unless a test builds one with `machine_zone`: never this machine's own
        .env("IRIS_GOOGLE_LOCALTIME", root.join("no-localtime"))
        .env("IRIS_GOOGLE_ZONEINFO", root.join("zoneinfo"));
    for (name, value) in extra {
        command.env(name, value);
    }
    command
}

/// Start `iris-google args` with all three streams piped.
pub fn spawn(root: &Path, extra: &[(&str, String)], args: &[&str]) -> Child {
    command(root, extra)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("the binary starts")
}

/// Run `iris-google args` with `stdin`.
pub fn run(root: &Path, extra: &[(&str, String)], args: &[&str], stdin: &str) -> Run {
    let mut child = spawn(root, extra, args);
    if let Some(mut pipe) = child.stdin.take() {
        let _ = pipe.write_all(stdin.as_bytes());
    }
    let output = child.wait_with_output().expect("the binary finishes");
    Run {
        code: output.status.code().unwrap_or(-1),
        stdout: String::from_utf8_lossy(&output.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&output.stderr).into_owned(),
    }
}

/// A scratch directory holding a signed-in account `personal` with the given tokens.
pub fn account(kinds: &[TokenKind]) -> Scratch {
    let scratch = Scratch::new("iris-google-cli").expect("a scratch directory");
    seed_account(&scratch.join("google"), "personal", kinds).expect("a seeded account");
    scratch
}

/// A loopback address nothing listens on: the Tasks endpoint of a test that does not give one,
/// so that no test ever reaches Google.
const NO_TASKS_SERVER: &str = "http://127.0.0.1:9/mcp/v1self";

/// The environment overrides that point the program at these fakes. The Tasks endpoint is a
/// closed port until [`with_tasks`] sets it.
pub fn endpoints(
    gmail: Option<&McpFake>,
    calendar: Option<&McpFake>,
) -> Vec<(&'static str, String)> {
    let mut env = vec![("IRIS_GOOGLE_TASKS_URL", NO_TASKS_SERVER.to_owned())];
    if let Some(fake) = gmail {
        env.push(("IRIS_GOOGLE_GMAIL_URL", fake.url()));
    }
    if let Some(fake) = calendar {
        env.push(("IRIS_GOOGLE_CALENDAR_URL", fake.url()));
    }
    env
}

/// `env` with the Tasks endpoint pointed at `tasks`.
pub fn with_tasks(
    mut env: Vec<(&'static str, String)>,
    tasks: &McpFake,
) -> Vec<(&'static str, String)> {
    env.retain(|(name, _)| *name != "IRIS_GOOGLE_TASKS_URL");
    env.push(("IRIS_GOOGLE_TASKS_URL", tasks.url()));
    env
}

/// A fake that answers every tool with `reply`.
pub fn fake(fixture: Fixture, reply: ToolReply) -> McpFake {
    McpFake::start(McpOptions::new(fixture), move |_, _| reply.clone()).expect("a fake server")
}

/// A fake whose answers come from `answer(tool, arguments)`.
pub fn fake_answering(
    fixture: Fixture,
    answer: impl FnMut(&str, &Value) -> ToolReply + Send + 'static,
) -> McpFake {
    McpFake::start(McpOptions::new(fixture), answer).expect("a fake server")
}

/// Text that must not appear anywhere in a run's output: the fake credentials of the seeded
/// account.
pub const SECRETS: [&str; 5] = [
    "fake-read-access",
    "fake-read-refresh",
    "fake-write-access",
    "fake-write-refresh",
    "fake-client-secret-value",
];

/// Assert that none of the fake credentials is in `run`'s output.
pub fn assert_no_secrets(run: &Run) {
    for secret in SECRETS {
        assert!(
            !run.stdout.contains(secret),
            "{secret} on stdout: {}",
            run.stdout
        );
        assert!(
            !run.stderr.contains(secret),
            "{secret} on stderr: {}",
            run.stderr
        );
    }
}

/// A machine whose zone is `Asia/Kolkata` (a fixed +05:30 zone file) under `root`, as the
/// environment overrides that point the command at it.
pub fn machine_zone(root: &Path) -> Vec<(&'static str, String)> {
    let file = root.join("zoneinfo/Asia/Kolkata");
    std::fs::create_dir_all(file.parent().unwrap()).unwrap();
    std::fs::write(
        &file,
        iris_google_access::testkit::tzif(&[(0, 0)], &[19_800], "IST-5:30"),
    )
    .unwrap();
    let link = root.join("localtime");
    let _ = std::fs::remove_file(&link);
    std::os::unix::fs::symlink("/usr/share/zoneinfo/Asia/Kolkata", &link).unwrap();
    vec![("IRIS_GOOGLE_LOCALTIME", link.display().to_string())]
}
