"""Important mail through `iris-mail gmail important`: recent mail from real people on the
personal account (newsletters, notifications and bots are filtered out, and sensitive
automated mail is only counted). Read-only. Not signed in is said plainly (see _irismail)."""

from ..core import Result
from ._irismail import ACCOUNT, call, glance, refusal

NAME = "mail"
DESCRIPTION = (
    "Important personal mail from real people over the last few days (default 3): who "
    "wrote and about what. Read-only; cannot send, reply or delete."
)
ARGS = {
    "type": "object",
    "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 90}},
}


def run(args, ctx):
    days = args.get("days", 3)
    done = call(
        ctx,
        [
            "gmail",
            "important",
            f"--days={days}",
            "--format=glance",
            "--account",
            ACCOUNT,
        ],
    )
    if done.status != "ok":
        return Result(refusal(done, "Mail"))
    return Result(glance(done.out) or "There is no important mail.")
