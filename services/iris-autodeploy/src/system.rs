//! The real host: git, gh, the installer, systemctl, the spool and the Matrix client.

use crate::ci;
use crate::gitinfo::{self, LOG_FORMAT};
use crate::host::{Host, Run, Smoke, Tree};
use iris_core::paths::{self, Env};
use iris_matrix::{Client, Target};
use iris_spool::control::present;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The most of an installer's output that is kept (its end), in bytes.
const OUTPUT_CAP: usize = 256 * 1024;
/// The units the deployer waits for after a restart.
const LISTEN_UNIT: &str = "iris-listen.service";
const GATEWAY_UNIT: &str = "hermes-gateway.service";
/// How long the Matrix post may take.
const POST_TIMEOUT: Duration = Duration::from_secs(30);

pub struct System {
    checkout: PathBuf,
    rollback_tree: PathBuf,
    spool: PathBuf,
    local_bin: PathBuf,
    /// The smoke suite, when `IRIS_AUTODEPLOY_SMOKE_SUITE` names one (relative to the checkout).
    suite: Option<PathBuf>,
    target: String,
    env: Env,
}

/// The workflow whose job names are the checks a commit must pass.
const CI_WORKFLOW: &str = ".github/workflows/ci.yml";

impl System {
    /// The host for the checkout named by `IRIS_DEPLOY_CHECKOUT`.
    pub fn from_env(env: Env) -> Result<System, String> {
        let checkout = env.get("IRIS_DEPLOY_CHECKOUT").map(PathBuf::from).ok_or(
            "IRIS_DEPLOY_CHECKOUT is not set: put the path of the deploy checkout in ~/.config/iris/env",
        )?;
        let data = paths::data_dir(&env).map_err(|e| e.to_string())?;
        let spool = env
            .get("SPOOL_DIR")
            .map_or_else(|| data.join("voice-spool"), PathBuf::from);
        let local_bin = paths::local_bin(&env).map_err(|e| e.to_string())?;
        let suite = env
            .get("IRIS_AUTODEPLOY_SMOKE_SUITE")
            .map(|path| checkout.join(path));
        let target = env
            .get("IRIS_AUTODEPLOY_MATRIX_TARGET")
            .and_then(|t| t.to_str())
            .unwrap_or("matrix")
            .to_owned();
        Ok(System {
            rollback_tree: data.join("autodeploy").join("rollback-tree"),
            checkout,
            spool,
            local_bin,
            suite,
            target,
            env,
        })
    }

    fn tree_path(&self, tree: Tree) -> &Path {
        match tree {
            Tree::Checkout => &self.checkout,
            Tree::Rollback => &self.rollback_tree,
        }
    }

    /// `git -C dir args`: its standard output, or the first line of its error.
    fn git_in(dir: &Path, args: &[&str]) -> Result<String, String> {
        let out = Command::new("git")
            .arg("-C")
            .arg(dir)
            .args(args)
            .env("GIT_TERMINAL_PROMPT", "0")
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("cannot run git: {e}"))?;
        if out.status.success() {
            return Ok(String::from_utf8_lossy(&out.stdout).into_owned());
        }
        let err = String::from_utf8_lossy(&out.stderr);
        let first = err.lines().next().unwrap_or("git failed");
        Err(format!(
            "git {}: {first}",
            args.first().copied().unwrap_or("")
        ))
    }

    fn git(&self, args: &[&str]) -> Result<String, String> {
        System::git_in(&self.checkout, args)
    }

    /// Run `program` in `dir` with standard output and error merged in one stream, so the order
    /// of the lines is the order they were written.
    fn run_merged(program: &Path, args: &[&str], dir: &Path, env: &[(&str, &Path)]) -> Run {
        let spawn = || -> std::io::Result<(std::process::Child, std::io::PipeReader)> {
            let (reader, writer) = std::io::pipe()?;
            let mut cmd = Command::new(program);
            cmd.args(args)
                .current_dir(dir)
                .stdin(Stdio::null())
                .stdout(writer.try_clone()?)
                .stderr(writer);
            for (key, value) in env {
                cmd.env(key, value);
            }
            let child = cmd.spawn()?;
            Ok((child, reader))
        };
        let (mut child, mut reader) = match spawn() {
            Ok(pair) => pair,
            Err(e) => {
                return Run {
                    ok: false,
                    output: format!("cannot run {}: {e}", program.display()),
                }
            }
        };
        let mut bytes = Vec::new();
        let _ = reader.read_to_end(&mut bytes);
        let ok = child.wait().is_ok_and(|status| status.success());
        let start = bytes.len().saturating_sub(OUTPUT_CAP);
        let output = String::from_utf8_lossy(bytes.get(start..).unwrap_or_default()).into_owned();
        Run { ok, output }
    }

    /// One property of a user unit, as `systemctl --user show -p <prop> --value` prints it.
    fn systemctl_value(unit: &str, prop: &str) -> Option<String> {
        let out = Command::new("systemctl")
            .args(["--user", "show", "-p", prop, "--value", unit])
            .stdin(Stdio::null())
            .output()
            .ok()?;
        let value = String::from_utf8_lossy(&out.stdout).trim().to_owned();
        (out.status.success() && !value.is_empty()).then_some(value)
    }

    fn owner_repo(&self) -> Result<(String, String), String> {
        let url = self.git(&["remote", "get-url", "origin"])?;
        gitinfo::parse_remote(&url)
            .ok_or_else(|| "cannot read owner and repository from the origin URL".to_owned())
    }
}

impl Host for System {
    fn now(&self) -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_or(0, |d| d.as_secs())
    }

    fn sleep(&self, secs: u64) {
        std::thread::sleep(Duration::from_secs(secs));
    }

    fn checkout_problem(&self) -> Result<Option<String>, String> {
        let Ok(status) = self.git(&["status", "--porcelain"]) else {
            return Ok(Some(
                "IRIS_DEPLOY_CHECKOUT is not a usable git checkout".to_owned(),
            ));
        };
        if !status.trim().is_empty() {
            return Ok(Some(
                "the deploy checkout has uncommitted changes".to_owned(),
            ));
        }
        let branch = self.git(&["rev-parse", "--abbrev-ref", "HEAD"])?;
        let branch = branch.trim();
        if branch != "master" {
            return Ok(Some(format!(
                "the deploy checkout is on {branch}, not master"
            )));
        }
        Ok(None)
    }

    fn fetch(&self) -> Result<(), String> {
        self.git(&["fetch", "--quiet", "origin", "master"])
            .map(|_| ())
    }

    fn origin_head(&self) -> Result<String, String> {
        let sha = self.git(&["rev-parse", "--verify", "origin/master"])?;
        Ok(sha.trim().to_owned())
    }

    fn fetch_check_runs(&self, sha: &str) -> Result<String, String> {
        let (owner, repo) = self.owner_repo()?;
        let endpoint = format!("repos/{owner}/{repo}/commits/{sha}/check-runs");
        let out = Command::new("gh")
            .args(["api", "--method", "GET", &endpoint, "-F", "per_page=100"])
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("cannot run gh: {e}"))?;
        if out.status.success() {
            return Ok(String::from_utf8_lossy(&out.stdout).into_owned());
        }
        let err = String::from_utf8_lossy(&out.stderr);
        Err(format!(
            "gh api failed: {}",
            err.lines().next().unwrap_or("no message")
        ))
    }

    fn is_idle(&self) -> bool {
        !present(&self.spool.join(".pending")) && !present(&self.spool.join(".speaking"))
    }

    fn merged_prs(&self, prev: Option<&str>, new: &str) -> Vec<String> {
        let range = prev.map(|p| format!("{p}..{new}"));
        let ranged = range
            .as_deref()
            .and_then(|r| self.git(&["log", "--first-parent", LOG_FORMAT, r]).ok());
        let log = ranged.or_else(|| {
            self.git(&["log", "--first-parent", "-n", "1", LOG_FORMAT, new])
                .ok()
        });
        gitinfo::pr_titles(&log.unwrap_or_default())
    }

    fn required_checks(&self, sha: &str) -> Result<Vec<String>, String> {
        if let Some(list) = self
            .env
            .get("IRIS_AUTODEPLOY_REQUIRED_CHECKS")
            .and_then(|v| v.to_str())
        {
            let names: Vec<String> = list
                .split(',')
                .map(|n| n.trim().to_owned())
                .filter(|n| !n.is_empty())
                .collect();
            if !names.is_empty() {
                return Ok(names);
            }
        }
        let text = self.git(&["show", &format!("{sha}:{CI_WORKFLOW}")])?;
        let names = ci::workflow_job_names(&text);
        if names.is_empty() {
            return Err(format!("{CI_WORKFLOW} names no job"));
        }
        Ok(names)
    }

    fn fast_forward(&self, sha: &str) -> Result<(), String> {
        self.git(&["merge", "--ff-only", "--quiet", sha])
            .map(|_| ())
    }

    fn prepare_rollback(&self, sha: &str) -> Result<(), String> {
        let tree = &self.rollback_tree;
        if tree.join(".git").exists() {
            System::git_in(tree, &["checkout", "--quiet", "--force", "--detach", sha])?;
            System::git_in(tree, &["clean", "--quiet", "-fd"])?;
            return Ok(());
        }
        if let Some(dir) = tree.parent() {
            std::fs::create_dir_all(dir)
                .map_err(|e| format!("cannot create {}: {e}", dir.display()))?;
        }
        let path = tree.to_string_lossy();
        self.git(&["worktree", "add", "--force", "--detach", &path, sha])
            .map(|_| ())
    }

    fn run_installer(&self, tree: Tree, args: &[&str]) -> Run {
        let dir = self.tree_path(tree);
        let script = dir.join("deploy/voice/install.sh");
        // Both trees build into the checkout's target directory, so a rollback reuses its build
        // cache instead of compiling everything again.
        let target = self.checkout.join("target");
        let mut env: Vec<(&str, &Path)> = Vec::new();
        if self.env.get("CARGO_TARGET_DIR").is_none() {
            env.push(("CARGO_TARGET_DIR", target.as_path()));
        }
        System::run_merged(&script, args, dir, &env)
    }

    fn listener_ready(&self) -> bool {
        if !self.unit_active(LISTEN_UNIT) {
            return false;
        }
        let Some(id) = System::systemctl_value(LISTEN_UNIT, "InvocationID") else {
            return false;
        };
        let out = Command::new("journalctl")
            .args(["--user", "--no-pager", "-o", "cat", "-g", "^READY"])
            .arg(format!("_SYSTEMD_INVOCATION_ID={id}"))
            .stdin(Stdio::null())
            .output();
        out.is_ok_and(|o| {
            String::from_utf8_lossy(&o.stdout)
                .lines()
                .any(|l| l.starts_with("READY"))
        })
    }

    fn unit_active(&self, unit: &str) -> bool {
        Command::new("systemctl")
            .args(["--user", "is-active", "--quiet", unit])
            .stdin(Stdio::null())
            .status()
            .is_ok_and(|s| s.success())
    }

    fn gateway_pid(&self) -> Option<u32> {
        if !self.unit_active(GATEWAY_UNIT) {
            return None;
        }
        System::systemctl_value(GATEWAY_UNIT, "MainPID")?
            .parse()
            .ok()
            .filter(|pid| *pid != 0)
    }

    fn restart_gateway(&self) -> Result<(), String> {
        // `reload` is the unit's ExecReload (SIGUSR1): Hermes stops taking new work, waits for
        // in-flight chat, cron and API turns, then exits for systemd to start it again. A plain
        // `restart` (SIGTERM) cuts a running Matrix turn off mid-way.
        let out = Command::new("systemctl")
            .args(["--user", "reload", "hermes-gateway"])
            .stdin(Stdio::null())
            .output()
            .map_err(|e| format!("cannot run systemctl: {e}"))?;
        if out.status.success() {
            Ok(())
        } else {
            let err = String::from_utf8_lossy(&out.stderr);
            Err(err.lines().next().unwrap_or("systemctl failed").to_owned())
        }
    }

    fn deploy_check(&self) -> Run {
        let bin = self.local_bin.join("iris-deploy-check");
        System::run_merged(&bin, &["--quiet"], &self.checkout, &[])
    }

    fn smoke(&self) -> Smoke {
        let bin = self.local_bin.join("iris-probe");
        let Some(suite) = self.suite.as_ref().filter(|s| s.is_file()) else {
            return Smoke::Skipped;
        };
        if !bin.is_file() {
            return Smoke::Skipped;
        }
        let suite = suite.to_string_lossy();
        let run = System::run_merged(&bin, &["run", "--suite", &suite], &self.checkout, &[]);
        Smoke::Ran {
            ok: run.ok,
            summary: probe_summary(&run.output, run.ok),
        }
    }

    fn post(&self, text: &str) -> Result<(), String> {
        let target = Target::parse(&self.target).map_err(|e| e.to_string())?;
        let client = Client::from_env(&self.env).map_err(|e| e.to_string())?;
        client
            .send(&target, text, true, POST_TIMEOUT)
            .map(|_delivery| ()) // sent, or queued by the gateway for a retry: both are accepted
            .map_err(|e| e.to_string())
    }
}

/// The count a probe run printed (`3/3`, from the last line that has `<n>/<m>` in it), or
/// `pass` or `fail` when it printed none.
pub fn probe_summary(output: &str, ok: bool) -> String {
    for line in output.lines().rev() {
        for word in line.split(|c: char| c.is_whitespace() || c == ',' || c == '(' || c == ')') {
            if let Some((a, b)) = word.split_once('/') {
                let digits = |s: &str| !s.is_empty() && s.chars().all(|c| c.is_ascii_digit());
                if digits(a) && digits(b) {
                    return word.to_owned();
                }
            }
        }
    }
    if ok { "pass" } else { "fail" }.to_owned()
}

#[cfg(test)]
mod tests {
    use super::probe_summary;

    #[test]
    fn the_last_count_on_the_output_is_the_summary() {
        assert_eq!(probe_summary("case a ok\n3/3 passed\n", true), "3/3");
        assert_eq!(probe_summary("2/3 passed (1 failed)\n", false), "2/3");
        assert_eq!(probe_summary("wrote /tmp/x/y\nsmoke: 3/3\n", true), "3/3");
    }

    #[test]
    fn no_count_falls_back_to_the_exit_status() {
        assert_eq!(probe_summary("done\n", true), "pass");
        assert_eq!(probe_summary("boom\n", false), "fail");
        assert_eq!(probe_summary("/path/with/slashes a/b\n", true), "pass");
    }
}
