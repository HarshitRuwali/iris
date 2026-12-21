"""Running `iris-mail` for the calendar and mail skills (not a skill). The command is
IRIS_MAIL_BIN, default ~/.local/bin/iris-mail; it reads the personal Google account only
here (`--account personal`: the skills never pass `all` or `work`, so no work mail or event
reaches a personal reply). Every use is read-only except `calendar add`, which creates one
event and never edits or deletes."""

import subprocess

from ._text import clip, first_line

ACCOUNT = "personal"
MAIL_S = 25  # a Google round trip, with the token refresh
# What iris-mail says when the account is not signed in or has no calendar access.
NOT_SIGNED_IN = (
    "not configured",
    "not authorised",
    "not authorized",
    "no google account is signed in",
    "calendar access",
)


class Outcome:
    """What a run gave: `status` is "ok", "access" (not signed in), "missing" (no command),
    "timeout" or "fail"; `out` the stdout; `why` a short reason from the command's own
    error line."""

    def __init__(self, status, out="", why=""):
        self.status, self.out, self.why = status, out, why


def call(ctx, argv):
    """Run `iris-mail <argv>` and classify the result."""
    cmd = [ctx.program("IRIS_MAIL_BIN", "iris-mail"), *argv]
    try:
        done = ctx.run(cmd, MAIL_S)
    except FileNotFoundError:
        return Outcome("missing")
    except subprocess.TimeoutExpired:
        return Outcome("timeout")
    except OSError:
        return Outcome("fail")
    if done.returncode == 0:
        return Outcome("ok", done.stdout)
    error = first_line(done.stderr)
    low = (error + " " + done.stdout).lower()
    if any(sign in low for sign in NOT_SIGNED_IN):
        return Outcome("access", why=error)
    return Outcome("fail", done.stdout, error.removeprefix("iris-mail: error: "))


def refusal(outcome, what):
    """The sentence for an outcome that is not "ok". `what` is "Calendar" or "Mail"."""
    if outcome.status == "access":
        return (
            f"{what} access is not set up yet: the personal Google account "
            "still has to be signed in."
        )
    if outcome.status == "missing":
        return f"The {what.lower()} command is not installed."
    if outcome.status == "timeout":
        return f"{what} took too long to answer."
    return f"I could not read {what.lower()}."


def glance(out, bullets=4):
    """A glance (a headline, then "- " bullets, then an "Also:" line) as one spoken text:
    the headline and the first `bullets` bullets."""
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    if not lines:
        return ""
    items = [ln[2:] for ln in lines[1:] if ln.startswith("- ")]
    return ". ".join(clip(x, 160) for x in [lines[0], *items[:bullets]]) + "."
