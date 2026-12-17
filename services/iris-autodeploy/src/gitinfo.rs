//! Small readings of git's text output: the repository a remote names, the commit lines that
//! stand for merged pull requests, short commit names.

/// The first seven characters of a commit name.
pub fn short(sha: &str) -> &str {
    sha.get(..7).unwrap_or(sha)
}

/// `(owner, repo)` of a GitHub remote URL: `git@host:owner/repo.git`, `ssh://git@host/owner/repo`
/// or `https://host/owner/repo.git`. The host is not checked, it is whatever `gh` is signed in to.
pub fn parse_remote(url: &str) -> Option<(String, String)> {
    let url = url.trim().trim_end_matches('/');
    let url = url.strip_suffix(".git").unwrap_or(url);
    let path = match url.split_once("://") {
        Some((_, rest)) => rest.split_once('/')?.1,
        None => url.split_once(':')?.1,
    };
    let mut parts = path.rsplit('/');
    let repo = parts.next().filter(|p| !p.is_empty())?;
    let owner = parts.next().filter(|p| !p.is_empty())?;
    Some((owner.to_owned(), repo.to_owned()))
}

/// The format `git log` is asked for: `%P` (parents) US `%s` (subject) US `%b` (body) RS.
pub const LOG_FORMAT: &str = "--format=%P%x1f%s%x1f%b%x1e";

/// The titles of the pull requests in `git log --first-parent <LOG_FORMAT>` output, oldest first.
///
/// A merge commit stands for the pull request it merged: its title is the first line of the
/// message body (GitHub writes the pull request title there), else the subject. Any other commit
/// on the first-parent line is a squash or rebase merge, and its subject is the title.
pub fn pr_titles(log: &str) -> Vec<String> {
    let mut titles: Vec<String> = log
        .split('\u{1e}')
        .filter_map(|record| {
            let record = record.trim_matches('\n');
            let mut fields = record.splitn(3, '\u{1f}');
            let parents = fields.next()?;
            let subject = fields.next()?.trim();
            let body = fields.next().unwrap_or("");
            let first_body_line = body.lines().map(str::trim).find(|l| !l.is_empty());
            let title = if parents.split_whitespace().count() > 1 {
                first_body_line.unwrap_or(subject)
            } else {
                subject
            };
            (!title.is_empty()).then(|| title.to_owned())
        })
        .collect();
    titles.reverse();
    titles
}

#[cfg(test)]
mod tests {
    use super::{parse_remote, pr_titles, short};

    #[test]
    fn every_remote_form_gives_owner_and_repo() {
        let want = Some(("owner".to_owned(), "iris".to_owned()));
        for url in [
            "git@git.example.org:owner/iris.git",
            "git@git.example.org:owner/iris",
            "https://git.example.org/owner/iris.git",
            "https://git.example.org/owner/iris/",
            "ssh://git@git.example.org/owner/iris.git",
            "https://token@example.org/owner/iris",
        ] {
            assert_eq!(parse_remote(url), want, "{url}");
        }
        assert_eq!(parse_remote("/srv/git/iris.git"), None);
        assert_eq!(parse_remote("nonsense"), None);
    }

    #[test]
    fn a_short_name_is_seven_characters_and_tolerates_less() {
        assert_eq!(short("0123456789abcdef"), "0123456");
        assert_eq!(short("abc"), "abc");
    }

    #[test]
    fn merge_commits_give_the_pull_request_title_and_squashes_the_subject() {
        let log = "p1 p2\u{1f}Merge pull request #100 from o/feat/x\u{1f}\nfeat(lamp): dusk lamp\n\u{1e}\n\
                   p3\u{1f}fix(tts): stop the cut-off (#99)\u{1f}\u{1e}\n";
        assert_eq!(
            pr_titles(log),
            ["fix(tts): stop the cut-off (#99)", "feat(lamp): dusk lamp"]
        );
    }

    #[test]
    fn a_merge_with_no_body_falls_back_to_its_subject() {
        let log = "p1 p2\u{1f}Merge branch 'x'\u{1f}\u{1e}";
        assert_eq!(pr_titles(log), ["Merge branch 'x'"]);
    }

    #[test]
    fn no_log_is_no_titles() {
        assert!(pr_titles("").is_empty());
    }
}
