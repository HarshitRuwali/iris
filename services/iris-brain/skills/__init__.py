# ruff: noqa: N999  (the folder is named iris-brain, loaded by path as the package iris_brain)
"""The skills: one module each, found by name. A skill module declares

    NAME         the name the router uses (lower case letters and underscores)
    DESCRIPTION  one line for the router's prompt: what it does and when to pick it
    ARGS         a JSON schema (see ..schema) for its arguments, an object
    run(args, ctx) -> Result   plain Python; calls existing commands only, never an agent,
                 never installs anything. Raises Decline when it cannot do the request.

A module whose name starts with an underscore is a helper, not a skill."""

import importlib
import pkgutil
import re

NAME_RE = re.compile(r"[a-z][a-z_]*")


def check(mod):
    """Why `mod` is not a valid skill module, or "" when it is."""
    name = getattr(mod, "NAME", None)
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        return "NAME must be lower case letters and underscores"
    desc = getattr(mod, "DESCRIPTION", None)
    if not isinstance(desc, str) or not desc.strip() or "\n" in desc:
        return "DESCRIPTION must be one non-empty line"
    args = getattr(mod, "ARGS", None)
    if not isinstance(args, dict) or args.get("type") != "object":
        return "ARGS must be a JSON schema of type object"
    if not callable(getattr(mod, "run", None)):
        return "run(args, ctx) is missing"
    return ""


def load():
    """{name: module} of every skill in this package, sorted by name. A module that is not
    a valid skill raises ValueError: a typo should fail loudly at start, not skip silently."""
    found = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        mod = importlib.import_module(f"{__name__}.{info.name}")
        why = check(mod)
        if why:
            raise ValueError(f"skill {info.name}: {why}")
        if mod.NAME in found:
            raise ValueError(f"skill {info.name}: NAME {mod.NAME} is taken")
        found[mod.NAME] = mod
    return dict(sorted(found.items()))
