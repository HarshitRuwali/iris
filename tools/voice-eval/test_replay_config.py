"""Run: python3 -I tools/voice-eval/test_replay_config.py (from the repo root).

Checks that replay.sh takes its settings from the iris-listen unit file and nowhere else:
`replay.sh --print-config` against a fixture unit (every value distinct from the real one,
so a value copied into the script would show) and against the repository's real unit (the
model directory, vocabulary and hotword score must be the unit's own). Also checks the
isolation (nothing that plays audio or writes into the live data directories is passed), the
environment override, and one real replay with a stand-in listener that prints what it was
given. Needs neither the speech models nor the listener binary.
"""

import os
import pathlib
import re
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
REPLAY = HERE / "replay.sh"
REAL_UNIT = HERE.parent.parent / "deploy" / "voice" / "iris-listen.service"
RECORD = re.compile(r"^  ([A-Z_0-9]+)=(.*) \((unit|environment|replay-only)\)$")

FIXTURE_UNIT = """[Service]
Environment=WAKE_TEXT=1
Environment=SAVE_DIR=%h/live/samples
Environment=SPOOL_DIR=%h/live/spool
Environment=ACK_WAV=%h/live/ack
Environment=ACK_SINK=live-speakers
Environment=SRC=live-microphone
Environment=M=%h/fx/models
Environment=VAD_MODEL=%h/fx/models/vad-fixture.onnx
Environment=HOTWORDS_FILE=%h/fx/hotwords-fixture.txt
Environment=HOTWORDS_SCORE=7.5
Environment=BPE_VOCAB=%h/fx/fixture-model.bpe.vocab
Environment=MISS_DIR=%h/live/misses
Environment=NEW_TUNING_KNOB=31
Environment=CORPUS_DIR=%h/live/corpus
Environment=SOLOIST_BIN=%h/live/soloist
Environment=MIC_SILENT_S=10
ExecStart=/bin/bash -c 'set -o pipefail; pw-record --target "$SRC" - | exec %h/fx/bin/fixture-listen "$M/kws-fixture" %h/fx/keywords-fixture.txt "$M/fixture-model-dir"'
"""

NOT_PASSED = ("M", "SRC", "SPOOL_DIR", "SAVE_DIR", "MISS_DIR") + (
    "ACK_WAV",
    "ACK_SINK",
    "CORPUS_DIR",
    "SOLOIST_BIN",
)


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def replay(args, home, extra_env=None, **kw):
    """Run replay.sh with a clean environment (HOME and PATH, then `extra_env`)."""
    env = {"PATH": os.environ["PATH"], "HOME": str(home), **(extra_env or {})}
    return subprocess.run(
        ["bash", str(REPLAY), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        **kw,
    )


def config(home, unit, extra_env=None):
    """`replay.sh --print-config` as ({name: (value, source)}, [not passed names])."""
    env = {"IRIS_LISTEN_UNIT": str(unit), **(extra_env or {})}
    done = replay(["--print-config"], home, env)
    check(
        done.returncode == 0, f"--print-config exited {done.returncode}: {done.stderr}"
    )
    passed, skipped, in_skipped = {}, [], False
    for line in done.stdout.splitlines():
        if line.startswith("unit variables not passed"):
            in_skipped = True
        elif in_skipped:
            skipped.append(line.strip().split(":")[0])
        elif found := RECORD.match(line):
            passed[found[1]] = (found[2], found[3])
    check(passed, f"no settings in the output: {done.stdout!r}")
    return passed, skipped


def test_fixture_unit(home, unit):
    passed, skipped = config(home, unit)
    models = f"{home}/fx/models"
    want = {
        "PARAKEET_DIR": f"{models}/fixture-model-dir",
        "KWS_DIR": f"{models}/kws-fixture",
        "KEYWORDS_FILE": f"{home}/fx/keywords-fixture.txt",
        "IRIS_LISTEN_BIN": f"{home}/fx/bin/fixture-listen",
        "VAD_MODEL": f"{models}/vad-fixture.onnx",
        "HOTWORDS_FILE": f"{home}/fx/hotwords-fixture.txt",
        "HOTWORDS_SCORE": "7.5",
        "BPE_VOCAB": f"{home}/fx/fixture-model.bpe.vocab",
        "NEW_TUNING_KNOB": "31",
        "WAKE_TEXT": "1",
    }
    for name, value in want.items():
        check(passed.get(name) == (value, "unit"), f"{name}: {passed.get(name)}")
    for name in NOT_PASSED:
        check(name not in passed or name == "SPOOL_DIR", f"{name} was passed: {passed}")
        check(name in skipped, f"{name} is not listed as not passed: {skipped}")
    check(
        passed["SPOOL_DIR"] == ("<outdir>/spool", "replay-only"),
        "spool is the replay's",
    )
    for name, value in (("WAKE_DEBUG", "1"), ("DUCK", "0"), ("MIC_SILENT_S", "0")):
        check(passed.get(name) == (value, "replay-only"), f"{name}: {passed.get(name)}")


def test_environment_overrides(home, unit):
    extra = {"HOTWORDS_SCORE": "1.25", "NEW_TUNING_KNOB": "", "SAVE_DIR": "/elsewhere"}
    passed, _ = config(home, unit, extra)
    check(passed["HOTWORDS_SCORE"] == ("1.25", "environment"), "score override")
    check(passed["NEW_TUNING_KNOB"] == ("", "environment"), "an empty override counts")
    check(passed["BPE_VOCAB"][1] == "unit", "an unset variable stays the unit's")
    check("SAVE_DIR" not in passed, "a live directory cannot be switched on by env")
    passed, _ = config(home, unit, {"MODELS": "/m", "PARAKEET_DIR": "/p"})
    check(passed["PARAKEET_DIR"] == ("/p", "environment"), "dir override")
    check(passed["KWS_DIR"] == ("/m/kws-fixture", "environment"), "MODELS moves kws")
    check(passed["VAD_MODEL"] == ("/m/vad-fixture.onnx", "environment"), "and the VAD")
    check(
        passed["HOTWORDS_FILE"][1] == "unit",
        "a path outside the models stays the unit's",
    )


def parse_real(text, home):
    """What the real unit says, read here independently of replay_config.py."""
    got = dict(re.findall(r"^Environment=([A-Z_0-9]+)=(.*)$", text, re.MULTILINE))
    last = re.search(r"exec \S+ (.*)'$", text, re.MULTILINE)[1].split()
    models = got["M"].replace("%h", str(home))
    return got, [
        w.strip('"').replace("%h", str(home)).replace("$M", models) for w in last
    ]


def test_real_unit(home):
    text = REAL_UNIT.read_text(encoding="utf-8")
    got, args = parse_real(text, home)
    passed, skipped = config(home, REAL_UNIT)  # IRIS_LISTEN_UNIT set to the real unit
    default, _ = config_default(home)
    check(default == passed, "the default unit file is the repository's copy")
    check(passed["KWS_DIR"] == (args[0], "unit"), f"{passed['KWS_DIR']}")
    check(passed["KEYWORDS_FILE"] == (args[1], "unit"), f"{passed['KEYWORDS_FILE']}")
    check(passed["PARAKEET_DIR"] == (args[2], "unit"), f"{passed['PARAKEET_DIR']}")
    vocab = got["BPE_VOCAB"].replace("%h", str(home))
    check(passed["BPE_VOCAB"] == (vocab, "unit"), f"{passed['BPE_VOCAB']}")
    check(
        passed["HOTWORDS_SCORE"] == (got["HOTWORDS_SCORE"], "unit"),
        f"{passed['HOTWORDS_SCORE']} against {got['HOTWORDS_SCORE']}",
    )
    # The values the replay measured before it read the unit must not be there.
    for old in ("parakeet-tdt-0.6b-v3",):
        check(old not in passed["PARAKEET_DIR"][0], "the old model directory")
        check(old not in passed["BPE_VOCAB"][0], "the old vocabulary")
    # Every tuning value of the unit reaches the listener unless it is a live resource.
    for name, value in got.items():
        if name in ("SPOOL_DIR", "MIC_SILENT_S"):
            check(passed[name][1] == "replay-only" and name in skipped, f"{name}")
        elif name in passed:
            check(passed[name][1] == "unit", f"{name} source")
            check(passed[name][0] == value.replace("%h", str(home)), f"{name} value")
        else:
            check(name in skipped, f"{name} is neither passed nor listed as skipped")
    for name in ("SAVE_DIR", "ACK_WAV", "MISS_DIR", "M"):
        check(name in skipped and name not in passed, f"{name} must not be passed")
    # The devices come from ~/.config/iris/env, not from the unit: the replay never sees them.
    for name in ("ACK_SINK", "SRC", "IRIS_SINK"):
        check(name not in passed, f"{name} must not be passed")
    check(
        passed["SPOOL_DIR"][1] == "replay-only" and "ack" not in passed["SPOOL_DIR"][0],
        "spool",
    )


def config_default(home):
    """--print-config with no IRIS_LISTEN_UNIT: the unit file it reads by default."""
    done = replay(["--print-config"], home)
    check(done.returncode == 0, f"default --print-config: {done.stderr}")
    check(
        f"unit file: {REPLAY.parent}/../../deploy/voice/iris-listen.service"
        in done.stdout,
        done.stdout,
    )
    passed = {
        m[1]: (m[2], m[3]) for ln in done.stdout.splitlines() if (m := RECORD.match(ln))
    }
    return passed, done.stdout


def test_a_bad_unit_is_refused(home):
    bad = pathlib.Path(home) / "bad.service"
    bad.write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    done = replay(["--print-config"], home, {"IRIS_LISTEN_UNIT": str(bad)})
    check(done.returncode == 2 and "replay_config.py" in done.stderr, f"{done}")
    done = replay(["--print-config"], home, {"IRIS_LISTEN_UNIT": str(home / "none")})
    check(done.returncode == 2 and "cannot read" in done.stderr, f"{done}")
    done = replay(["--print-config", "extra"], home)
    check(done.returncode == 2, "--print-config takes no arguments")


FAKE_LISTENER = """#!/bin/sh
echo "ARGS $*"
env | sort | sed 's/^/ENV /'
cat >/dev/null
"""


def test_a_replay_runs_the_listener_as_the_unit_says(home, unit):
    fx = pathlib.Path(home) / "fx"
    (fx / "bin").mkdir(parents=True)
    (fx / "models" / "kws-fixture").mkdir(parents=True)
    (fx / "models" / "fixture-model-dir").mkdir()
    for name in (
        "models/vad-fixture.onnx",
        "hotwords-fixture.txt",
        "fixture-model.bpe.vocab",
        "keywords-fixture.txt",
    ):
        (fx / name).write_text("x", encoding="utf-8")
    fake = fx / "bin" / "fixture-listen"
    fake.write_text(FAKE_LISTENER, encoding="utf-8")
    fake.chmod(0o755)
    wav = pathlib.Path(home) / "in.wav"
    header = (
        b"RIFF" + (36).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
    )
    header += (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
    header += (16000).to_bytes(4, "little") + (32000).to_bytes(4, "little")
    header += (
        (2).to_bytes(2, "little")
        + (16).to_bytes(2, "little")
        + b"data"
        + (0).to_bytes(4, "little")
    )
    wav.write_bytes(header)
    out = pathlib.Path(home) / "out"
    done = replay(
        [str(wav), str(out)],
        home,
        {"IRIS_LISTEN_UNIT": str(unit), "SAVE_DIR": "/elsewhere"},
    )
    check(done.returncode == 0, f"replay exited {done.returncode}: {done.stderr}")
    events = (out / "events.log").read_text(encoding="utf-8").splitlines()
    args = next(ln for ln in events if ln.startswith("ARGS "))[5:].split()
    check(
        args
        == [
            f"{fx}/models/kws-fixture",
            f"{fx}/keywords-fixture.txt",
            f"{fx}/models/fixture-model-dir",
        ],
        f"listener arguments: {args}",
    )
    seen = dict(ln[4:].split("=", 1) for ln in events if ln.startswith("ENV "))
    check(
        seen["HOTWORDS_SCORE"] == "7.5", f"HOTWORDS_SCORE {seen.get('HOTWORDS_SCORE')}"
    )
    check(
        seen["BPE_VOCAB"] == f"{fx}/fixture-model.bpe.vocab",
        "BPE_VOCAB reached the listener",
    )
    check(
        seen["NEW_TUNING_KNOB"] == "31",
        "a variable the script never heard of reached it",
    )
    check(
        seen["SPOOL_DIR"] == f"{out}/spool" and (out / "spool").is_dir(),
        "spool in outdir",
    )
    check(
        (seen["DUCK"], seen["MIC_SILENT_S"], seen["WAKE_DEBUG"]) == ("0", "0", "1"),
        "replay-only",
    )
    for name in (
        *NOT_PASSED,
        "IRIS_LISTEN_BIN",
        "KWS_DIR",
        "PARAKEET_DIR",
        "KEYWORDS_FILE",
    ):
        if name != "SPOOL_DIR":
            check(name not in seen, f"{name} reached the listener: {seen.get(name)}")
    check(seen.get("HOME") == str(home), "HOME is passed")
    check(
        set(seen)
        <= {
            "PATH",
            "HOME",
            "PWD",
            "SHLVL",
            "_",
            "WAKE_TEXT",
            "VAD_MODEL",
            "HOTWORDS_FILE",
            "HOTWORDS_SCORE",
            "BPE_VOCAB",
            "NEW_TUNING_KNOB",
            "SPOOL_DIR",
            "WAKE_DEBUG",
            "DUCK",
            "MIC_SILENT_S",
            "OLDPWD",
        },
        f"unexpected variables: {sorted(seen)}",
    )


with tempfile.TemporaryDirectory(prefix="iris-replay-test-") as tmp:
    home = pathlib.Path(tmp)
    unit = home / "fixture.service"
    unit.write_text(FIXTURE_UNIT, encoding="utf-8")
    test_fixture_unit(home, unit)
    test_environment_overrides(home, unit)
    test_real_unit(home)
    test_a_bad_unit_is_refused(home)
    test_a_replay_runs_the_listener_as_the_unit_says(home, unit)
print("ok: replay.sh reads its settings from the unit file", file=sys.stdout)
