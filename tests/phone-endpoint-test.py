#!/usr/bin/env python3
"""The phone endpoint against the repository: the recogniser settings it reads out of
deploy/voice/iris-listen.service are the ones the listener runs with, the relay component
installs the endpoint (and its token command), and the docs name every setting, limit,
status code and command the code has. The endpoint's own behaviour is tested in
services/iris-voice-relay/tests/test_phone.py; this file is here because code under
services/ may not read deploy/ or docs/ (tests/layout-test.sh).
Run: python3 -I tests/phone-endpoint-test.py (from anywhere). Starts nothing, reads only
files of this checkout."""

import contextlib
import importlib.util
import io
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
RELAY = ROOT / "services/iris-voice-relay"
DOCS = ROOT / "docs/voice"
UNIT = ROOT / "deploy/voice/iris-listen.service"


def check(ok, what):
    if not ok:
        raise SystemExit(f"FAIL {what}")


def load(name):
    spec = importlib.util.spec_from_file_location(name, RELAY / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


p = load("iris_phone")


def run_cli(*argv):
    with (
        contextlib.redirect_stdout(io.StringIO()),
        contextlib.redirect_stderr(io.StringIO()),
    ):
        return p.main(list(argv))


def test_the_listener_unit_gives_the_recogniser_settings():
    """The unit as it is in deploy/voice: the model directory is the listener's third
    argument and the hotword settings are its Environment lines."""
    text = UNIT.read_text()
    model, settings = p.parse_unit(text)
    check(model and "$" not in model and "%" not in model, f"{model}")
    check(pathlib.Path(model).name in text, "the model directory is not the unit's")
    check(
        "kws" not in model and pathlib.Path(model).name.startswith("sherpa-onnx"),
        f"{model}: not the recogniser",
    )
    check(set(settings) == set(p.LISTEN_ENV_KEYS), f"{settings}")
    home = str(p.HOME)
    for key, value in settings.items():
        check("%" not in value, f"{key}: %h left in {value}")
        written = f"Environment={key}={value.replace(home, '%h')}"
        check(written in text, f"{key} does not come from the unit: {written}")


def test_the_override_reads_the_checkouts_unit_and_wins_over_the_installed_one():
    import os

    saved = dict(os.environ)
    try:
        os.environ.pop("IRIS_PHONE_PARAKEET", None)
        os.environ["IRIS_LISTEN_UNIT"] = str(UNIT)
        model, settings = p.recogniser_settings(p.unit_candidates()[:1])
        check(model == p.parse_unit(UNIT.read_text())[0], f"{model}")
        check(settings["HOTWORDS_SCORE"], "no score")
    finally:
        os.environ.clear()
        os.environ.update(saved)


def test_the_relay_component_installs_the_endpoint_and_its_command():
    text = (ROOT / "deploy/voice/components/relay.sh").read_text()
    check("$r/iris_phone.py bin/iris_phone.py" in text, "the module beside the relay")
    check("$r/iris_phone.py bin/iris-phone" in text, "the iris-phone command")
    check(
        re.search(r'"0644 \$r/iris_phone\.py bin/iris_phone\.py"', text), "module mode"
    )
    check(re.search(r'"0755 \$r/iris_phone\.py bin/iris-phone"', text), "command mode")
    check((RELAY / "iris_phone.py").is_file(), "the source file")


def test_the_docs_name_every_setting_and_limit_the_code_has():
    page = (DOCS / "phone.md").read_text()
    config = (DOCS / "config/iris-voice-relay.md").read_text()
    code = (RELAY / "iris_phone.py").read_text()
    names = set(re.findall(r'environ\.get\(\s*"(IRIS_[A-Z_]+)"', code))
    expected = {"IRIS_PHONE_PORT", "IRIS_PHONE_TOKENS", "IRIS_LISTEN_BIN"}
    expected |= {"IRIS_PHONE_PARAKEET", "IRIS_LISTEN_UNIT"}
    check(expected <= names, f"{names}")
    for name in sorted(names):
        check(
            f"`{name}`" in config, f"{name} is read by the code, not in the config page"
        )
    check("IRIS_PHONE_BIND" not in code + page + config, "a bind setting is documented")
    for key in p.LISTEN_ENV_KEYS:
        check(key in page, f"{key} is not in the phone page")
    check(
        f"{p.BODY_MAX:,}" in page, "the body limit in the phone page is not the code's"
    )
    for status in (400, 401, 404, 408, 411, 413, 415, 500, 503):
        check(f"| {status} |" in page, f"status {status} is not in the phone page")
    for command in ("add", "list", "revoke"):
        check(
            f"`iris-phone {command}" in page, f"iris-phone {command} is not documented"
        )
        check(run_cli(command, "--help") == 0, f"iris-phone {command} has no parser")
    check("(phone.md)" in (DOCS / "index.md").read_text(), "not linked from the index")
    check(
        "voice/phone.md" in (ROOT / "docs/voice-loop.md").read_text(), "old-name index"
    )
    check("phone.md" in (DOCS / "pieces.md").read_text(), "not in the pieces table")


TESTS = [t for name, t in sorted(globals().items()) if name.startswith("test_")]
for test in TESTS:
    test()
print("ok: the phone endpoint's recogniser settings, install lines and docs")
