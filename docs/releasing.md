# Releasing: versions, commits and release notes

The whole repo has one version, because it is one product deployed together.
[release-please](https://github.com/googleapis/release-please) works the
version out from the commit history. It is carried by the Rust workspace
(`Cargo.toml` and `Cargo.lock`) and the git tag `vX.Y.Z`, and nowhere else:
nothing in the Python relay under `services/iris-voice-relay` carries a version. Nobody edits a
version by hand. The release notes go on each GitHub release and into
`CHANGELOG.md` at the repository root, which the release PR edits. This page is
the canonical description; the README and the workflow comments point here.

## Versions

Versions follow [SemVer](https://semver.org/): `MAJOR.MINOR.PATCH`.

- The first release is `0.1.0`. Until then `Cargo.toml` says `0.0.0`.
- Below `1.0.0` the API is allowed to move. A breaking change bumps the
  minor version, a `feat` bumps the minor version, everything else bumps the
  patch version. From `1.0.0` a breaking change bumps the major version.
- `1.0.0` is the public release. It is a decision, not a side effect: Iris
  stays on `0.x` until the owner forces it with `Release-As: 1.0.0` (see
  below).
- There is one version, so every change counts toward it, whichever file it
  touches: a `docs:` change to the README releases a patch as readily as a
  `fix:` in a crate. Only the hidden types release nothing.

## Commit format

Commit subjects and PR titles follow
[Conventional Commits](https://www.conventionalcommits.org/en/v1.0.0/):

```
type(scope): description
type(scope)!: description        a breaking change
```

The scope is optional and lowercase, and the description follows the colon and
one space. A breaking change is marked with `!` before the colon, or with a
`BREAKING CHANGE:` footer in the body.

GitHub's revert button writes `Revert "<original subject>"`. The title check
accepts that, but release-please cannot parse it, so such a commit never reaches
the release notes and never cuts a release. Retitle a revert PR
`revert: <original subject>`.

The PR title becomes the changelog entry, so write it for someone reading the
changelog: what changed, in plain words, not how or why. The text of a
`BREAKING CHANGE:` footer is what the changelog shows under its breaking changes
heading, so say there what to do about it.

| Type | Release notes section | Version effect |
|---|---|---|
| `feat` | Features | minor |
| `fix` | Bug Fixes | patch |
| `perf` | Performance | patch |
| `revert` | Reverts | patch |
| `refactor` | Refactoring | patch |
| `docs` | Documentation | patch |
| `test`, `build`, `ci`, `chore`, `style` | hidden | none on their own |

A release PR is only opened when at least one commit since the last release
shows up in the release notes. A history of only `chore`, `ci`, `test`,
`build` and `style` commits does not cut a release. `docs` and `refactor` do
appear, so they can cut a patch release on their own. A breaking change on a
hidden type (`chore!: ...`) does cut a release: it is listed under BREAKING
CHANGES. A commit that does not follow the format never appears.

Suggested scopes, taken from the repo layout (not enforced beyond being
lowercase): `fleet` (`deploy/fleet`), `listen`, `tts`, `voice-relay`, `matrix-send`,
`core`, `matrix`, `hermes`, `policy`, `tests`, `ci`, `docs`. Drop the `iris-` prefix of a
crate or service name. Examples:

```
feat(hermes): parse approval.request events
fix(fleet): handle a missing crypto store in the failover script
feat(api)!: rename the /v1/ask route
ci: pin the release action by commit SHA
docs: releasing guide
```

## After the merge

A merge to `master` is also deployed on the machine that runs Iris, by a timer there: once the
merge commit's CI is green and the voice loop is idle, `iris-autodeploy` runs the installer, verifies
and posts to Matrix. It does not depend on a release, and a release PR merge goes the same way.
See [Auto-deploy](voice/autodeploy.md).

## PR titles and merge method

Every PR title must be a Conventional Commit, including PRs Iris opens from
`iris/*` branches. The `pr-title` workflow (`.github/workflows/pr-title.yml`)
fails the PR otherwise. Check a title locally with `tests/conventional-commits.sh`:

```
tests/conventional-commits.sh --title "fix(fleet): handle a missing key"
```

**Merge with Squash and merge, with the PR title as the commit subject and the PR
description as the commit body.** The PR becomes one commit on `master` whose
subject is the PR title, so the release notes get one line per PR and the title
is the entry. `git log` and `git blame` carry the reasoning from the description.

Other merge methods are not supported:

- A plain merge commit can list a PR twice. release-please reads every commit on
  the branch, and also splits the PR title that GitHub writes into the merge
  commit body into a second entry, possibly under a different section and with
  a bigger version bump.
- release-please walks the history in `git log` order and stops at the last
  release commit, so a branch commit dated before the last release but merged
  after it can be missed.
- A rebase merge never uses the PR title.

Recommended repository settings (Settings > General > Pull Requests): allow
squash merging only, and set the squash default commit message to "Pull request
title and description". Otherwise GitHub proposes the commit subject, not the
checked PR title, for a single-commit PR, so check the subject in the merge dialog.

release-please reads the whole squash commit message, not only its subject. A
`BREAKING CHANGE:` or `Release-As:` footer takes effect, and so does any paragraph,
after a blank line and wherever it sits in the body, that starts with one of the
types in the table above and `(scope): `: it becomes an extra release-note entry
(release-please README, "What if my PR contains multiple fixes or features?"). A
`BEGIN_COMMIT_OVERRIDE` ... `END_COMMIT_OVERRIDE` block in the PR description
replaces the whole message, and release-please reads the description when the
release PR is built, so editing the description after the merge also changes the
notes (README, "How can I fix release notes?"). Keep all of these out of a PR
description unless they are meant to take effect. The body box in the merge
dialog starts as the description: remove anything that is not part of it, such as
a bot summary or a template comment, before merging.

The `pr-title` workflow also reports what the PR does to the version: a table in
the job summary with the bump the title causes, and a warning when the type is
hidden (so nothing is released), the title is not a conventional commit, or it is
a bare `Revert "..."`. It reports what the title alone causes, so nothing in the
squash commit body or the PR description is visible to it, and a title it calls
harmless can still release. It fails only when it cannot run (bad arguments, an
unreadable range, a malformed `release-please-config.json`). See it for your branch with
`tests/versioning-impact.sh --title "feat(api): x" origin/master HEAD`.

An open PR is only checked when it gets an event (a push or a title edit). A
branch cut before this setup landed does not contain `release-please-config.json`,
so merge `master` into it, then push.

The `pr-title` workflow also prints a warning for each commit in the PR that is
not conventional (`tests/conventional-commits.sh --commits <base> <head>`). That
only matters if a non-squash merge is used; it never fails the PR on them,
because older PRs predate the convention. It does fail when the commit range
cannot be read, so a check that did not run never looks like a pass.

## The release flow

1. A PR merges into `master`.
2. The `release` workflow (`.github/workflows/release.yml`) runs
   release-please. It opens the release PR `chore(master): release X.Y.Z`, or
   updates it if it is already open. The version is derived from the commits
   since the last tag.
3. The release PR changes four files and nothing else:
   `.release-please-manifest.json`, `Cargo.toml` (`workspace.package.version`),
   `Cargo.lock` (the version of each workspace crate) and `CHANGELOG.md`, which
   the first release PR creates. Its description shows the release notes.
   Settings are in `release-please-config.json`.
4. The owner merges the release PR when he wants a release. Merging it creates
   the tag `vX.Y.Z` and the GitHub release, with the same release notes.

Further merges to `master` before step 4 update the same release PR.

### Forcing a version

Add a `Release-As: X.Y.Z` footer to a commit that lands on `master`:

```
git commit --allow-empty -m "chore: release 1.0.0" -m "Release-As: 1.0.0"
```

The footer goes in the last paragraph of the message, after a blank line. With
squash merge the footer has to be in the squash commit message: add it as the
last paragraph of the body box in the merge dialog, which starts as the PR
description. A footer in a commit on the branch alone is not enough. The commit
may have any type.

## One-time repository setting

Settings > Actions > General > "Allow GitHub Actions to create and approve pull
requests" must be on. Until it is, the `release` run fails with "GitHub Actions
is not permitted to create or approve pull requests". After turning it on,
re-run the `release` workflow from the Actions tab (it also has a manual
trigger: Run workflow, on `master`).

## Why the release PR shows no CI

PRs opened with `GITHUB_TOKEN` do not trigger other workflows, so the release PR
has no checks. Two things cover that:

- `tests/release-config-test.sh` runs in CI on every PR and on `master`. It
  fails when a workspace crate is not in the `Cargo.lock` update list in
  `release-please-config.json`, when a crate does not inherit the workspace
  version, or when `Cargo.toml`, `Cargo.lock` and the manifest disagree. A
  release that bumped `Cargo.toml` but not `Cargo.lock` would break every
  `cargo build --locked`.
  `tests/release-config-gate-test.sh` proves those rules: it changes a copy of
  the repository the way a PR would (a new crate that is unregistered, half
  registered or not inheriting the version, a bump of `Cargo.toml` alone, the
  changelog switched off, a test script no workflow runs) and requires the config
  test to reject each, and to accept a fully registered crate.
- CI runs on `master` after the release PR merges, including the Rust build.
  If that fails, the tag already exists; fix forward with a `fix:` PR and ship
  the fix in the next release.

When you add a crate under `services/` or `libs/`, list it in `workspace.members`
in the root `Cargo.toml`, set `version.workspace = true` in its own `Cargo.toml`
and add its package name to the `Cargo.lock` jsonpath in
`release-please-config.json`. The test tells you which of the last two is missing.

## Running a specific version

Tags exist once the first release is cut.

```
git fetch --tags
git checkout vX.Y.Z                          # detached HEAD at that release
git worktree add ../iris-vX.Y.Z vX.Y.Z      # or a separate checkout
```

## Checks

| Check | Where it runs | What it covers |
|---|---|---|
| `tests/conventional-commits-test.sh` | CI `repo checks` job | the title and commit check script against good and bad subjects and a throwaway git repo |
| `tests/release-config-test.sh` | CI `repo checks` job | the release-please files against the Cargo workspace, and that every test file is run by CI (found by `tests/run-tests.sh`, run by its own workflow step, or listed in `tests/not-in-ci.txt`) |
| `tests/release-config-gate-test.sh` | CI `repo checks` job | that the config test rejects each wrong way of adding a crate or changing the release setup |
| `tests/versioning-impact-test.sh` | CI `repo checks` job | the versioning report against a throwaway git repo, malformed configs and hostile text |
| `pr-title` | every PR | the PR title (fails), the commits in the PR (warns), the versioning report (fails only when it cannot run) |
