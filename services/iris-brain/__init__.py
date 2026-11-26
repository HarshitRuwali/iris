# ruff: noqa: N999  (the folder is named iris-brain, loaded by path as the package iris_brain)
"""iris-brain: the native layer that answers most voice requests without an agent.

    route(text, origin, focus, history, ctx=..., intents=...) -> Routed

Tier 0 is the relay's own pattern matcher (iris_intents.match, passed in as `intents`),
tier 1 one model call that picks a skill (router.py) which then runs (skills/) once the
words hold an anchor for it (anchors.py), and tier 2
is "agent": nothing here answers it and the relay carries on as it always did. See README.md.

The relay loads this folder as the package "iris_brain" by path (see its load_brain), so
modules use relative imports."""

import os
import time

from . import anchors
from . import skills as skill_package
from .anchors import may_act
from .core import Context, Decline, Result, Routed, millis
from .models import Settings, build_clients
from .router import Router, load_memory

__all__ = [
    "Context",
    "Decline",
    "Result",
    "Routed",
    "default_router",
    "may_act",
    "reset",
    "route",
]

_state = {"router": None}


def default_router(env=None, local_ready=None):
    """The router built from the environment, made once and kept. `local_ready(model)` says
    whether the local model is already loaded; the local client is not called while it says
    no (see models.build_clients)."""
    if _state["router"] is None:
        env = os.environ if env is None else env
        settings = Settings(env)
        _state["router"] = Router(
            skill_package.load(),
            build_clients(settings, local_ready=local_ready),
            budget_s=settings.budget_s,
            break_s=settings.break_s,
            memory=load_memory(env),
        )
    return _state["router"]


def reset():
    """Forget the kept router (the settings are read again on the next request)."""
    _state["router"] = None


def agent_outcome(started, reason, model="-"):
    return Routed("agent", 2, model=model, ms=millis(started), reason=reason)


def route(
    text,
    origin="wake",
    focus=None,
    history=(),
    ctx=None,
    intents=None,
    router=None,
):
    """Decide who answers `text` and, for a skill, run it. Never raises.

    `intents` is the relay's iris_intents module: given, tier 0 (its `match`) runs first; the
    relay passes None, since it ran its patterns before asking. `history` is the recent
    exchanges as OpenAI message dicts, oldest first, work exchanges left out; `ctx` a Context
    (a default one is made); `router` a Router (default_router() by default). The Context
    also carries how the wake was heard (`weak`, `busy`): the model is told, and may answer
    "ignore" for speech that is not hers."""
    started = time.monotonic()
    try:
        found = intents.match(text, origin) if intents is not None else None
        if found is not None:
            return Routed(
                "intent", 0, skill=found.name, ms=millis(started), intent=found
            )
        ctx = ctx or Context(text, origin, focus)
        return tier_one(
            text,
            focus,
            history,
            ctx,
            router or default_router(),
            started,
            (origin, ctx.weak, ctx.busy),
        )
    except Exception as e:  # noqa: BLE001  # the brain must never break a request
        return agent_outcome(started, f"error {type(e).__name__}")


def tier_one(text, focus, history, ctx, router, started, heard=("wake", False, 0)):
    """The model picks; a skill is run once the words anchor it. `heard` is (origin, weak,
    busy)."""
    pick = router.pick(text, ctx.now(), focus, history, *heard)
    if pick.kind == "agent":
        return agent_outcome(started, pick.reason, pick.model)
    if pick.kind == "ignore":
        return Routed(
            "ignore", 1, model=pick.model, ms=millis(started), reason=pick.reason
        )
    if not anchors.anchored(pick.skill, pick.args, text, focus):
        return agent_outcome(started, "no anchor", pick.model)
    return run_skill(router, pick, ctx, started)


def run_skill(router, pick, ctx, started):
    """Run the skill `pick` names; the Routed for its Result, or an agent one when it
    declines or returns nothing usable."""
    try:
        result = router.skills[pick.skill].run(pick.args, ctx)
    except Decline:
        return agent_outcome(started, "declined", pick.model)
    except Exception as e:  # noqa: BLE001  # one skill's bug is one request's agent trip
        return agent_outcome(started, f"skill error {type(e).__name__}", pick.model)
    usable = isinstance(result, Result) and bool(result.text or result.intent)
    if not usable:
        return agent_outcome(started, "empty result", pick.model)
    return Routed(
        "skill",
        1,
        skill=pick.skill,
        model=pick.model,
        ms=millis(started),
        result=result,
    )
