# Releasing: versions, commits and release notes

The whole repo has one version, because it is one product deployed together.
[release-please](https://github.com/googleapis/release-please) works the
version out from the commit history. It is carried by the Rust workspace
(`Cargo.toml` and `Cargo.lock`) and the git tag `vX.Y.Z`, and nowhere else:
images are tagged by commit SHA (the push step in `.github/workflows/ci.yml`),
and nothing under `python/` or `hermes/` carries a version. Nobody edits a
version by hand. There is no `CHANGELOG.md`: the release notes live on each
GitHub release (`skip-changelog` in `release-please-config.json`). This page is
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
lowercase): `fleet` (`deploy/fleet`), `images` (`deploy/images`), `compose`,
`irisd`, `api`, `bridge`, `core`, `audio`, `hermes` (the `iris-hermes` crate and
`python/hermes-skills`), `matrix`, `gochi`, `speaker-id`, `policy`, `tests`,
`ci`, `docs`. Drop the `iris-` prefix of a crate name. Examples:

```
feat(hermes): parse approval.request events
fix(fleet): handle a missing crypto store in the failover script
feat(api)!: rename the /v1/ask route
ci: pin the release action by commit SHA
docs: releasing guide
```

## PR titles and merge method

Every PR title must be a Conventional Commit, including PRs Iris opens from
`iris/*` branches. The `pr-title` workflow (`.github/workflows/pr-title.yml`)
fails the PR otherwise. Check a title locally with `tests/conventional-commits.sh`:

```
tests/conventional-commits.sh --title "fix(fleet): handle a missing key"
```

**Merge with Squash and merge, and use the PR title as the commit subject.** The
PR becomes one commit on `master` whose subject is the PR title, so the
release notes get one line per PR and the title is the entry.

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
title". The current default (`COMMIT_OR_PR_TITLE`) uses the commit subject for a
PR with a single commit, so until the setting is changed, check the subject in
the merge dialog.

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
3. The release PR changes three files and nothing else:
   `.release-please-manifest.json`, `Cargo.toml` (`workspace.package.version`)
   and `Cargo.lock` (the version of each workspace crate). Its description
   shows the release notes. Settings are in `release-please-config.json`.
4. Harshit merges the release PR when he wants a release. Merging it creates
   the tag `vX.Y.Z` and the GitHub release, with the same release notes.

Further merges to `master` before step 4 update the same release PR.

### Forcing a version

Add a `Release-As: X.Y.Z` footer to a commit that lands on `master`:

```
git commit --allow-empty -m "chore: release 1.0.0" -m "Release-As: 1.0.0"
```

The footer goes in the last paragraph of the message, after a blank line. With
squash merge the footer has to be in the squash commit message (edit it in the
merge dialog), not only in a commit on the branch. The commit may have any type.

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
  release that bumped `Cargo.toml` but not `Cargo.lock` would break every image
  build, because the Containerfiles use `cargo build --locked`.
- CI runs on `master` after the release PR merges, including the image builds.
  If that fails, the tag already exists; fix forward with a `fix:` PR and ship
  the fix in the next release.

When you add a crate under `crates/` or `bins/`, set `version.workspace = true`
in its `Cargo.toml` and add its package name to the `Cargo.lock` jsonpath in
`release-please-config.json`. The test tells you which of the two is missing.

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
| `tests/conventional-commits-test.sh` | CI `release config` job | the title and commit check script against good and bad subjects and a throwaway git repo |
| `tests/release-config-test.sh` | CI `release config` job | the release-please files against the Cargo workspace |
| `pr-title` | every PR | the PR title (fails), the commits in the PR (warns) |
