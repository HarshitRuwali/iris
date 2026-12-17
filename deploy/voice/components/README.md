# Install components

`deploy/voice/install.sh --help` shows the engine's options; each part of the voice loop it can install is one drop-in
here, `<name>.sh`, sourced by the engine from the repository root. `install.sh --list` shows the
components and `install.sh --dry-run all` shows what a full install would run. A new drop-in
needs no edit to `install.sh`: `all` globs `components/*.sh`.

A drop-in declares data, and defines a function only for a step that is not a plain copy. Set
fields before the hooks; every field is optional except `summary`.

| Field | Meaning |
|---|---|
| `summary` | One line, shown by `--list` and the usage text. |
| `cargo=(pkg ...)` | Rust packages to build (`cargo build --release -p pkg`). One build covers all selected components. |
| `files=("MODE SRC DEST" ...)` | Copy `SRC` (repo-relative, or `@target/release/<bin>` for a built binary) to `DEST`, installed only when the content or mode differs. `DEST` starts with `bin/` (`~/.local/bin`), `data/` (`~/.local/share/iris`), `units/` (`~/.config/systemd/user`), `hermes/` (`$HERMES_HOME`, default `~/.hermes`) or `wireplumber/` (`~/.config/wireplumber/wireplumber.conf.d`). Parent directories are created as needed. |
| `dirs=("MODE DIR" ...)` | A directory (root-relative, like `data/memory`) created with, or changed to, this mode. |
| `gen=("MODE DEST FUNCTION" ...)` | A file whose text `FUNCTION` writes to stdout; installed through a temporary file only when it differs. |
| `restart=(unit ...)` | Services restarted by `--restart` when one of the component's files changed in this run. |
| `restart_if_active=(unit ...)` | Like `restart`, but only for a unit that is already running (a unit that is installed but not enabled, or stopped on purpose, is never started by an install). |
| `pre()` | Checks before anything is built or installed. Print warnings, or return non-zero to stop the run. |
| `post()` | Runs after the component's files; use `run` for a command so `--dry-run` prints it. |
| `next_steps()` | Text printed for the components selected in this run only. |

Available to the hooks: `bin_dir`, `data_dir`, `unit_dir`, `hermes_dir`, `target_dir`, `dry`, and
`run <command>` (prints the command in `--dry-run`, runs it otherwise).

Nothing here enables a unit. Timers are never restarted: restarting a persistent timer fires its
catch-up run.
