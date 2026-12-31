# tests/

Checks over the repository itself, and the runner CI uses for every test in the repo.

## Running tests

    tests/run-tests.sh shell      # every tests/*-test.sh
    tests/run-tests.sh python     # every Python test in the repo
    tests/run-tests.sh python --list
    tests/run-tests.sh python -j 8   # 8 tests at a time

The tests run in parallel, as many as the machine has cores up to 6; `-j N` (or `--jobs N`, or
`IRIS_TEST_JOBS=N`, with the option winning) sets the number and `-j 1` runs them one after the
other. Each test's output is kept and shown whole when it ends, and the result lines come in the
order of `--list` whatever the order the tests end in, so the report reads the same at any N.
That makes one rule for a test: it uses its own temporary directory and no fixed port, because
other tests run beside it.

CI runs exactly these two commands (`.github/workflows/ci.yml`), so a new test needs no
workflow change, only the right name:

- a shell test is `tests/<name>-test.sh`. It `cd`s to the repo root itself and exits 0
  on a pass.
- a Python test is `test_<name>.py` next to the code it tests (or in that component's
  `tests/` folder), or `tests/<name>-test.py` for a repo-level check. It runs as
  `python3 -I <file>` and exits 0 on a pass.
- a component whose `tests/` folder holds an `__init__.py` is a unittest package and runs as
  `python3 -m unittest discover -s tests -t .` from that directory.

Each test runs from anywhere and can be run alone the same way, for example
`bash tests/layout-test.sh` or `python3 -I tools/voice-eval/test_score.py`.

A test that cannot run in CI (it needs hardware, a model or a live host) is listed in
`tests/not-in-ci.txt` with the reason. `tests/release-config-test.sh` fails when a file
named like a test is neither found by the runner, run by its own workflow step, nor
listed there. `duplicate-code-test.sh` has its own CI step because it needs Node.

The sections below describe the repo-level checks. A component's own tests are
described next to the component.

## docs-consistency-test.sh

Docs must not drift from the repo. It checks every tracked `README.md` and every
file under `docs/`:

- Every backticked repo-relative path that starts with a tracked top-level
  directory must exist.
- Every relative Markdown link must resolve to an existing file.
- Every `.sh` named in a doc under `tests/` or `deploy/` must be executable.
- A doc that shows the installer command line names components that exist, or `all`, `--list` or
  `--check`; the old bare call (which installed everything) is flagged.

It also compares the voice loop doc, the plan of `deploy/voice/install.sh --dry-run all`, the units and the sources
of `services/iris-listen` and `services/iris-voice-relay`, and the
`hermes-autoupdate` README, units and script. Every folder under `services/`
must be deployed as a systemd unit or installed as a command by a drop-in, and
every `--flag` a doc shows with an installed command (`iris-matrix-send`) must be
one the command's parser defines (the option table in `src/cli.rs` for a Rust command).

Prints `MISSING ...`, `BROKEN link ...` or a sentence naming the drift, and exits
non-zero if any is found.

## bug-properties/ and bug-properties-test.sh

`bug-properties/` holds the ledgers of every bug fixed in this repository and what keeps it
fixed: `rust.tsv` (the Rust code), `relay.tsv` (the Python voice relay) and `other.tsv` (the
rest of the Python and the shell scripts). One row per fixed defect, tab separated; a commit that
fixed several defects has several rows. The columns are `commit` (12 characters), `subject`,
`status` (`property`: a test over generated input covers the rule the bug broke; `example`: an
example test does and a property is not meaningful; `none`: nothing does, the note says why),
`test` (`<path>::<test name>`, empty or `-` for `none`), `mutation` (`fails` when the test failed
with the bug put back, `not run` otherwise) and `note`. A property counts only when it failed
under its bug: the mutation is a scratch edit of the shipped code, never committed.

`bug-properties-test.sh` checks the ledgers against git and the sources: each commit exists with
the subject the row gives, the words of `status` and `mutation` are the allowed ones, the named
test is written in the named file, and every non-merge commit whose subject starts with `fix`
and that is reachable from the commit in `bug-properties/covered-through` has a row. A fix made
after that commit is not refused for lacking a row; add its row and move `covered-through`
forward to keep the ledgers complete. The check needs the full history, so CI's `repo checks`
job checks out with `fetch-depth: 0`.

A row whose `subject` is `(withheld)` is not compared with git's subject; its commit must still
exist. A copy of the repository that starts from a snapshot does not hold the commits the
ledgers name: it carries the file `bug-properties/history-elsewhere`, and while the commit in
`covered-through` is absent there, the rows are checked against the sources only (the allowed
words, the notes and that each named test is written). Without that file a missing commit fails
as before.

The Rust properties are `proptest` tests next to the code they test: a `property_tests` or
`properties` module in the file, or `libs/iris-intents/src/properties.rs`. A property that finds
a counterexample the code still has is `#[ignore = "counterexample: ..."]` and its failing input
is kept in the crate's `proptest-regressions/` folder. The Python ones are described under
[Property tests](#property-tests) below.

## site-details-test.py

Fails when a tracked file names a particular owner's machines, accounts or organisation
(found by the runner like any `tests/*-test.py`; standard library only). It reads every
tracked text file for shapes (a tailnet address outside `100.64.0.0/24`, a tailnet name that
is not a placeholder, a hardware address outside the placeholder ranges, an Apple team id other than the
placeholder, a bundle id outside `com.example` and Apple's own, a home directory of
a real-looking account, a Matrix id or a mail address on a domain that is not reserved for
examples) and for words: each word and hyphenated compound is hashed and compared with a
list of hashes of names that were once written into the repo, so the check does not hold the
names. `SITE_DETAILS_ROOT=<dir>` reads every file under another directory instead, which is
how it was seen failing: one planted value of each shape and one listed name each fail, a
file of placeholders passes, and an empty directory fails. Where a site value belongs is
[docs/site-settings.md](../docs/site-settings.md).

The two shapes that start with a run of one character class (the tailnet name and the mail
address) only start a match where such a run starts, so a long token is read in linear time
instead of quadratic. `site-details-prop-test.py` checks over generated lines that this finds
the same matches as plain `finditer`, and that a 70,000 letter token takes under a second.

## workflow-safety-test.sh

Keeps the workflows safe for a public repository: every file under `.github/workflows/` sets
top-level `permissions:`, is not triggered by `pull_request_target`, names every action by a
full commit SHA, pins every container image it runs by digest, and every `actions/checkout` sets
`persist-credentials: false`. Every job
runs on exactly the GitHub-hosted label `ubuntu-24.04` (a self-hosted label fails). `WORKFLOW_DIR` points it at another folder, which is how it is
tested against a mutated copy. See [docs/publishing.md](../docs/publishing.md).

## ci-scripts-test.sh

The helper scripts of the CI workflow (`.github/scripts/`), against a scratch git history and
cache folder: which jobs a change runs (`changed-paths.sh`), and that the sherpa-onnx library is
fetched once and reused (`fetch-sherpa.sh`, from a local archive).

## setup-skills-test.sh

The skills under `skills/` stay whole and in step with the code: every folder has a
`SKILL.md` whose front matter names the folder and has a description; every setup skill has the
sections an agent relies on and points at the ground rules; every setup skill named exists and
the entry skill names every part (the development skills, listed in `DEV_SKILLS` in the test,
are exempt from these sections, the ground rules and the entry skill's list, and from nothing
else); every installer component a skill
names is one the installer has; every unit named is one this repo ships or a known unit of another program;
every `IRIS_` setting named is one the code or the docs outside `skills/` know; every repo
path in backticks exists; `.claude/skills` is a link to `skills/`. `SETUP_SKILLS_DIR=<dir>`
reads another copy of the skills, which is how it was seen failing.

## fetch-models-test.sh

Runs `deploy/voice/fetch-models.sh` against a fake `curl` and a model table of its own, with
no network: a model is downloaded, checked and installed; one that is there is left alone; a
download that does not match its sha256 installs nothing and leaves no file behind;
`--dry-run` downloads nothing; `voice` leaves the extra models out; an unknown name is a usage
error. Then the real table, `deploy/voice/models.tsv`: its checksums are the ones the installer
prints, and it has a row for every model the units name.

## claude-runs-relay-contract-test.py

The contract between the voice relay and `services/iris-claude-runs`, driven by the relay's own
client code against the real server with a fake SDK under it (no network, no model). It also
checks that `IRIS_AGENT` is the whole switch between the two backends. Needs PyYAML, so the
generic `python` job does not run it (it is in `tests/not-in-ci.txt`): the `claude-runs` job
runs it, with the service's own tests, from hash-pinned requirements; see
[the service's README](../services/iris-claude-runs/README.md#tests).

## install-test.sh

Runs `deploy/voice/install.sh all` (and single components) against stub commands (a fake `systemctl` that records its calls and
answers `is-active` from a list, a fake `cargo` that writes fake binaries) in a temporary home,
from a throwaway git repository holding a copy of this tree. It checks that no argument lists the
components and exits 2, `--list`, an unknown component, that one component installs only its own
files and builds only its own packages, that a second run copies and restarts nothing, that a
changed file restarts only its component's services (a new `iris-corpus` binary restarts
`iris-corpus` and `iris-voiceprint`, only while they run), the record in `deployed.json`, the
branch and dirty-tree guard, `--check`, `HERMES_HOME`, the plugin folders, a bad drop-in, a new
drop-in found by `all`, and that `--dry-run` writes and runs nothing. Prints `FAIL <check>` per
problem and `install ok` when there is none.

## run-tests-test.sh

Runs `tests/run-tests.sh` from a copy in a throwaway tree of small tests that pass, fail or wait
for each other. It checks that the result lines and a failure's output come in the order of the
tests at `-j 1` and at `-j 4` (the first test is the slowest), so the report is the same text
at both, the exit codes (0, 1 for a failure or no tests, 2 for a usage error), `--list`
and `--help`, that a listed `tests/not-in-ci.txt` entry is skipped, and the job count: `-j N`,
`--jobs N`, `--jobs=N` and `-jN`, then `IRIS_TEST_JOBS`, then the default. That tests really run
at the same time is shown by tests that each wait for the other's marker file, so they can only
pass together and never wait a fixed time. Prints `FAIL <check>` per problem and
`run-tests-test: ok` when there is none.

## layout-test.sh

Keeps the folder layout and the dependency direction described in the README.
Needs Python 3.11 or later (standard library only). It checks that the README
Layout block lists every top-level folder and every folder under `services/`
and `libs/`, that the Cargo workspace members are exactly the crates
under `services/` and `libs/`, that path dependencies point only into `libs/`,
and that code under `services/` and `libs/` does not reach into
`deploy/`, `.github/` or the repo root, and that `deploy/` files do not read
`tests/` or `.github/`. Prints `FAIL <check>: <message>` for each problem and
`layout ok` when there is none.

## duplicate-code-test.sh

Shared-code rule: fails when `jscpd` finds duplicated Rust code under
`services/` and `libs/` (thresholds in `.jscpd.json`). It re-runs itself in
`node:lts-slim` when `npx` is not installed.

## mic-unmute-test.sh

Fails when an uncommented line of an `iris-listen` unit under `deploy/` names
`MIC_UNMUTE_CMD`. The listener's one shell command is that variable, so a unit that never
sets it never unmutes a microphone muted on purpose (see `docs/invariants.md`). Prints the
offending line and `FAIL`, or `ok`.

## mic-units-test.py

Every unit under `deploy/` that pipes `pw-record` into a program must fail when that program
dies: `IgnoreSIGPIPE=no`, `set -o pipefail` and a `Restart=` setting. Without the first,
`pw-record` outlives its reader and the unit stays "active" while nothing listens.

## soloist-update-test.sh

Runs `deploy/voice/soloist/soloist-update.sh` against stub commands (a fake CDN
tarball, a fake `soloist` that answers `--version` and `ctl now`, a fake
`systemctl` that records its calls) in a temporary home. It checks that a new
build is installed, that the service is restarted only when no track is playing,
that a deferred restart is done by a later run once playback has stopped, and
that `--dry-run` installs and restarts nothing. Prints `FAIL <check>` per
problem and `soloist-update ok` when there is none.

## soloist-watchdog-test.sh

Runs `deploy/voice/soloist/soloist-watchdog.sh` against stub commands (a fake
`soloist` whose `ctl status` answers, fails, hangs or reports a logout, and a fake
`systemctl` that records its calls) in a temporary home. It checks that one failed
check does not restart, that two in a row do, that a hang counts as a failure, that a
healthy check clears the count, that nothing is checked while the service is inactive
or just started, and that `--dry-run` restarts nothing. Prints `FAIL <check>` per
problem and `soloist-watchdog ok` when there is none.

## relay-start-test.sh

Runs `deploy/voice/iris-relay-start.sh` with fake relays and a fake `iris-matrix-send` in a
temporary home, inside a loop that does what systemd does with the unit. It checks that a crash loop
of the Rust relay ends at the Python relay with one journal line and one notice, that it never goes
back by itself, even when the Python relay fails too, that a stop by hand and failures far apart do
not count, that `--reset` tries again, that the Python relay runs when the count of
failures cannot be kept or read (no state folder, a full disk), and that the script starts the Python relay with the command
of its own unit. Prints `FAIL <check>` per problem and `relay-start-test: ok` when there is none.

## soloist-unit-test.sh

Reads `deploy/voice/soloist/soloist.service`: the unit waits for a name to resolve before
Soloist starts (at boot the network comes up after the user manager), the wait is a counted loop,
and `TimeoutStartSec` is longer than the whole wait. Prints one `ok:` line or `FAIL: <reason>`.

## hermes-t3-login-test.sh

Runs `deploy/hermes/t3-mcp-login.sh` against stubs (a fake `t3` that mints and
revokes pairing tokens, a fake `hermes` whose `mcp login` prints an authorize
URL and waits on a loopback port, a fake T3 server answering the decision
route) in a temporary home. It checks that the approval carries the pairing
credential and the access level, that the callback reaches the login, that a
refused approval fails, revokes the token and stops the login, that nothing
secret is printed, and that `--dry-run` calls nothing. Prints `FAIL <check>`
per problem and `hermes-t3-login ok` when there is none.

## deploy-check-test.py

Runs `deploy/voice/deploy-check.py` (standard library only; found by the runner like any
`tests/*-test.py`) against fakes in a temporary directory: stub `systemctl`, `journalctl`,
`ffmpeg`, `iris-listen` (it speaks the `--transcribe` protocol) and `iris-matrix-send`, a
fake `iris-tts` socket, a fake `/proc` and a fake relay that consumes spooled test sessions
and writes journal lines. It checks the parsing and decision functions, a full passing run, each
kind of failure (inactive or missing unit, no hotwords, missing model dir, wrong or empty
transcript, `iris-tts` or ffmpeg failing, a relay that never answers or that acts on a test
session), that `--quiet` posts nothing, that a failed post fails the run, that `--units`
narrows the list, that an optional unit that is not installed is skipped and one that is
installed but inactive fails, that the post sends the text on stdin, that `--dry-run` changes nothing and that no file is
left in the spool.
Prints the unittest result and exits non-zero on a failure. Nothing real is started,
spoken, spooled or posted. The tool looks at the relay's journal every 0.5 s; the test hands
it a clock whose `sleep` is a few milliseconds, so the wait is still for the journal line (with
the tool's own deadline) and only the gap between two looks is short.

## tools/asr-bench/test_bench.py

The ASR bench in `tools/asr-bench/` is tested next to it, in CI's `python` job:

    python3 -I tools/asr-bench/test_bench.py

It samples, decodes (with a fake recogniser speaking the `--transcribe` protocol), builds
silver labels and scores hand-written transcripts over generated silent WAVs; the wake rule
comes from a stub speaking the `iris-listen --match` protocol, and from a built `iris-listen`
as well when `IRIS_LISTEN_BIN` names one. No recordings are used.

## lamp-vocab-test.sh

The lamp's names must agree wherever they are written: the lamp's own tables
(`services/iris-lamp/src/tables.rs`), the relay's voice vocabulary (`iris_intents.py`), the
look and party tables in `docs/voice/lamp.md` (brightness,
colour, firmware mode and speed) and the Hermes skill. It also checks that every
`iris-lamp <command>` the docs and the skill show is a command the lamp has, and that the
lamp words in the listener's hotwords file are words of the lamp's vocabulary, boosted below
the name. Standard library only. Prints `FAIL <check>: <message>` per problem and `lamp vocab ok` when there is
none.

## tools/voice-eval/test_score.py

The scorer for `tools/voice-eval/` is tested next to it:

    python3 -I tools/voice-eval/test_score.py

It runs `score.py` on hand-written event logs and scripts (a perfect take, a missed wake, a
false wake on a mention, a misheard command, a re-read line); no audio is used.

## hosts/

Hand-run checks against real hosts, not part of CI. See `tests/hosts/README.md`.

## t3-links-renew-test.sh

Runs `deploy/hermes/t3-links-renew.py` against stub commands (a fake `t3` whose links and
sessions live in files, a fake `ssh` that answers `t3 pair`, a fake `t3-mcp-login` and a fake
`iris-matrix-send`). It checks that nothing is renewed while a week or more is left, that a
due link is linked again with the pairing code on stdin and never in argv or output, that a
missing link is created, that an unreachable machine keeps its old link and raises an
alert, that a due Hermes session is signed in again and the older one revoked while other
clients are left alone, that a bad config line is reported, and that `--dry-run` changes
nothing. Prints `FAIL <check>` per problem and `t3-links-renew ok` when there is none.

## make-work-room-test.py

Runs `deploy/hermes/make-work-room.py` against a fake homeserver in a temporary home. It
checks that a dry run sends and writes nothing, that `--apply` creates one private,
encrypted room with only the owner invited and writes the id with mode 0600, that an
existing id file is kept without `--force`, that the voice notes room's id is never
written, that `--adopt` takes the joined room of that name only when it is encrypted and
holds nobody else, and that the token is never printed. Nothing real is contacted. Prints
`FAIL <check>` or `make-work-room ok`.

## Property tests

A property test states the rule a fixed bug broke and checks it over generated inputs, so the
whole class of bug is covered and not only the reported example. They are ordinary tests
for the runner: `test_properties.py` next to the code it covers (iris-memory,
iris-dashboard, the Hermes plugins and jobs, the background skill,
`tools/voice-eval/`, `deploy/voice/`), and `tests/<name>-prop-test.py` for the shell scripts
under `deploy/` and for `tests/conventional-commits.sh`. They use the standard library only.

Each folder with properties holds its own small `prop.py` (a component may not import the
repo-level `tests/` folder, so the copies are identical on purpose): `forall(gen, prop,
cases)` draws inputs from a seeded `random.Random` and, when `prop` fails, reports the seed,
the case number and the input. The seed is fixed, so a run is repeatable; `PROP_SEED=7`
and `PROP_CASES=1000` replay or widen a run:

    PROP_SEED=7 python3 -I hermes/skills/iris-background/test_properties.py

The rows of `tests/bug-properties/other.tsv` name these tests (see
[bug-properties/](#bug-properties-and-bug-properties-testsh) above).

## tools/asr-decode/test_decoder.py

The own decoding engine in `tools/asr-decode/` has model-free tests next to it (BPE segmentation,
the context-bias tree, the n-gram, the feature extractor). They need numpy, so the plain `python`
job skips them with a message; run them for real with:

    uv run --with numpy python -I tools/asr-decode/test_decoder.py
