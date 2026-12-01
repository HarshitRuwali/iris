#!/usr/bin/env bash
# The lamp's names live in four places that must agree: the lamp's own tables
# (services/iris-lamp/iris_lamp.py), the relay's voice vocabulary
# (services/iris-voice-relay/iris_intents.py), the listener's copy
# (services/iris-listen/src/intents.rs) and the docs and Hermes skill that name them. Standard
# library only. Prints one "FAIL <check>: <message>" line per problem and exits 1, or prints
# "lamp vocab ok".
#   a. every relay look resolves to a lamp look, every lamp look can be said (itself or an
#      alias), and "dim" stays out of the relay list ("lamp dim" is a request for dimmer)
#   b. the relay's party modes are the lamp's party modes
#   c. the listener's LOOKS, NIGHT_LOOKS and PARTY_MODES are the relay's (NIGHT_LOOKS is the
#      subset the relay's "<look> light" pattern names)
#   d. docs/voice/lamp.md has a table row for every look (brightness and colour) and every
#      party mode (firmware mode and speed) with the values the code has
#   e. the Hermes skill names every look, alias and party mode
#   f. every `iris-lamp <command>` written in the docs or the skill is a command the lamp has
#   g. the lamp words in the listener's hotwords file (`word :score`, after the name) are words
#      of the lamp's vocabulary, each boosted below the name's score, and named in the docs
set -u
cd "$(dirname "$0")/.." || exit 1
exec python3 -I - <<'PY'
import importlib.util
import re
import sys
from pathlib import Path

fails = []


def fail(check, message):
    fails.append(f"FAIL {check}: {message}")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


lamp = load("iris_lamp", "services/iris-lamp/iris_lamp.py")
intents = load("iris_intents", "services/iris-voice-relay/iris_intents.py")
rust = Path("services/iris-listen/src/intents.rs").read_text(encoding="utf-8")
doc = Path("docs/voice/lamp.md").read_text(encoding="utf-8")
wake_doc = Path("docs/voice/wake.md").read_text(encoding="utf-8")
voice_pages = sorted(Path("docs/voice").rglob("*.md"))
voice_all = "\n".join(page.read_text(encoding="utf-8") for page in voice_pages)
skill = Path("hermes/skills/iris-lamp/SKILL.md").read_text(encoding="utf-8")

# a. looks
known = set(lamp.PRESETS) | set(lamp.ALIASES)
for look in intents.LOOKS:
    if look not in known:
        fail("a", f"relay look {look!r} is not a lamp look or alias")
for name in lamp.PRESETS:
    aliases = [a for a, t in lamp.ALIASES.items() if t == name]
    if name not in intents.LOOKS and not any(a in intents.LOOKS for a in aliases):
        fail("a", f"lamp look {name!r} cannot be said: not in the relay's LOOKS")
if "dim" in intents.LOOKS:
    fail("a", '"dim" must not be a relay look: "lamp dim" is a request for dimmer')

# b. party modes
if set(intents.PARTY_MODES) != set(lamp.PARTY_MODES):
    fail("b", f"relay modes {sorted(intents.PARTY_MODES)} != lamp modes {sorted(lamp.PARTY_MODES)}")


# c. the listener's arrays
def rust_array(name):
    found = re.search(r"const " + name + r": &\[&str\] = &\[(.*?)\];", rust, re.S)
    return re.findall(r'"([^"]+)"', found.group(1)) if found else None


for name, want in (
    ("LOOKS", list(intents.LOOKS)),
    ("PARTY_MODES", list(intents.PARTY_MODES)),
):
    got = rust_array(name)
    if got != want:
        fail("c", f"intents.rs {name} {got} != the relay's {want}")
night = rust_array("NIGHT_LOOKS")
pattern = [p.pattern for _, ps, _ in intents.INTENTS for p in ps if "night|reading|candle" in p.pattern]
if night != ["night", "reading", "candle"] or len(pattern) != 1:
    fail("c", f"NIGHT_LOOKS {night} is not the night|reading|candle of the relay's pattern")
if not set(night or []) <= set(intents.LOOKS):
    fail("c", "NIGHT_LOOKS has a word that is not a look")

# d. the doc tables
for name, (level, (r, g, b)) in lamp.PRESETS.items():
    row = f"| `{name}` | {level} | {r}, {g}, {b} |"
    if row not in doc:
        fail("d", f"docs/voice/lamp.md has no row starting {row!r}")
for name, (mode_id, speed, _) in lamp.PARTY_MODES.items():
    if not re.search(rf"^\| `{name}` \| {mode_id} \(\w+\) \| {speed} \|", doc, re.M):
        fail("d", f"docs/voice/lamp.md has no party row for {name} (mode {mode_id}, speed {speed})")
for alias, target in lamp.ALIASES.items():
    if not re.search(rf"^\| `{target}` \|[^\n]*`{alias}`", doc, re.M):
        fail("d", f"docs/voice/lamp.md does not list alias {alias} on the {target} row")

# e. the skill
for word in [*lamp.PRESETS, *lamp.ALIASES, *lamp.PARTY_MODES]:
    if f"`{word}`" not in skill:
        fail("e", f"hermes/skills/iris-lamp/SKILL.md does not name `{word}`")

# f. documented commands exist
allowed = set(lamp.COMMANDS) | {"daemon", "help"}
for path, text in (("docs/voice/", voice_all), ("hermes/skills/iris-lamp/SKILL.md", skill)):
    for command in re.findall(r"`iris-lamp ([a-z]+)", text):
        if command not in allowed:
            fail("f", f"{path} shows `iris-lamp {command}`, which the lamp does not have")
    for command in re.findall(r"^\| `iris-lamp ([a-z]+)", text, re.M):
        if command not in allowed:
            fail("f", f"{path} has a table row for iris-lamp {command}")
for must in ("on", "off", "toggle", "preset", "brightness", "color", "party", "music", "status", "list"):
    if f"`iris-lamp {must}" not in doc:
        fail("f", f"docs/voice/lamp.md does not document iris-lamp {must}")

# g. the lamp words of the listener's hotwords file
lib = Path("services/iris-listen/src/lib.rs").read_text(encoding="utf-8")
name_score = float(re.search(r"pub const HOTWORDS_SCORE: f32 = ([0-9.]+);", lib).group(1))
hot_lines = Path("services/iris-listen/data/hotwords-iris.txt").read_text(encoding="utf-8").splitlines()
lamp_vocab = set(lamp.PRESETS) | set(lamp.ALIASES) | set(lamp.PARTY_MODES) | {"lamp", "brighter", "dimmer"}
hot_words = []
for line in hot_lines[1:]:
    m = re.fullmatch(r"([a-z]+) :([0-9.]+)", line)
    if not m:
        fail("g", f"hotwords line {line!r} is not 'word :score'")
        continue
    word, score = m.group(1), float(m.group(2))
    hot_words.append(word)
    if word not in lamp_vocab:
        fail("g", f"hotword {word!r} is not a lamp look, alias, party mode, lamp, brighter or dimmer")
    if not 0 < score < name_score:
        fail("g", f"hotword {word!r} has boost {score}, not below the name's {name_score}")
    if f"`{word}`" not in wake_doc.split("## Hotword boosting in Parakeet", 1)[1].split("\n## ", 1)[0]:
        fail("g", f"docs/voice/wake.md 'Hotword boosting in Parakeet' does not name the hotword {word!r}")
if hot_lines[:1] != ["Iris"]:
    fail("g", "the hotwords file does not start with the name, Iris")
for mode in lamp.PARTY_MODES:
    if mode not in hot_words:
        fail("g", f"party mode {mode!r} is not a hotword")

if fails:
    print("\n".join(fails))
    sys.exit(1)
print("lamp vocab ok")
PY
