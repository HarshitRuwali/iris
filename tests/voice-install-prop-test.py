#!/usr/bin/env python3
"""Property of the recogniser name that deploy/voice/components/listen.sh (run by install.sh)
and tests/docs-consistency-test.sh read from the iris-listen unit.

Both files hold the same `asr_name=` line. Cut out of each and run in bash against generated
unit files (comments, Environment= lines and ExecStart= lines that name speech models), it must
return the last model name on an ExecStart= line and nothing from any other line, and the two
copies must agree. Run: python3 -I tests/voice-install-prop-test.py
"""

import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "tests")]
from prop import forall

FILES = (
    ROOT / "deploy/voice/components/listen.sh",
    ROOT / "tests/docs-consistency-test.sh",
)
NAME = re.compile(r"sherpa-onnx-nemo-parakeet-[A-Za-z0-9._-]*")
MODELS = (
    "sherpa-onnx-nemo-parakeet-unified-en-0.6b-int8-non-streaming",
    "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
    "sherpa-onnx-nemo-parakeet_tdt_ctc-110m-en-int8",
)


def asr_line(path):
    found = [
        ln.strip()
        for ln in path.read_text().splitlines()
        if ln.strip().startswith('asr_name="$(')
    ]
    assert len(found) == 1, f"{path} has {len(found)} asr_name= lines"
    return found[0]


def gen_unit(rng):
    lines = ["[Unit]", "Description=voice"]
    for _ in range(rng.randrange(1, 8)):
        model = rng.choice(MODELS)
        kind = rng.choice(("comment", "env", "exec", "exec", "doc", "execq"))
        lines.append(
            {
                "comment": f"# the old model was {model}",
                "env": f"Environment=OLD_MODEL=%h/models/{model}",
                "exec": f"ExecStart=/bin/bash -c 'exec %h/bin/listen \"$M/{model}\"'",
                "execq": f'ExecStart=/bin/bash -c \'x | exec %h/bin/listen "$M/kws" kw.txt "$M/{model}"\'',
                "doc": f"Documentation=https://example.org/{model}",
            }[kind]
        )
    return "\n".join(lines) + "\n"


def check(unit_text):
    with tempfile.TemporaryDirectory() as tmp:
        unit = pathlib.Path(tmp) / "iris-listen.service"
        unit.write_text(unit_text)
        wanted = [
            m
            for ln in unit_text.splitlines()
            if ln.startswith("ExecStart=")
            for m in NAME.findall(ln)
        ]
        results = []
        for path in FILES:
            script = f'unit="{unit}"\n{asr_line(path)}\nprintf "%s" "$asr_name"\n'
            done = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            results.append(done.stdout)
        assert results[0] == results[1], (
            f"the installer and the docs check disagree: {results}"
        )
        assert results[0] == (wanted[-1] if wanted else ""), (results[0], wanted)


class RecogniserNameTest(unittest.TestCase):
    def test_the_model_name_comes_from_the_execstart_line_only_in_both_places(self):
        """For every unit text: the last name on an ExecStart= line, never one from a comment."""
        forall(gen_unit, check, cases=80)


if __name__ == "__main__":
    unittest.main()
