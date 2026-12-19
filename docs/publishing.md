# Publishing checklist

What was checked before the repository was prepared for public review, how to run each
check again, and the step that is left. Making the repository public is the owner's
decision; nothing here changes its visibility.

## What was checked

| Check | Result when last run (2026-12-16) | Run it again with |
|---|---|---|
| Credentials in the full history, every ref | none found | [Credential scan](#credential-scan) |
| Credentials in the current tree | none found | [Credential scan](#credential-scan) |
| Site values (addresses, hostnames, accounts, places) in tracked files | none left; placeholders only | `python3 -I tests/site-details-test.py` and [Real values](#real-values) |
| Personal data in test fixtures (`hermes/jobs/iris-mail/tests/fixtures/`) | synthetic: example domains, made-up senders and sentinel strings; one real city and postal code replaced | read them; `tests/run-tests.sh python` runs the mail tests |
| Files over 1 MB in the tree and in history | none | [Large files](#large-files) |
| Licence | Apache-2.0: `LICENSE`, `license` in the workspace `Cargo.toml`, inherited by every crate | `cargo metadata --no-deps --format-version 1` |
| Community files | `SECURITY.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, issue and pull request templates | `tests/docs-consistency-test.sh` |
| CI workflows | a self-hosted runner (fork pull requests skipped), `permissions:` set per workflow (per job where a job needs more), no `pull_request_target`, every action pinned to a full commit SHA and every image by digest, no checkout credentials kept | [Workflows](#workflows) |

## Credential scan

Scan every ref and every commit, not only the default branch. Docker is needed; run it on
a machine that has it and enough disk for a copy of the history.

```
git bundle create /tmp/iris-all.bundle --all
# copy the bundle to the scan machine, then there:
git clone --mirror /tmp/iris-all.bundle scan/repo
docker run --rm -v "$PWD/scan/repo:/repo" zricethezav/gitleaks:v8.30.0 git /repo \
  --log-opts="--all" --redact --no-banner --report-format json --report-path /repo/gitleaks.json
docker run --rm -v "$PWD/scan/repo:/repo" zricethezav/gitleaks:v8.30.0 dir /repo \
  --redact --no-banner
```

The report is redacted; read the rule, file and commit of each finding, never the value.
gitleaks counts only commits whose diff is not empty, so its "commits scanned" figure is
lower than `git rev-list --all --count` (merge commits carry no diff of their own).
Afterwards remove the clone, the bundle and the image (`docker rmi`).

The gitleaks step of the CI `repo checks` job scans the whole history of every push and
pull request (the gitleaks image pinned by digest, run with Docker), and the `gitleaks`
pre-commit hook scans staged changes.

## Real values

`tests/site-details-test.py` finds the shapes of site values (tailnet addresses outside
`100.64.0.0/24`, tailnet names, hardware addresses, home directories, mail domains) and a
list of hashed names that were once written into the repo. It cannot know values it has
never seen, so also search for the owner's actual values:

1. Collect them into a private file outside the checkout, one per line: hostnames,
   addresses, Matrix room and account ids, the place and its coordinates, organisation and
   project names, playlist names, account and home directory names. The sources are the
   owner's files under `~/.config/iris/` (see [Site settings](site-settings.md)), the
   machine and tailnet names, and the owner's own name.
2. Search tracked files for them, printing file names only:
   `git grep -I -i -l -F -f /path/to/private-list`. Every hit is replaced with a
   placeholder or made a setting.
3. Do not commit or paste the list.

Names that are generic words (a project called after a common word) will hit everywhere;
judge each by context.

## Large files

```
git rev-list --objects --all \
  | git cat-file --batch-check='%(objecttype) %(objectname) %(objectsize) %(rest)' \
  | awk '$1=="blob" && $3>1000000 {print $3, $4}' | sort -rn
```

The pre-commit hook `check-added-large-files` keeps new files under 512 KB.

## Workflows

- Runners: every job runs on one self-hosted runner (labels `self-hosted`, `linux`, `x64`,
  `iris-ci`; see [Contributing](contributing.md), "CI runner"). A job-level `if:` skips every job
  of a pull request from a fork, so fork code never reaches the runner; a maintainer pushes
  the branch into this repository to get it checked. There is no `pull_request_target`.
- Triggers: `pull_request`, `push` to `master` and `workflow_dispatch`. There is no
  `pull_request_target`, so pull request code never runs with the repository's secrets.
- Token scope: `contents: read` for the whole workflow; the one job that needs more says so.
  Only the release workflow writes (release-please).
- Pins: every `uses:` names a full commit SHA with the version in a trailing comment. To
  update one, look the tag up with `git ls-remote --tags https://github.com/<owner>/<action>`
  and replace both the SHA and the comment.
- `tests/workflow-safety-test.sh` fails on an unpinned action, a container image not pinned by
  digest, a missing `permissions:`, a
  `pull_request_target` trigger, a job whose `runs-on` is not exactly the runner labels above
  (a GitHub-hosted label included), a job without the fork guard or a checkout that keeps its
  credentials; CI runs it with the other shell tests.
- Secrets: the only secret used is the automatic `GITHUB_TOKEN`; no step prints it.

## What is left

1. **Decide how to publish.**
   - Make this repository public. The history is then public too, and it holds non-credential
     site values that were removed from the tree on 2026-12-05 (machine and network names,
     addresses, account and place names, and similar settings). They are not credentials, but
     they are personal.
   - Or publish a snapshot of the current tree as a new repository with fresh history, and
     keep this one private. Nothing from the old history then becomes visible. Take the
     snapshot from a clean checkout (`git archive`), add the first commit by hand and register
     release-please for the new repository (see [Releasing](releasing.md)).
2. **Repository settings** (on GitHub, by the owner): turn on private vulnerability
   reporting (Settings, Code security), which `SECURITY.md` and `CODE_OF_CONDUCT.md` rely
   on; protect `master` and require the CI checks; set the default workflow token to read-only
   (Settings, Actions, General) and keep "Allow GitHub Actions to create and approve pull
   requests" on for release-please; set "Require approval for all external contributors"
   (Settings, Actions, General, fork pull request workflows), so no workflow of an outside
   contributor starts unreviewed.
3. **Run the checks above once more** on the exact commit that is published.
