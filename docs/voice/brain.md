# iris-brain

`services/iris-brain` is the layer that answers a request without an agent. It is off by
default: nothing changes until `IRIS_BRAIN=1` is set for the relay and the package is installed.

With `IRIS_BRAIN=1` a wake or follow request that the [local fast path](fast-path.md) did not take,
and that is not the answer to a question she asked, goes to the brain before the
[fast tier](fast-tier.md) and Hermes:

1. Tier 0 is the local fast path itself (a pattern match, about 0.05 s).
2. Tier 1 is one model call that picks a native skill and its arguments; the skill then runs
   (a command or a file read, well under a second). A skill that acts on a device or writes
   something runs only when the words hold a word that belongs to it (checked in Python, not
   by the model), and a calendar event is created only after a spoken yes through the relay's
   yes/no flow. Small talk is the agent's: the brain has no free-text answers. The model is the
   local model through the model queue (called only while the fast tier's traffic shows it
   is loaded, so the brain never loads it or evicts another model), or a direct Anthropic call
   when `~/.config/iris/anthropic.key` exists; the decision has a 1.5 s budget and Anthropic
   always gets at least 0.8 s. A weak wake in a busy room never reaches it.
3. Tier 2 is the agent: anything the brain does not take (invalid or late model output, an
   unknown skill, arguments that fail the skill's schema, a missing anchor, a skill that
   declines, work the skills do not cover) continues down the path unchanged: the fast
   tier, then Hermes. A wake request's Hermes run is held beside the brain's decision
   (`IRIS_PARALLEL_HERMES`), so the agent does not wait for the brain first. A follow-up with
   no wake word that the model finds is not meant for her is dropped without a word.

A skill that returns a player or timer command hands it to the relay's own handler, so the
music and timers behave the same whichever tier chose them. A skill result that holds work
content is spoken, never posted to the personal room and never remembered. Every request logs
one `brain: tier=<0|1|2> skill=<name|-> ms=<n> model=<name|->` line, so the share of requests
that skip the agent can be counted from the journal. The skills, their arguments, the
settings and how to add a skill are in the
[iris-brain README](../../services/iris-brain/README.md).

## Installing

`deploy/voice/install.sh relay` copies the package to `IRIS_BRAIN_DIR` (default
`~/.local/share/iris-brain`) and removes a skill that is no longer in the checkout. Installing it turns nothing on:
the relay loads it only when `IRIS_BRAIN=1` is in its environment, and a package that is not
installed or does not load is logged once (`brain unavailable: <error>`) and the relay carries on
without it. The relay reads the package at start, so a change to it takes effect when the relay next starts.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `IRIS_BRAIN` | unset (off) | `1` offers every wake or follow request the local commands do not take to iris-brain first. Any other value: off. Read on every request. |
| `IRIS_BRAIN_DIR` | `~/.local/share/iris-brain` | Where the relay loads iris-brain from. |

The brain's own settings (models, budget, key file) are in the
[iris-brain README](../../services/iris-brain/README.md).
