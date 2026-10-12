"""Lint fixes after the run; logic unchanged.
Run on the Iris box with the standalone python: python3 - < box_memory_rename.py
Patches the three memory passages that name the worker. Run after backing the files up."""

import os

d = os.path.expanduser("~/.hermes/memories")


def sub(name, pairs):
    p = os.path.join(d, name)
    with open(p, encoding="utf-8") as f:
        s = f.read()
    for a, b in pairs:
        assert s.count(a) >= 1, (name, a)
        s = s.replace(a, b)
    with open(p, "w", encoding="utf-8") as f:
        f.write(s)


sub(
    "MEMORY.md",
    [
        (
            "Argus, who used to run here, was retired and you inherited his hands.",
            "Argus, who used to run here, moved to ubuntu-dev as the worker, and you inherited his desktop.",
        ),
        ("`atlas`", "`argus`"),
    ],
)
sub(
    "USER.md",
    [
        (
            "The `@argus` account is now the worker Atlas's delivery-only bot: it posts cron results and never answers;",
            "He moved to ubuntu-dev as the worker (not retired) and keeps `@argus` as the delivery bot: it posts cron results and never answers;",
        ),
    ],
)
sub("MEMORY_MODELS.md", [("the worker Atlas", "the worker Argus")])
for n in ("MEMORY.md", "USER.md", "MEMORY_MODELS.md"):
    with open(os.path.join(d, n), encoding="utf-8") as f:
        s = f.read()
    print(n, "chars", len(s), "atlas-count", s.lower().count("atlas"))
