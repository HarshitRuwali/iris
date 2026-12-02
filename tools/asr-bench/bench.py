#!/usr/bin/env python3
"""ASR bench: compare speech recognisers on the voice loop's own saved clips.

Subcommands (each `--help` lists its flags):

  sample   pick a stratified, seeded set of saved clips into <out>/manifest.jsonl
  decode   transcribe the manifest with one recogniser into <out>/hyp/<name>.jsonl
  silver   build consensus ("silver") labels from several hypothesis files
  score    score candidates against silver (or confirmed) labels
  confirm  list the clips worth a human check, as a template to fill in

A recogniser is any command that speaks the listener's `--transcribe` protocol on stdin and
stdout: one line with a byte count, then that many bytes of 16 kHz mono s16le PCM; it answers
`TEXT <transcript>` per request and may print other lines (such as `READY`) first.
`iris-listen --transcribe <model-dir>` is one; adapters for other runtimes live in
`runners/`. Hypotheses produced elsewhere in the same JSONL shape (`{"id", "text", "secs"}`)
can be dropped into `<out>/hyp/` directly.

Scoring uses the real code paths: the relay's `iris_intents.match` (imported from
`--intents-dir`) and the listener's wake rule, asked through `iris-listen --match` (the binary
given by `--listen`; it loads no model).

Privacy: clips and transcripts are the owner's voice and room. `<out>` is created mode 0700
and must not be inside this repository; nothing here sends data anywhere.
"""

import argparse
import hashlib
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import wave
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
DEFAULT_DATA = Path.home() / ".local/share/iris"
DEFAULT_INTENTS = REPO / "services/iris-voice-relay"
DEFAULT_LISTEN = Path.home() / ".local/bin/iris-listen"
SR = 16000

# Words that carry a command's meaning. Scored as a bag: a "lamp" heard as "lamb" or a
# "pause" heard as "position" loses the word even when the rest of the sentence is right.
COMMAND_WORDS = frozenset(
    [
        "lamp",
        "light",
        "lights",
        "on",
        "off",
        "pause",
        "play",
        "stop",
        "resume",
        "skip",
        "next",
        "previous",
        "back",
        "song",
        "songs",
        "music",
        "track",
        "volume",
        "up",
        "down",
        "louder",
        "quieter",
        "softer",
        "mute",
        "unmute",
        "timer",
        "minutes",
        "minute",
        "seconds",
        "cancel",
        "time",
        "date",
        "warm",
        "cool",
        "bright",
        "brightness",
        "dim",
        "party",
        "mode",
        "colour",
        "color",
        "red",
        "blue",
        "green",
        "white",
        "playlist",
        "spotify",
        "again",
        "turn",
        "set",
        "what",
    ]
)

CONTRACTIONS = {
    "what's": "what is",
    "it's": "it is",
    "that's": "that is",
    "there's": "there is",
    "here's": "here is",
    "let's": "let us",
    "i'm": "i am",
    "you're": "you are",
    "we're": "we are",
    "they're": "they are",
    "i'll": "i will",
    "you'll": "you will",
    "i've": "i have",
    "i'd": "i would",
    "don't": "do not",
    "doesn't": "does not",
    "didn't": "did not",
    "can't": "can not",
    "cannot": "can not",
    "won't": "will not",
    "isn't": "is not",
    "wasn't": "was not",
    "aren't": "are not",
    "how's": "how is",
    "who's": "who is",
    "where's": "where is",
    "wanna": "want to",
    "gonna": "going to",
    "okay": "ok",
    "o.k.": "ok",
}

ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
TENS = [
    "_",
    "_",
    "twenty",
    "thirty",
    "forty",
    "fifty",
    "sixty",
    "seventy",
    "eighty",
    "ninety",
]


class BenchError(Exception):
    """A user-facing error: printed as one line, exit status 2."""


# ---------------------------------------------------------------- text


def number_words(n):
    """English words for 0 <= n < 10000 (larger numbers stay digits)."""
    if n >= 10000:
        return str(n)
    parts = []
    for size, name in ((1000, "thousand"), (100, "hundred")):
        if n >= size:
            parts.append(f"{ONES[n // size]} {name}")
            n %= size
    if n >= 20:
        parts.append(TENS[n // 10])
        n %= 10
    if n or not parts:
        parts.append(ONES[n])
    return " ".join(parts)


def normalize(text):
    """Lower case words for WER: digits spelled out, common contractions expanded,
    punctuation dropped (an apostrophe inside a word is kept)."""
    t = text.lower().replace("’", "'").replace("‘", "'")
    t = re.sub(r"(\d+):(\d\d)", lambda m: f"{m.group(1)} {m.group(2)}", t)
    t = re.sub(r"(\d+)%", r"\1 percent", t)
    t = re.sub(r"\d+", lambda m: f" {number_words(int(m.group()))} ", t)
    t = re.sub(r"[^a-z' ]+", " ", t)
    out = []
    for w in t.split():
        w = w.strip("'")
        if not w:
            continue
        out.extend(CONTRACTIONS.get(w, w).split())
    return out


def edit_distance(a, b):
    """Levenshtein distance between two sequences."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def distance(a, b):
    """Word edit distance between two word lists, scaled to 0..1 by the longer one."""
    n = max(len(a), len(b))
    return 0.0 if n == 0 else edit_distance(a, b) / n


# ---------------------------------------------------------------- files


def private_dir(path):
    """Create `path` mode 0700 and refuse a location inside the repository."""
    p = Path(path).expanduser().resolve()
    if p == REPO or REPO in p.parents:
        raise BenchError(
            f"{p} is inside the repository; keep clips and transcripts out of git"
        )
    old = os.umask(0o077)
    try:
        p.mkdir(parents=True, exist_ok=True)
    finally:
        os.umask(old)
    p.chmod(0o700)
    return p


def write_text(path, text):
    """Write `text` to `path` (mode 0600), replacing it atomically."""
    tmp = Path(str(path) + ".tmp")
    tmp.unlink(missing_ok=True)
    tmp.touch(mode=0o600)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    tmp.replace(path)


def write_jsonl(path, rows):
    """Write rows as JSONL, mode 0600, replacing the file atomically."""
    write_text(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


def parse_json_line(path, n, line):
    """One JSONL line as an object; a bad line is an error naming the line."""
    try:
        return json.loads(line)
    except json.JSONDecodeError as e:
        raise BenchError(f"{path}:{n}: not JSON ({e})") from e


def read_jsonl(path):
    """Rows of a JSONL file, skipping blank lines."""
    with open(path, encoding="utf-8") as f:
        lines = list(enumerate(f, 1))
    return [parse_json_line(path, n, line) for n, line in lines if line.strip()]


def wav_seconds(path):
    """Length of a WAV in seconds."""
    with wave.open(str(path)) as w:
        return w.getnframes() / w.getframerate()


def read_pcm(path):
    """The s16le samples of a 16 kHz mono 16-bit WAV, as bytes."""
    with wave.open(str(path)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (SR, 1, 2):
            raise BenchError(f"{path}: not 16 kHz mono 16-bit")
        return w.readframes(w.getnframes())


# ---------------------------------------------------------------- real code paths


def load_matcher(intents_dir):
    """The relay's `iris_intents.match`, imported from `intents_dir`."""
    d = str(Path(intents_dir).expanduser().resolve())
    if not (Path(d) / "iris_intents.py").is_file():
        raise BenchError(f"no iris_intents.py in {d}")
    sys.path.insert(0, d)
    try:
        import iris_intents
    finally:
        sys.path.remove(d)
    return iris_intents.match


def find_listener(listen):
    """The `iris-listen` binary at `listen`, which answers the wake rule (`--match`)."""
    path = Path(listen).expanduser()
    if not (path.is_file() and os.access(path, os.X_OK)):
        raise BenchError(
            f"no iris-listen at {path}: it answers the wake rule (--match); build it "
            "with `cargo build --release -p iris-listen` and pass --listen"
        )
    return path


def parse_match_line(line):
    """(woke, strength, command) from one `iris-listen --match` line: five tab-separated
    fields, `wake` or `none`, the rule, the strength, where the name stood and the command,
    each `-` when empty."""
    fields = line.split("\t")
    if len(fields) != 5 or fields[0] not in ("wake", "none"):
        raise BenchError(f"unexpected `iris-listen --match` line: {line[:80]!r}")
    woke, _, strength, _, command = fields
    return (
        woke == "wake",
        "" if strength == "-" else strength,
        ("" if command == "-" else command),
    )


def wake_rule(exe, texts):
    """For each transcript, (woke, strength, command) by the listener's wake rule, which
    `iris-listen --match` (the binary `exe`) answers one line per transcript."""
    data = "".join(t.replace("\n", " ").replace("\r", " ") + "\n" for t in texts)
    try:
        r = subprocess.run(
            [str(exe), "--match"],
            input=data,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BenchError(f"running {exe} --match failed: {type(e).__name__}") from e
    if r.returncode:
        raise BenchError(
            f"{exe} --match exited {r.returncode}; is it a build with the match mode?\n"
            + r.stderr[-500:]
        )
    lines = r.stdout.split("\n")[: len(texts)]
    if len(lines) != len(texts):
        raise BenchError("the wake rule returned fewer lines than it was given")
    return [parse_match_line(line) for line in lines]


# ---------------------------------------------------------------- sample


def stratum_of_duration(secs):
    """Short, mid or long: the recognisers fail differently on each."""
    if secs < 1.5:
        return "short"
    return "mid" if secs < 3.0 else "long"


def allocate(groups, total, rng):
    """Pick about `total` items spread evenly over `groups` (dict of lists); a small group
    gives its spare share to the others. Returns (group, item) pairs, seeded by `rng`."""
    pools = {k: rng.sample(v, len(v)) for k, v in sorted(groups.items()) if v}
    longest = max((len(v) for v in pools.values()), default=0)
    order = [
        (k, pools[k][d]) for d in range(longest) for k in pools if d < len(pools[k])
    ]
    return order[:total]


def saved_groups(data, match, exe):
    """The saved command and wake clips, grouped by stratum."""
    index = data / "voice-samples/index.jsonl"
    saved = read_jsonl(index) if index.is_file() else []
    wakes = wake_rule(exe, [r.get("text", "") for r in saved])
    groups = {"command": defaultdict(list), "wake": defaultdict(list)}
    for r, (woke, strength, _) in zip(saved, wakes):
        p = data / "voice-samples" / r["file"]
        kind = r.get("kind")
        if kind not in groups or not p.is_file():
            continue
        secs = wav_seconds(p)
        item = {
            "rel": f"voice-samples/{r['file']}",
            "secs": round(secs, 2),
            "live": r["text"],
        }
        if kind == "command":
            local = "intent" if match(r.get("text", "")) else "model"
            key = f"command-{stratum_of_duration(secs)}-{local}"
        else:
            key = f"wake-{strength if woke else 'none'}"
        groups[kind][key].append(item)
    return groups


def clip_row(data, p, stratum, source):
    """A manifest row for an unlabelled clip."""
    return {
        "rel": str(p.relative_to(data)),
        "secs": round(wav_seconds(p), 2),
        "live": "",
        "stratum": stratum,
        "source": source,
    }


def unlabelled_rows(data, a, rng):
    """Every missed wake (up to `--misses`) and a seeded pick of each take's segments."""
    misses = sorted((data / "wake-misses").glob("*.wav"))[: a.misses]
    rows = [clip_row(data, p, "miss", "miss") for p in misses]
    for seg in sorted((data / "voiceprint").glob("*-seg")):
        clips = sorted((seg / "clips").glob("*.wav"))
        picked = rng.sample(clips, min(a.segments, len(clips)))
        rows.extend(clip_row(data, p, f"take-{seg.name[:-4]}", "take") for p in picked)
    return rows


def cmd_sample(a):
    data = Path(a.data).expanduser()
    out = private_dir(a.out)
    rng = random.Random(a.seed)
    groups = saved_groups(data, load_matcher(a.intents_dir), find_listener(a.listen))
    picked = allocate(groups["command"], a.commands, rng)
    picked += allocate(groups["wake"], a.wakes, rng)
    rows = [{**item, "stratum": k, "source": k.split("-")[0]} for k, item in picked]
    rows += unlabelled_rows(data, a, rng)
    for r in rows:
        r["id"] = hashlib.sha256(r["rel"].encode()).hexdigest()[:12]
    rows.sort(key=lambda r: r["rel"])
    write_jsonl(out / "manifest.jsonl", rows)
    write_text(out / "root.txt", str(data.resolve()) + "\n")
    counts = Counter(r["stratum"] for r in rows)
    print(f"sample: {len(rows)} clips, {sum(r['secs'] for r in rows) / 60:.1f} min")
    for k in sorted(counts):
        print(f"  {k:28} {counts[k]}")


# ---------------------------------------------------------------- decode


def proc_stat(pid):
    """(parent pid, CPU seconds) of a process from /proc, or None when it is gone."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except OSError:
        return None
    return int(fields[1]), (int(fields[11]) + int(fields[12])) / os.sysconf(
        "SC_CLK_TCK"
    )


def cpu_seconds(pid):
    """User plus system CPU seconds used so far by `pid` and every live descendant (a
    wrapper such as `uv run` or `nice` may start the real recogniser as a child)."""
    stats = {
        int(p.name): proc_stat(p.name)
        for p in Path("/proc").iterdir()
        if p.name.isdigit()
    }
    children = defaultdict(list)
    for child, st in stats.items():
        if st:
            children[st[0]].append(child)
    total, todo = 0.0, [pid]
    for _ in range(len(stats) + 1):
        if not todo:
            return total
        p = todo.pop()
        total += stats[p][1] if stats.get(p) else 0.0
        todo.extend(children[p])
    return total


MAX_CHATTER = 10000  # non-TEXT lines tolerated per request (banners, logs)


class Recogniser:
    """A child process speaking the `--transcribe` protocol."""

    def __init__(self, argv, env, niceness):
        prefix = (
            ["nice", "-n", str(niceness)] if niceness else []
        )  # nice execs: same pid
        self.p = subprocess.Popen(
            prefix + [str(x) for x in argv],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
        )
        self.ready = ""

    def transcribe(self, pcm):
        self.p.stdin.write(f"{len(pcm)}\n".encode() + pcm)
        self.p.stdin.flush()
        for _ in range(MAX_CHATTER):
            line = self.p.stdout.readline()
            if not line:
                raise BenchError(f"recogniser exited (status {self.p.poll()})")
            s = line.decode("utf-8", "replace").rstrip("\n")
            if s.startswith("TEXT"):
                return s[5:].strip()
            self.ready = self.ready or s
        raise BenchError(f"recogniser wrote {MAX_CHATTER} lines without a TEXT line")

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=30)


def padded(pcm, pad_s):
    """`pcm` with `pad_s` seconds of digital silence before and after it."""
    z = b"\0\0" * round(pad_s * SR)
    return z + pcm + z


def recogniser_command(a):
    """(argv, env) for the recogniser `a` asks for."""
    env = dict(os.environ)
    env.update(kv.partition("=")[::2] for kv in a.env)
    if a.cmd:
        return a.cmd, env
    if not a.model:
        raise BenchError(
            "give --model (iris-listen --transcribe) or a command after --"
        )
    given = {kv.partition("=")[0] for kv in a.env}
    for k in {"HOTWORDS_FILE", "BPE_VOCAB", "HOTWORDS_SCORE"} - given:
        env.pop(k, None)
    return [a.listen, "--transcribe", a.model], env


def timed(rec, pcm):
    """(text, wall seconds, CPU seconds of the recogniser) for one request."""
    c0, t0 = cpu_seconds(rec.p.pid), time.perf_counter()
    text = rec.transcribe(pcm)
    return text, time.perf_counter() - t0, cpu_seconds(rec.p.pid) - c0


def decode_rows(rec, rows, root, pad):
    """One hypothesis row per manifest row, after an untimed warm-up request."""
    rec.transcribe(b"\0\0" * (SR // 2))
    hyps = []
    for r in rows:
        text, secs, cpu = timed(rec, padded(read_pcm(root / r["rel"]), pad))
        hyps.append(
            {"id": r["id"], "text": text, "secs": round(secs, 4), "cpu": round(cpu, 3)}
        )
    return hyps


def cmd_decode(a):
    out = private_dir(a.out)
    root = Path(a.root) if a.root else Path((out / "root.txt").read_text().strip())
    rows = read_jsonl(out / "manifest.jsonl")
    rows = rows[: a.limit] if a.limit else rows
    argv, env = recogniser_command(a)
    rec = Recogniser(argv, env, a.nice)
    try:
        hyps = decode_rows(rec, rows, root, a.pad)
    finally:
        rec.close()
    hyp_dir = out / "hyp"
    hyp_dir.mkdir(mode=0o700, exist_ok=True)
    write_jsonl(hyp_dir / f"{a.name}.jsonl", hyps)
    meta = {
        "name": a.name,
        "argv": [str(x) for x in argv],
        "pad": a.pad,
        "nice": a.nice,
        "ready": rec.ready,
        "env": list(a.env),
    }
    write_jsonl(hyp_dir / f"{a.name}.meta.jsonl", [meta])
    total = sum(h["secs"] for h in hyps)
    print(
        f"decode {a.name}: {len(hyps)} clips, {total:.1f} s decoding, ready: {rec.ready}"
    )


# ---------------------------------------------------------------- silver


def load_hyps(out, names):
    """{name: {id: row}} for the named hypothesis files under <out>/hyp/."""
    hyps = {}
    for n in names:
        p = Path(out) / "hyp" / f"{n}.jsonl"
        if not p.is_file():
            raise BenchError(f"no hypothesis file {p}")
        hyps[n] = {r["id"]: r for r in read_jsonl(p)}
    return hyps


def consensus(texts):
    """The medoid of several transcripts and how far its members agree.

    Returns (label words, tier): `agree` when at least half of the transcripts normalise to
    exactly the label, `close` when the label is on average within 25 % word distance of
    the others, else `disputed`. Ties go to the earlier transcript (committee order)."""
    norm = [normalize(t) for t in texts]
    if not norm:
        return [], "disputed"
    costs = [sum(distance(a, b) for b in norm) for a in norm]
    best = min(range(len(norm)), key=lambda i: (costs[i], i))
    label = norm[best]
    same = sum(n == label for n in norm)
    if same * 2 >= len(norm) and same >= 2 or len(norm) == 1:
        return label, "agree"
    others = len(norm) - 1
    if others and costs[best] / others <= 0.25:
        return label, "close"
    return label, "disputed"


def silver_labels(hyps, committee, exclude=None):
    """{id: (label words, tier)} from the committee, leaving `exclude` out (so a candidate
    that is also a committee member is never scored against itself)."""
    members = [m for m in committee if m != exclude]
    ids = set.intersection(*(set(hyps[m]) for m in members)) if members else set()
    return {i: consensus([hyps[m][i]["text"] for m in members]) for i in ids}


def cmd_silver(a):
    out = private_dir(a.out)
    committee = a.committee.split(",")
    hyps = load_hyps(out, committee)
    labels = silver_labels(hyps, committee)
    rows = [
        {"id": i, "label": " ".join(w), "tier": t}
        for i, (w, t) in sorted(labels.items())
    ]
    write_jsonl(out / "silver.jsonl", rows)
    tiers = Counter(t for _, t in labels.values())
    print(
        f"silver from {','.join(committee)}: {len(rows)} clips, "
        + ", ".join(f"{k} {tiers[k]}" for k in ("agree", "close", "disputed"))
    )


# ---------------------------------------------------------------- score


def percentile(xs, q):
    """The q-th percentile (0..100) by nearest rank, or NaN for no data."""
    if not xs:
        return math.nan
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, math.ceil(q / 100 * len(s)) - 1))]


def intent_key(intent):
    """(name, args) of an Intent with args normalised, or None."""
    if intent is None:
        return None
    args = tuple(
        sorted((k, " ".join(normalize(v or ""))) for k, v in intent.args.items())
    )
    return intent.name, args


def command_text(text, wake):
    """What the relay would receive: the text after a wake phrase, else the whole text."""
    woke, _, command = wake
    return command if woke else text


def text_counts(m, ref, tier, hw):
    """Word and character errors, lost speech and invented text for one clip."""
    if not ref:
        m["silent"] += 1
        m["invented"] += bool(hw)
        return
    errors = edit_distance(ref, hw)
    m["ref_words"] += len(ref)
    m["word_errors"] += errors
    m["ref_chars"] += len(" ".join(ref))
    m["char_errors"] += edit_distance(" ".join(ref), " ".join(hw))
    m["lost"] += not hw
    if tier == "agree":
        m["agree_words"] += len(ref)
        m["agree_errors"] += errors


def keyword_counts(m, ref, hw):
    """Command words in the label, how many the candidate kept, and extra ones it wrote."""
    rk = Counter(w for w in ref if w in COMMAND_WORDS)
    hk = Counter(w for w in hw if w in COMMAND_WORDS)
    m["kw_ref"] += sum(rk.values())
    m["kw_hit"] += sum((rk & hk).values())
    m["kw_extra"] += sum((hk - rk).values())


def wake_counts(m, rw, hwk):
    """Wake recall (overall and for the name itself) and false wakes for one clip."""
    if not rw[0]:
        m["nowake_ref"] += 1
        m["false_wake"] += hwk[0]
        return
    m["wake_ref"] += 1
    m["wake_hit"] += hwk[0]
    m["name_ref"] += rw[1] == "name"
    m["name_hit"] += rw[1] == "name" and hwk[0]


def intent_counts(m, ri, hi):
    """Whether the candidate reaches the label's local intent, or one nobody asked for."""
    if ri:
        m["intent_ref"] += 1
        m["intent_name_ok"] += bool(hi) and hi[0] == ri[0]
        m["intent_exact_ok"] += hi == ri
    elif hi:
        m["intent_spurious"] += 1


def clip_intents(r, ref_text, rw, text, hwk, match):
    """(label intent, candidate intent) as the relay would see them. A wake or missed-wake
    clip whose wake the candidate misses never reaches the relay, so it has no intent."""
    ri = intent_key(match(command_text(ref_text, rw)))
    lost_wake = rw[0] and not hwk[0] and r["source"] in ("wake", "miss")
    hi = None if lost_wake else intent_key(match(command_text(text, hwk)))
    return ri, hi


def score_candidate(rows, labels, hyp, wakes_ref, wakes_hyp, match):
    """Metrics for one candidate. `rows` are manifest rows; `labels` {id: (words, tier,
    text)}; `wakes_*` {id: (woke, strength, command)} for the reference and the hypothesis."""
    m = Counter()
    lat, cpu, secs = [], [], 0.0
    for r in (r for r in rows if r["id"] in labels and r["id"] in hyp):
        i = r["id"]
        ref, tier, ref_text = labels[i]
        h = hyp[i]
        hw = normalize(h["text"])
        m["clips"] += 1
        secs += r["secs"]
        lat.append(h.get("secs", math.nan))
        cpu.append(h.get("cpu", math.nan))
        text_counts(m, ref, tier, hw)
        keyword_counts(m, ref, hw)
        wake_counts(m, wakes_ref[i], wakes_hyp[i])
        if tier != "disputed":  # a disputed label's intent is not evidence
            ri, hi = clip_intents(
                r, ref_text, wakes_ref[i], h["text"], wakes_hyp[i], match
            )
            intent_counts(m, ri, hi)
    return m, lat, cpu, secs


def ratio(a, b):
    return a / b if b else math.nan


def summarize(m, lat, cpu, secs):
    """The printed and saved figures for one candidate."""
    total = sum(x for x in lat if not math.isnan(x))
    return {
        "clips": m["clips"],
        "wer": ratio(m["word_errors"], m["ref_words"]),
        "wer_agree": ratio(m["agree_errors"], m["agree_words"]),
        "cer": ratio(m["char_errors"], m["ref_chars"]),
        "lost": m["lost"],
        "invented": m["invented"],
        "silent_refs": m["silent"],
        "kw_recall": ratio(m["kw_hit"], m["kw_ref"]),
        "kw_extra": m["kw_extra"],
        "wake_recall": ratio(m["wake_hit"], m["wake_ref"]),
        "wake_ref": m["wake_ref"],
        "name_recall": ratio(m["name_hit"], m["name_ref"]),
        "name_ref": m["name_ref"],
        "false_wakes": m["false_wake"],
        "nowake_ref": m["nowake_ref"],
        "intent_ref": m["intent_ref"],
        "intent_acc": ratio(m["intent_name_ok"], m["intent_ref"]),
        "intent_exact": ratio(m["intent_exact_ok"], m["intent_ref"]),
        "intent_spurious": m["intent_spurious"],
        "lat_p50": percentile(lat, 50),
        "lat_p95": percentile(lat, 95),
        "cpu_mean": ratio(sum(x for x in cpu if not math.isnan(x)), len(cpu)),
        "rtf": ratio(total, secs),
    }


COLUMNS = [
    ("clips", "clips", "{:.0f}"),
    ("wer", "WER", "{:.3f}"),
    ("wer_agree", "WER agr", "{:.3f}"),
    ("kw_recall", "cmd words", "{:.3f}"),
    ("lost", "lost", "{:.0f}"),
    ("invented", "invent", "{:.0f}"),
    ("intent_acc", "intent", "{:.3f}"),
    ("intent_exact", "intent=", "{:.3f}"),
    ("intent_spurious", "spurious", "{:.0f}"),
    ("wake_recall", "wake", "{:.3f}"),
    ("name_recall", "name", "{:.3f}"),
    ("false_wakes", "false wk", "{:.0f}"),
    ("lat_p50", "p50 s", "{:.3f}"),
    ("lat_p95", "p95 s", "{:.3f}"),
    ("cpu_mean", "cpu s", "{:.3f}"),
]


def fmt(v, f):
    return "-" if isinstance(v, float) and math.isnan(v) else f.format(v)


def print_table(results, title):
    print(f"\n{title}")
    head = f"{'candidate':34}" + "".join(f"{h:>10}" for _, h, _ in COLUMNS)
    print(head)
    for name, s in results.items():
        print(f"{name[:34]:34}" + "".join(f"{fmt(s[k], f):>10}" for k, _, f in COLUMNS))


def confirmed_labels(path):
    """{id: label} from a filled-in confirm.jsonl (rows still `null` are skipped)."""
    if not path:
        return {}
    return {r["id"]: r["label"] for r in read_jsonl(path) if r.get("label") is not None}


def candidate_report(c, ctx):
    """Summaries per source group for candidate `c`."""
    hyps, exe = ctx["hyps"], ctx["exe"]
    exclude = c if ctx["leave_out"] else None
    silver = silver_labels(hyps, ctx["committee"], exclude=exclude)
    labels = {i: (w, t, " ".join(w)) for i, (w, t) in silver.items()}
    labels.update(
        (i, (normalize(t), "confirmed", t)) for i, t in ctx["confirmed"].items()
    )
    ids = sorted(labels)
    ref_w = dict(zip(ids, wake_rule(exe, [labels[i][2] for i in ids])))
    hids = sorted(hyps[c])
    hyp_w = dict(zip(hids, wake_rule(exe, [hyps[c][i]["text"] for i in hids])))
    return {
        g: summarize(*score_candidate(rs, labels, hyps[c], ref_w, hyp_w, ctx["match"]))
        for g, rs in ctx["groups"].items()
    }


def cmd_score(a):
    out = private_dir(a.out)
    rows = read_jsonl(out / "manifest.jsonl")
    committee = a.committee.split(",")
    candidates = a.candidates.split(",") if a.candidates else committee
    groups = {"all": rows}
    groups.update(
        (s, [r for r in rows if r["source"] == s])
        for s in sorted({r["source"] for r in rows})
    )
    ctx = {
        "hyps": load_hyps(out, sorted(set(committee) | set(candidates))),
        "committee": committee,
        "leave_out": a.leave_out,
        "confirmed": confirmed_labels(a.labels),
        "match": load_matcher(a.intents_dir),
        "exe": find_listener(a.listen),
        "groups": groups,
    }
    report = {c: candidate_report(c, ctx) for c in candidates}
    for g in groups:
        print_table({c: report[c][g] for c in candidates}, f"[{g}]")
    saved = {"committee": committee, "leave_out": a.leave_out, "report": report}
    write_text(out / "score.json", json.dumps(saved, indent=1, default=lambda x: None))


# ---------------------------------------------------------------- confirm


def cmd_confirm(a):
    out = private_dir(a.out)
    rows = {r["id"]: r for r in read_jsonl(out / "manifest.jsonl")}
    names = a.hyps.split(",")
    hyps = load_hyps(out, names)
    match = load_matcher(a.intents_dir)
    scored = []
    for i in sorted(set.intersection(*(set(h) for h in hyps.values()))):
        texts = [hyps[n][i]["text"] for n in names]
        _, tier = consensus(texts)
        intents = {intent_key(match(t)) for t in texts}
        rank = {"disputed": 0, "close": 1, "agree": 2}[tier] - (len(intents) > 1)
        options = sorted({" ".join(normalize(t)) for t in texts})
        scored.append((rank, rows[i]["stratum"], i, options))
    rng = random.Random(a.seed)
    rng.shuffle(scored)
    scored.sort(key=lambda s: s[0])
    picked = scored[: a.n]
    template = [
        {
            "id": i,
            "rel": rows[i]["rel"],
            "secs": rows[i]["secs"],
            "stratum": st,
            "options": opts,
            "label": None,
        }
        for _, st, i, opts in picked
    ]
    write_jsonl(out / "confirm.jsonl", template)
    mins = sum(rows[t["id"]]["secs"] for t in template) / 60
    print(
        f"confirm: {len(template)} clips ({mins:.1f} min of audio) in {out / 'confirm.jsonl'}"
    )
    print(
        'fill in `label` with what was really said ("" for no speech), then pass the '
        "file to `score --labels`"
    )


# ---------------------------------------------------------------- cli


def common_args(sp):
    """--out, --intents-dir and --listen, shared by every subcommand."""
    sp.add_argument("--out", required=True, help="private work directory (mode 0700)")
    sp.add_argument(
        "--intents-dir",
        default=str(DEFAULT_INTENTS),
        help="directory holding the relay's iris_intents.py",
    )
    sp.add_argument(
        "--listen",
        default=str(DEFAULT_LISTEN),
        help="the iris-listen binary: `--match` scores the wake rule, `--transcribe` "
        "decodes (default: %(default)s)",
    )


def add_sample(sub):
    s = sub.add_parser("sample", help="pick a stratified set of saved clips")
    common_args(s)
    s.add_argument(
        "--data", default=str(DEFAULT_DATA), help="the voice loop's data directory"
    )
    s.add_argument("--commands", type=int, default=150)
    s.add_argument("--wakes", type=int, default=100)
    s.add_argument(
        "--misses", type=int, default=1000, help="at most this many missed wakes"
    )
    s.add_argument(
        "--segments", type=int, default=40, help="at most this many per take"
    )
    s.add_argument("--seed", type=int, default=20261127)
    s.set_defaults(func=cmd_sample)


def add_decode(sub):
    d = sub.add_parser("decode", help="transcribe the manifest with one recogniser")
    common_args(d)
    d.add_argument("--name", required=True, help="name of the hypothesis file")
    d.add_argument("--model", help="model directory for `iris-listen --transcribe`")
    d.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="K=V",
        help="environment for the recogniser (HOTWORDS_FILE, BPE_VOCAB, ...)",
    )
    d.add_argument(
        "--pad", type=float, default=0.0, help="seconds of silence on each side"
    )
    d.add_argument("--nice", type=int, default=15)
    d.add_argument("--limit", type=int, default=0)
    d.add_argument(
        "--root", help="data directory (default: the one recorded by sample)"
    )
    d.add_argument(
        "cmd", nargs="*", help="a protocol command instead of --model (after --)"
    )
    d.set_defaults(func=cmd_decode)


def add_silver(sub):
    v = sub.add_parser("silver", help="consensus labels from several hypothesis files")
    common_args(v)
    v.add_argument(
        "--committee", required=True, help="comma-separated hypothesis names"
    )
    v.set_defaults(func=cmd_silver)


def add_score(sub):
    c = sub.add_parser("score", help="score candidates against the labels")
    common_args(c)
    c.add_argument(
        "--committee", required=True, help="hypothesis names forming the silver"
    )
    c.add_argument(
        "--candidates", help="hypothesis names to score (default: the committee)"
    )
    c.add_argument("--labels", help="confirmed labels (confirm.jsonl filled in)")
    c.add_argument(
        "--no-leave-out",
        dest="leave_out",
        action="store_false",
        help="score a committee member against a silver that includes itself",
    )
    c.set_defaults(func=cmd_score)


def add_confirm(sub):
    f = sub.add_parser("confirm", help="list clips worth a human check")
    common_args(f)
    f.add_argument("--hyps", required=True, help="comma-separated hypothesis names")
    f.add_argument("-n", type=int, default=60)
    f.add_argument("--seed", type=int, default=20261127)
    f.set_defaults(func=cmd_confirm)


def parser():
    p = argparse.ArgumentParser(prog="bench.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    for add in (add_sample, add_decode, add_silver, add_score, add_confirm):
        add(sub)
    return p


def main(argv=None):
    a = parser().parse_args(argv)
    try:
        a.func(a)
    except BenchError as e:
        print(f"bench.py: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
