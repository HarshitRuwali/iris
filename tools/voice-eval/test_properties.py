"""Properties of the voice-eval tools: the replay uses the unit's settings, and the score
counts a wake only when the listener woke.

Run: python3 -I tools/voice-eval/test_properties.py (prop.py explains the seed).
Text fixtures only: no audio, no model, no listener binary. The one replay.sh run per case
uses a stand-in listener in a temporary HOME.
"""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path[:0] = [str(HERE)]
from prop import forall

spec = importlib.util.spec_from_file_location(
    "replay_config", HERE / "replay_config.py"
)
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)
import score
from test_score import SCRIPT, bare_wake, follow, ignored, session_line, wake

# --- 89e16a3: every unit setting reaches the listener, or is named as not passed ---------

PASSED = (
    "WAKE_TEXT",
    "HOTWORDS_SCORE",
    "HOTWORDS_FILE",
    "BPE_VOCAB",
    "VAD_MODEL",
    "KWS_MODE",
    "DISPATCH_S",
    "HEARD_MAX_WORDS",
    "HEARD_MAX_S",
    "NEW_KNOB",
    "TUNING_9",
)
BLOCKED = (
    "SAVE_DIR",
    "SPOOL_DIR",
    "ACK_WAV",
    "ACK_SINK",
    "SRC",
    "MISS_DIR",
    "MIC_SILENT_S",
    "DUCK",
    "WAKE_DEBUG",
    "CORPUS_DIR",
    "SOLOIST_BIN",
    "FOO_DIR",
    "X_WAV",
    "Y_SINK",
    "Z_CMD",
    "Q_ROOT",
    "CORPUS_X",
    "ENROLL_X",
    "COHORT_X",
)
HOME = "/home/test"
MODELS = "%h/fx/models"


def blocked(name):
    """The isolation rule, written out by category (not by the script's own pattern list)."""
    if name in (
        "M",
        "SRC",
        "SPOOL_DIR",
        "SAVE_DIR",
        "MISS_DIR",
        "ACK_WAV",
        "ACK_SINK",
        "MIC_SILENT_S",
        "DUCK",
        "WAKE_DEBUG",
    ):
        return True
    return name.endswith(
        ("_DIR", "_WAV", "_SINK", "_CMD", "_BIN", "_ROOT")
    ) or name.startswith(("CORPUS_", "ENROLL_", "COHORT_"))


def gen_unit(rng):
    names = rng.sample(PASSED, rng.randrange(1, 7)) + rng.sample(
        BLOCKED, rng.randrange(0, 6)
    )
    values = {
        n: rng.choice(("1", "7.5", "%h/data/x", f"{MODELS}/file.onnx", "two words", ""))
        for n in names
    }
    environ = {
        n: rng.choice(("env-value", ""))
        for n in rng.sample(PASSED + BLOCKED, rng.randrange(0, 4))
    }
    if rng.random() < 0.3:
        environ["MODELS"] = "/other/models"
    return values, environ


def unit_text(values):
    lines = ["[Service]", f"Environment=M={MODELS}"]
    for name, value in values.items():
        lines.append(
            f'Environment={name}="{value}"'
            if " " in value
            else f"Environment={name}={value}"
        )
    lines.append(
        'ExecStart=/bin/bash -c \'set -o pipefail; rec - | exec %h/bin/listen "$M/kws" %h/kw.txt "$M/model"\''
    )
    return "\n".join(lines) + "\n"


def check_unit_values(values, environ, passed, skipped_names):
    """Every unit variable is passed with the right value and source, or listed as not passed."""
    models = environ.get("MODELS", MODELS.replace("%h", HOME))
    unit_models = MODELS.replace("%h", HOME)
    for name, raw in values.items():
        value = raw.replace("%h", HOME)
        if blocked(name):
            assert name in skipped_names, (
                f"{name} is neither passed nor listed as skipped"
            )
            assert (
                name not in passed or name in rc.REPLAY_ONLY or name == "SPOOL_DIR"
            ), f"{name} leaked into the listener"
            continue
        assert name not in skipped_names and name in passed, (
            f"{name} from the unit never reached the listener"
        )
        if name in environ:
            assert passed[name] == (environ[name], "environment")
        elif models != unit_models and value.startswith(unit_models + "/"):
            assert passed[name] == (models + value[len(unit_models) :], "environment")
        else:
            assert passed[name] == (value, "unit"), (name, passed[name])


def check_settings(case):
    values, environ = case
    with tempfile.TemporaryDirectory() as tmp:
        unit = pathlib.Path(tmp) / "unit.service"
        unit.write_text(unit_text(values))
        settings, skipped = rc.read_settings(str(unit), "/out", environ, HOME)
    passed = {}
    for name, value, source in settings:
        assert name not in passed, f"{name} passed twice"
        passed[name] = (value, source)
    check_unit_values(values, environ, passed, {name for name, _reason in skipped})
    for name, value in (("WAKE_DEBUG", "1"), ("DUCK", "0"), ("MIC_SILENT_S", "0")):
        assert passed[name] == (value, "replay-only"), (
            f"{name} is the unit's, not the replay's"
        )
    assert passed["SPOOL_DIR"] == ("/out/spool", "replay-only")
    for name in environ:
        if blocked(name) and name not in values:
            assert (
                name not in passed or name in rc.REPLAY_ONLY or name == "SPOOL_DIR"
            ), "environment switched a live setting on"


class ReplaySettingsTest(unittest.TestCase):
    def test_every_unit_setting_is_passed_with_its_value_or_listed_as_not_passed(self):
        """For every unit file and environment: settings partition, overrides win, replay-only fixed."""
        forall(gen_unit, check_settings, cases=300)

    def test_the_real_unit_hands_its_model_vocabulary_and_hotword_score_to_the_listener(
        self,
    ):
        real = HERE.parent.parent / "deploy" / "voice" / "iris-listen.service"
        settings, _ = rc.read_settings(str(real), "/out", {}, HOME)
        got = {name: value for name, value, source in settings if source == "unit"}
        text = real.read_text()
        for line in text.splitlines():
            if line.startswith("Environment=") and "=" in line[12:]:
                name, value = line[12:].split("=", 1)
                if not blocked(name):
                    assert got.get(name) == value.strip('"').replace("%h", HOME), name


# --- 89e16a3 / c86fd65: the replay runs the listener at low priority ----------------------

STAND_IN = '#!/bin/sh\necho "NICE=$(nice)"\n'
IONICE = '#!/bin/sh\necho "$@" >>"$IONICE_LOG"\nshift\nexec "$@"\n'


def gen_priority(rng):
    return rng.choice((0, 1, 4)), rng.random() < 0.5


def check_priority(case):
    base_nice, with_ionice = case
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "bin").mkdir()
        for tool in (
            "bash",
            "python3",
            "head",
            "tail",
            "sed",
            "tr",
            "wc",
            "mkdir",
            "chmod",
            "env",
            "nice",
            "dirname",
            "cat",
            "sh",
            "basename",
        ):
            found = shutil.which(tool)
            if found:
                (root / "bin" / tool).symlink_to(found)
        if with_ionice:
            (root / "bin/ionice").write_text(IONICE)
            (root / "bin/ionice").chmod(0o755)
        (root / "fx/bin").mkdir(parents=True)
        (root / "fx/m/kws").mkdir(parents=True)
        (root / "fx/m/model").mkdir()
        (root / "fx/kw.txt").write_text("x")
        (root / "fx/bin/listen").write_text(STAND_IN)
        (root / "fx/bin/listen").chmod(0o755)
        unit = root / "u.service"
        unit.write_text(
            '[Service]\nEnvironment=M=%h/fx/m\nExecStart=/bin/bash -c \'x | exec %h/fx/bin/listen "$M/kws" %h/fx/kw.txt "$M/model"\'\n'
        )
        wav = root / "in.wav"
        header = (
            b"RIFF"
            + (36).to_bytes(4, "little")
            + b"WAVEfmt "
            + (16).to_bytes(4, "little")
        )
        header += (
            (1).to_bytes(2, "little") * 2
            + (16000).to_bytes(4, "little")
            + (32000).to_bytes(4, "little")
        )
        header += (
            (2).to_bytes(2, "little")
            + (16).to_bytes(2, "little")
            + b"data"
            + (0).to_bytes(4, "little")
        )
        wav.write_bytes(header)
        env = {
            "PATH": str(root / "bin"),
            "HOME": str(root),
            "IRIS_LISTEN_UNIT": str(unit),
            "IONICE_LOG": str(root / "ionice.log"),
        }
        out = root / "out"
        done = subprocess.run(
            ["bash", str(HERE / "replay.sh"), str(wav), str(out)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            preexec_fn=lambda: os.nice(base_nice),
        )
        assert done.returncode == 0, done.stderr
        nice = int((out / "events.log").read_text().split("NICE=")[1].split()[0])
        assert nice == min(19, os.nice(0) + base_nice + 15), (nice, base_nice)
        log = root / "ionice.log"
        assert log.exists() == with_ionice
        if with_ionice:
            assert log.read_text().split()[0:2] == ["-c3", "nice"], log.read_text()


class ReplayPriorityTest(unittest.TestCase):
    def test_the_listener_runs_at_nice_15_or_lower_priority_and_idle_io_when_possible(
        self,
    ):
        """For every caller niceness and with or without ionice: priority never above nice 15."""
        forall(gen_priority, check_priority, cases=8)


# --- c86fd65: the score counts a wake only when the listener woke ------------------------

COMMANDS = {
    2: "what time is it",
    4: "pause the music",
    7: "what is the weather in Pune tomorrow",
    8: "set a timer for 10 minutes",
}
QUIET = {
    1: "Okay, starting the reading test now.",
    3: "I told my friend about Iris and he wants the same setup.",
    5: "Yesterday I fixed the dashboards for the home lab.",
}


def gen_take(rng):
    fates = {i: rng.choice(("woke", "woke", "followed", "missed")) for i in COMMANDS}
    fates.update({i: rng.choice(("quiet", "quiet", "falsewake")) for i in QUIET})
    ideals = {i: rng.choice((None, "same", "other")) for i in (*COMMANDS, 6)}
    return fates, ideals


def take_events(fates):
    events, t = ["READY threshold=0.25 score=1 stem=x kws_mode=shadow"], 3
    for line in range(1, 9):
        t += 6
        if line == 6:
            events += [
                bare_wake(t),
                follow(t + 3, "Next song."),
                session_line(t + 4, "Next song.", bare=True),
            ]
        elif line in QUIET:
            text = QUIET[line]
            events += (
                [wake(t, text), session_line(t + 1, text)]
                if fates[line] == "falsewake"
                else [ignored(t, text)]
            )
        else:
            cmd, fate = COMMANDS[line], fates[line]
            if fate == "woke":
                events += [wake(t, cmd), session_line(t + 1, cmd)]
            elif fate == "followed":
                events.append(follow(t, cmd))
            else:
                events.append(ignored(t, f"Iris, {cmd}."))
    return [*events, "EOF"]


def check_score(case):
    fates, ideals = case
    script = []
    for row in SCRIPT:
        row = dict(row)
        kind = ideals.get(row["id"])
        if kind:
            row["ideal"] = row["expect"] if kind == "same" else "no_such_intent"
        script.append(row)
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        (root / "out").mkdir()
        (root / "script.jsonl").write_text(
            "\n".join(json.dumps(r) for r in script) + "\n"
        )
        (root / "out/events.log").write_text("\n".join(take_events(fates)) + "\n")
        res = score.score(root / "script.jsonl", root / "out")
    rows = {r["id"]: r for r in res["rows"]}
    expected = {1: "ignored", 3: "ignored", 5: "ignored", 6: "woke"}
    for line, fate in fates.items():
        expected[line] = {
            "woke": "woke",
            "followed": "followed",
            "missed": "ignored",
            "quiet": "ignored",
            "falsewake": "woke",
        }[fate]
    assert {i: r["outcome"] for i, r in rows.items()} == expected
    woke = sorted(i for i in COMMANDS if fates[i] == "woke") + [6]
    assert res["wake"]["woke"] == len(woke), (
        "a followed or missed line counted as a wake"
    )
    assert res["wake"]["recall"] == round(len(woke) / 5, 4)
    assert res["wake"]["missed"] == [i for i in (2, 4, 6, 7, 8) if i not in woke]
    assert res["false_wakes"]["ids"] == [i for i in QUIET if fates[i] == "falsewake"]
    assert res["intent"]["scored"] == len(woke) and res["intent"]["correct"] == len(
        woke
    )
    with_ideal = [i for i in woke if ideals.get(i)]
    assert res["intent"]["ideal_scored"] == len(with_ideal), "ideal scoring was dropped"
    assert res["intent"]["ideal_correct"] == len(
        [i for i in with_ideal if ideals[i] == "same"]
    )


class ScoreTest(unittest.TestCase):
    def test_wake_and_ideal_counts_follow_what_the_listener_did(self):
        """For every mix of woke, followed, missed and false wakes: recall and ideal counts hold."""
        forall(gen_take, check_score, cases=150)


if __name__ == "__main__":
    unittest.main()
