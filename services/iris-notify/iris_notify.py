#!/usr/bin/env python3
"""iris-notify: proactive notices, spoken when the owner is home and posted to Matrix when
he is away.

    iris-notify tick                  one pass over every source (the iris-notify.timer runs this)
    iris-notify status [--json]       what is on, where a notice would go now, what waits
    iris-notify test KIND [--work]    send one sample notice through the real routing
                                      (KIND: meeting, alert, t3, wrap, weekly or speaker)
    iris-notify dry-run               a tick that writes nothing: prints what would be spoken
                                      or posted, and previews the wrap and the weekly summary

Sources (each can be switched off with IRIS_NOTIFY_<NAME>=0): meetings (a heads-up before
each calendar event), t3 (a T3 thread finished, failed or needs an answer), wrap (the
end-of-day counts, Matrix only), weekly (Iris this week, Matrix only), alerts (a new
firing infrastructure alert, read from alerts.jsonl) and speaker (the desk speaker went silent, is at risk
of going silent, or is audible again, Matrix only). Where a notice goes is decided in one
place, iris_notify_core.route: work content goes to the work room or nowhere, T3 results and
the summaries are Matrix only, and the rest is spoken only while he is home (or his voice
was heard in the last 2 hours with the presence unknown), outside quiet hours, at most one
announcement per 2 minutes. Settings are environment variables read from the environment
and then from ~/.config/iris/env; see "Notifications" in docs/voice-loop.md.
"""

import argparse
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import iris_notify_alerts as alerts
import iris_notify_core as core
import iris_notify_deps as deps_mod
import iris_notify_meetings as meetings
import iris_notify_speaker as speaker
import iris_notify_t3 as t3
import iris_notify_weekly as weekly
import iris_notify_wrap as wrap
from iris_notify_config import Config, load_env_file

KINDS = ("meeting", "alert", "t3", "wrap", "weekly", "speaker")
COLLECTORS = {
    "meetings": meetings.collect,
    "t3": t3.collect,
    "wrap": wrap.collect,
    "weekly": weekly.collect,
    "alerts": alerts.collect,
    "speaker": speaker.collect,
}


def load_config(environ=None, home=None):
    env = dict(os.environ if environ is None else environ)
    home = pathlib.Path(home) if home else pathlib.Path.home()
    load_env_file(home / ".config/iris/env", env)
    return Config(env, home)


def tick(cfg, deps, state):
    """One pass: collect from every enabled source, then deliver. Returns the actions."""
    if not cfg.enabled:
        return []
    new = []
    for name, collect in COLLECTORS.items():
        if not cfg.sources[name]:
            continue
        try:
            new += collect(cfg, deps, state)
        except Exception as err:  # noqa: BLE001  # one broken source must not stop the others
            core.log(f"source {name} failed: {type(err).__name__}: {err}")
    return core.flush(state, new, cfg, deps)


def sample(kind, cfg, deps, state, work=False):
    """The notice `test KIND` sends."""
    if kind == "wrap":
        return core.Notice("wrap", wrap.build(deps, state), work=work)
    if kind == "weekly":
        return core.Notice("weekly", weekly.build(cfg, deps), work=work)
    texts = {
        "meeting": "Test: a meeting starts in 15 minutes.",
        "alert": "Test alert: nothing is wrong.",
        "speaker": "Test: the speaker is silent.",
        "t3": "Test: a T3 thread finished.",
    }
    return core.Notice(kind, texts[kind], work=work)


def ago(now, then):
    if not then:
        return "never"
    minutes = int((now - then) // 60)
    return f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h ago"


def facts(cfg, deps, state):
    """Everything `status` shows, as a dict."""
    now, local = deps.clock.now(), deps.clock.local()
    presence, voice = core.presence_of(deps.presence(), now)
    probe = core.Notice("alert", "probe")
    target, why = core.route(probe, cfg, presence, voice, now, local)
    mt, tt = state.section("meetings"), state.section("t3")
    at = state.section("alerts")
    return {
        "enabled": cfg.enabled,
        "speaking": cfg.speak,
        "presence": presence,
        "last_voice": ago(now, voice) if voice else "never seen",
        "speakable_goes_to": target,
        "because": why,
        "quiet_now": core.in_quiet(local, cfg.quiet_from, cfg.quiet_to),
        "quiet_hours": "{:02d}:{:02d} to {:02d}:{:02d}".format(
            *cfg.quiet_from, *cfg.quiet_to
        ),
        "last_spoken": ago(now, state.data.get("last_spoken")),
        "waiting": len(state.queue),
        "work_room": "set" if deps.work_room() else "none: work notices are dropped",
        "sources": {name: {"on": cfg.sources[name]} for name in COLLECTORS},
        "calendar": {
            "status": mt.get("status", "not checked yet"),
            "checked": ago(now, mt.get("fetched")),
            "events": len(mt.get("events", [])),
        },
        "t3_tracking": len(tt.get("running", {})),
        "wrap_next": wrap.next_due(cfg, local).strftime("%a %H:%M"),
        "wrap_last": state.section("wrap").get("last_day", "never"),
        "weekly_next": weekly.next_due(cfg, local).strftime("%a %d %b %H:%M"),
        "weekly_last": state.section("weekly").get("last_week", "never"),
        "alerts_file": cfg.alerts_file.exists(),
        "alerts_open": len(at.get("open", [])),
        "speaker_silent": state.section("speaker").get("silent"),
        "speaker_risk": state.section("speaker").get("risk") is True,
    }


def speaker_line(silent, risk):
    """The speaker source's status text; a state this version does not know reads as unchecked."""
    if silent is True:
        return "silent now"
    if silent is False:
        return "audible, at risk of going silent" if risk else "audible"
    return "not checked yet"


def render_status(f):
    on = {True: "on", False: "off"}
    lines = [
        f"iris-notify: {on[f['enabled']]}, speaking {on[f['speaking']]}",
        f"presence: {f['presence']} (his voice: {f['last_voice']})",
        f"a speakable notice now goes to: {f['speakable_goes_to']} ({f['because']})",
        f"quiet hours {f['quiet_hours']}: {'in effect' if f['quiet_now'] else 'not now'}",
        f"last spoken: {f['last_spoken']}; waiting to be delivered: {f['waiting']}",
        f"work room: {f['work_room']}",
    ]
    for name, item in f["sources"].items():
        extra = {
            "meetings": f"calendar {f['calendar']['status']}, checked "
            f"{f['calendar']['checked']}, {f['calendar']['events']} event(s) cached",
            "t3": f"watching {f['t3_tracking']} running thread(s)",
            "wrap": f"next {f['wrap_next']}, last sent {f['wrap_last']}",
            "weekly": f"next {f['weekly_next']}, last sent {f['weekly_last']}",
            "speaker": speaker_line(f["speaker_silent"], f["speaker_risk"]),
            "alerts": (
                f"{f['alerts_open']} open"
                if f["alerts_file"]
                else "no alerts.jsonl (the alerts-log plugin is not installed)"
            ),
        }[name]
        lines.append(f"  {name:<9}{on[item['on']]:<4}{extra}")
    return "\n".join(lines)


def run_tick(cfg, deps):
    with core.locked(cfg.lock_file) as free:
        if not free:
            core.log("another tick is running; skipped")
            return 0
        state = core.State(cfg.state_file)
        actions = tick(cfg, deps, state)
        state.save()
    for action, kind, why in actions:
        core.log(f"{kind}: {action} ({why})")
    return 0


def run_dry(cfg, real):
    out = print
    deps = deps_mod.DryDeps(real, out)
    state = core.State(cfg.state_file).copy()
    out(render_status(facts(cfg, real, state)))
    out("")
    out("a tick now would:")
    actions = tick(cfg, deps, state)
    if not actions:
        out("  do nothing (no source has anything to say)")
    for action, kind, why in actions:
        out(f"  [{kind}] {action}: {why}")
    out("")
    out("the wrap (Matrix only), as it reads now:")
    out("  " + wrap.build(real, state))
    out("")
    out("the weekly summary (Matrix only), as it reads now:")
    for line in weekly.build(cfg, real).splitlines():
        out("  " + line)
    return 0


def run_test(cfg, deps, kind, work):
    with core.locked(cfg.lock_file) as free:
        if not free:
            print("another tick is running; try again in a minute", file=sys.stderr)
            return 1
        state = core.State(cfg.state_file)
        notice = sample(kind, cfg, deps, state, work)
        actions = core.flush(state, [notice], cfg, deps)
        state.save()
    for action, kind_, why in actions:
        print(f"{kind_}: {action} ({why})")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="iris-notify", description=__doc__.split("\n\n")[0]
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tick", help="one pass over every source")
    status = sub.add_parser("status", help="what is on and where a notice would go")
    status.add_argument("--json", action="store_true", help="print it as JSON")
    test = sub.add_parser("test", help="send one sample notice through the routing")
    test.add_argument("kind", choices=KINDS)
    test.add_argument(
        "--work", action="store_true", help="mark the sample as work content"
    )
    sub.add_parser("dry-run", help="a tick that writes nothing, with previews")
    return parser


def main(argv=None, cfg=None, deps=None):
    args = build_parser().parse_args(argv)
    cfg = cfg or load_config()
    deps = deps or deps_mod.Deps(cfg)
    if args.command == "tick":
        return run_tick(cfg, deps)
    if args.command == "test":
        return run_test(cfg, deps, args.kind, args.work)
    if args.command == "dry-run":
        return run_dry(cfg, deps)
    f = facts(cfg, deps, core.State(cfg.state_file))
    print(json.dumps(f, indent=2) if args.json else render_status(f))
    return 0


if __name__ == "__main__":
    sys.exit(main())
