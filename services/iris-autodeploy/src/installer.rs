//! The installer's output (`deploy/voice/install.sh`), read for what the deployer acts on.
//!
//! Per component the installer prints `== <name>` and then one line per file. A real run prints
//! `installed  <dest>` for each file it copied (two spaces) and `unchanged  <dest>` for the
//! others. A `--dry-run` prints the command instead: `+ install -m <mode> <src> <dest>` or
//! `+ generate <dest> (<function>)`, and the restarts it would make as
//! `+ systemctl --user restart <unit>...`. The text after `Next steps:` is advice and is not read.

use std::path::Path;

/// One `== <name>` section.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Section {
    pub name: String,
    /// The destination of every file the run copied (or, in a dry run, would copy).
    pub installed: Vec<String>,
}

/// What an installer run printed.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Report {
    pub sections: Vec<Section>,
    /// The units of every `systemctl --user restart` line (a dry run only; a real run does not print them).
    pub restarts: Vec<String>,
}

/// The destination a `+ ...` dry-run line copies to, when it is a file copy.
fn planned_destination(line: &str) -> Option<String> {
    if let Some(rest) = line.strip_prefix("+ install -m ") {
        let mut words = rest.split_whitespace();
        let _mode = words.next()?;
        let _src = words.next()?;
        return words.next().map(str::to_owned);
    }
    let rest = line.strip_prefix("+ generate ")?;
    rest.split_whitespace().next().map(str::to_owned)
}

/// Read one line of a component section into `report`.
fn add_line(report: &mut Report, line: &str) {
    if let Some(rest) = line.strip_prefix("== ") {
        let name = rest.split_whitespace().next().unwrap_or("").to_owned();
        report.sections.push(Section {
            name,
            installed: Vec::new(),
        });
    } else if let Some(rest) = line.strip_prefix("+ systemctl --user restart ") {
        report
            .restarts
            .extend(rest.split_whitespace().map(str::to_owned));
    } else if let Some(section) = report.sections.last_mut() {
        let dest = line
            .strip_prefix("installed  ")
            .map(|d| d.trim().to_owned())
            .or_else(|| planned_destination(line));
        section.installed.extend(dest);
    }
}

/// Read the installer's output.
pub fn parse(output: &str) -> Report {
    let mut report = Report::default();
    for line in output.lines().take_while(|l| !l.starts_with("Next steps:")) {
        add_line(&mut report, line);
    }
    report
}

impl Report {
    /// The names of the components that copied at least one file.
    pub fn changed_components(&self) -> Vec<&str> {
        self.sections
            .iter()
            .filter(|s| !s.installed.is_empty())
            .map(|s| s.name.as_str())
            .collect()
    }

    /// Whether `hermes-plugins` or `hermes-skills` installed a file under `hermes_home`.
    /// Plugins and skills load when the gateway starts, so this is when it has to restart. The
    /// `iris-matrix-send` binary the `hermes-plugins` component also installs is outside
    /// `hermes_home` and is picked up by the next process that runs it.
    pub fn needs_gateway_restart(&self, hermes_home: &Path) -> bool {
        self.sections
            .iter()
            .filter(|s| s.name == "hermes-plugins" || s.name == "hermes-skills")
            .flat_map(|s| s.installed.iter())
            .any(|dest| Path::new(dest).starts_with(hermes_home))
    }

    /// Whether a restart line names a unit that starts with `prefix` (`iris-listen` matches
    /// `iris-listen.service`).
    pub fn restarts_unit(&self, prefix: &str) -> bool {
        self.restarts.iter().any(|u| u.starts_with(prefix))
    }
}

#[cfg(test)]
mod tests {
    use super::{parse, Report, Section};
    use std::path::Path;

    /// `install.sh --dry-run --restart all` as a real run printed it (home directory made generic).
    const DRY_RUN: &str = include_str!("../tests/fixtures/install-dry-run.txt");
    /// What a real run prints, from the `echo "installed  $dest"` lines of `install.sh`, with
    /// cargo's own output in front.
    const REAL_RUN: &str = include_str!("../tests/fixtures/install-real-run.txt");
    const HOME: &str = "/home/u/.hermes";

    #[test]
    fn a_dry_run_lists_sections_files_and_restarts() {
        let r = parse(DRY_RUN);
        let names: Vec<_> = r.sections.iter().map(|s| s.name.as_str()).collect();
        assert!(names.contains(&"hermes-plugins") && names.contains(&"tts"));
        assert_eq!(
            r.changed_components(),
            [
                "autodeploy",
                "corpus",
                "google",
                "hermes-plugins",
                "listen",
                "relay-shadow",
                "tts"
            ]
        );
        assert!(r.restarts_unit("iris-listen"));
        assert!(r.restarts_unit("iris-corpus"));
        assert!(!r.restarts_unit("hermes-gateway"));
    }

    #[test]
    fn a_dry_run_matrix_send_binary_does_not_need_a_gateway_restart() {
        assert!(!parse(DRY_RUN).needs_gateway_restart(Path::new(HOME)));
    }

    #[test]
    fn a_real_run_reads_the_installed_lines_and_not_cargos_output() {
        let r = parse(REAL_RUN);
        assert_eq!(
            r.changed_components(),
            ["hermes-plugins", "hermes-skills", "learn"]
        );
        assert!(r.needs_gateway_restart(Path::new(HOME)));
        assert!(r.restarts.is_empty());
        let skills = r
            .sections
            .iter()
            .find(|s| s.name == "hermes-skills")
            .unwrap();
        assert_eq!(
            skills.installed,
            ["/home/u/.hermes/skills/iris-lamp/SKILL.md"]
        );
    }

    #[test]
    fn a_plugin_file_installed_means_a_restart_and_unchanged_does_not() {
        let plugin = "== hermes-plugins\ninstalled  /home/u/.hermes/plugins/x/__init__.py\n";
        assert!(parse(plugin).needs_gateway_restart(Path::new(HOME)));
        let same = "== hermes-plugins\nunchanged  /home/u/.hermes/plugins/x/__init__.py\n";
        assert!(!parse(same).needs_gateway_restart(Path::new(HOME)));
    }

    #[test]
    fn a_skill_alone_is_enough_for_a_restart() {
        let skill = "== hermes-skills\ninstalled  /home/u/.hermes/skills/x/SKILL.md\n";
        assert!(parse(skill).needs_gateway_restart(Path::new(HOME)));
    }

    #[test]
    fn only_the_two_hermes_components_count() {
        let other = "== learn\ninstalled  /home/u/.hermes/anything\n";
        assert!(!parse(other).needs_gateway_restart(Path::new(HOME)));
    }

    #[test]
    fn text_after_next_steps_is_advice() {
        let out = "== learn\nunchanged  /x\n\nNext steps:\n\n[learn]\ninstalled  /home/u/.hermes/skills/a\n";
        assert_eq!(
            parse(out),
            Report {
                sections: vec![Section {
                    name: "learn".into(),
                    installed: vec![]
                }],
                restarts: vec![],
            }
        );
    }
}
