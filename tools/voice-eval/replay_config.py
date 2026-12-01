#!/usr/bin/env python3
"""Resolve the settings replay.sh runs the listener with, from the unit file.

  replay_config.py <iris-listen.service> [<outdir>]

Prints one record per line, fields separated by the unit separator (U+001F; a tab would
be collapsed by `read` when a value is empty): `set NAME VALUE SOURCE` for a setting passed to the
listener and `skip NAME REASON` for a unit variable that is deliberately not passed. SOURCE is
`unit` (the unit file), `environment` (the caller's environment overrides the unit) or
`replay-only` (replay.sh sets it itself). Exit 2 with a message on stderr when the unit cannot
be read or does not run iris-listen the way this script expects.

The unit is the single source: every `Environment=NAME=value` line (`%h` is $HOME), plus the
speech-model directories and the keywords file named on the ExecStart line. A variable set in
the caller's environment overrides the unit value, for the names passed to the listener.
"""

import fnmatch
import os
import re
import shlex
import sys

SEP = "\x1f"

# Set by replay.sh whatever the unit says: no ducking, no mic watchdog, debug text in the
# events, and the spool inside the output directory.
REPLAY_ONLY = {"WAKE_DEBUG": "1", "DUCK": "0", "MIC_SILENT_S": "0"}

# Unit variables that are not passed, with the reason. Patterns match the whole name.
NOT_PASSED = [
    ("M", "only a shell variable of the ExecStart line, resolved here"),
    ("SRC", "the microphone source; the replay reads the WAV from stdin"),
    ("SPOOL_DIR", "replaced by <outdir>/spool"),
    ("SAVE_DIR", "would write wake samples into the live data directory"),
    ("MISS_DIR", "would write missed-wake clips into the live data directory"),
    ("ACK_WAV", "would play the acknowledgement sound"),
    ("ACK_SINK", "would play audio on the live speakers"),
    ("MIC_SILENT_S", "the replay has no microphone to go silent (set to 0)"),
    ("DUCK", "would turn the live music down (set to 0)"),
    ("WAKE_DEBUG", "the replay always sets it to 1 (adds ignored text to the events)"),
    ("*_DIR", "a directory the listener writes; the replay writes only to <outdir>"),
    ("*_WAV", "audio played on the live speakers"),
    ("*_SINK", "an audio output of the live machine"),
    ("*_CMD", "a command that acts on the live machine"),
    ("*_BIN", "a program that acts on the live machine"),
    ("*_ROOT", "a live data directory"),
    ("CORPUS_*", "would add to the speech corpus"),
    ("ENROLL_*", "would touch voice enrolment"),
    ("COHORT_*", "live speaker-check data"),
]


def fail(message):
    print(f"replay_config.py: {message}", file=sys.stderr)
    sys.exit(2)


def expand(text, home, extra=None):
    """Expand the systemd specifier %h (and %%) and, in an ExecStart word, $M or ${M}."""
    text = text.replace("%%", "\0").replace("%h", home)
    if "%" in text:
        fail(f"unsupported systemd specifier in {text!r}")
    for name, value in (extra or {}).items():
        text = text.replace("${" + name + "}", value).replace("$" + name, value)
    return text.replace("\0", "%")


def unit_environment(lines, home):
    """The unit's Environment= assignments in order (a later one wins), as a dict."""
    out = {}
    for line in lines:
        if not line.startswith("Environment="):
            continue
        for word in shlex.split(line[len("Environment=") :]):
            name, sep, value = word.partition("=")
            if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
                fail(f"cannot read the assignment {word!r}")
            out[name] = expand(value, home)
    return out


def unit_exec(lines, home, models):
    """(listener binary, keywords-spotter dir, keywords file, Parakeet dir) from ExecStart."""
    for line in lines:
        found = re.match(r"ExecStart=.*\bexec\s+(\S+)\s+(.*?)'?\s*$", line)
        if found:
            break
    else:
        fail(
            "no ExecStart line that ends in `exec <listener> <kws> <keywords> <model>`"
        )
    extra = {"M": models}
    args = [expand(w, home, extra) for w in shlex.split(found.group(2))]
    if len(args) != 3:
        fail(f"iris-listen takes 3 arguments on the ExecStart line, found {len(args)}")
    return (expand(found.group(1), home), *args)


def not_passed_reason(name):
    for pattern, reason in NOT_PASSED:
        if fnmatch.fnmatchcase(name, pattern):
            return reason
    return None


def rebase(value, unit_models, models):
    """A path under the unit's model directory moves with a MODELS override."""
    if unit_models and (value == unit_models or value.startswith(unit_models + "/")):
        return models + value[len(unit_models) :]
    return value


def read_settings(unit_path, outdir, environ, home):
    try:
        with open(unit_path, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f]
    except OSError as e:
        fail(f"cannot read the unit file {unit_path}: {e.strerror}")
    env = unit_environment(lines, home)
    unit_models = env.get("M")
    if unit_models is None:
        fail("the unit sets no M= (the model directory the ExecStart line uses)")
    models = environ.get("MODELS", unit_models)
    binary, kws_dir, keywords, parakeet = unit_exec(lines, home, models)

    settings = []  # (name, value, source)
    skipped = []
    for name, value, source in (
        ("IRIS_LISTEN_BIN", binary, "unit"),
        ("KWS_DIR", kws_dir, "unit"),
        ("KEYWORDS_FILE", keywords, "unit"),
        ("PARAKEET_DIR", parakeet, "unit"),
    ):
        if name in environ:
            value, source = environ[name], "environment"
        elif models != unit_models:
            source = "environment"  # moved by MODELS
        settings.append((name, value, source))
    for name, value in env.items():
        reason = not_passed_reason(name)
        if reason:
            skipped.append((name, reason))
            continue
        if name in environ:
            settings.append((name, environ[name], "environment"))
        elif models != unit_models and rebase(value, unit_models, models) != value:
            settings.append((name, rebase(value, unit_models, models), "environment"))
        else:
            settings.append((name, value, "unit"))
    for name, value in REPLAY_ONLY.items():
        settings.append((name, value, "replay-only"))
    settings.append(("SPOOL_DIR", os.path.join(outdir, "spool"), "replay-only"))
    return settings, skipped


def main(argv):
    if len(argv) not in (2, 3):
        fail("usage: replay_config.py <iris-listen.service> [<outdir>]")
    home = os.environ.get("HOME") or fail("HOME is not set")
    outdir = argv[2] if len(argv) == 3 else "<outdir>"
    settings, skipped = read_settings(argv[1], outdir, os.environ, home)
    for name, value, source in settings:
        if SEP in value or "\n" in value:
            fail(f"{name} has a newline or separator in its value")
        print(f"set{SEP}{name}{SEP}{value}{SEP}{source}")
    for name, reason in skipped:
        print(f"skip{SEP}{name}{SEP}{reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
