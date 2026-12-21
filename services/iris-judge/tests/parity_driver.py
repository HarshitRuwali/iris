"""Runs iris_judge.py and the Rust iris-judge side by side against one fake model and compares
what each did: the request bytes, the log, the journal, the spool, bench, report, prune and the
command line. Run by parity.rs beside it, or by hand:

    python3 -I services/iris-judge/tests/parity_driver.py <path to the Rust iris-judge>

`--measure` instead times a room file to its model request and the idle CPU and memory of both.
Everything happens in temporary directories with a sandboxed HOME."""

import contextlib
import datetime
import http.server
import json
import os
import pathlib
import random
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
PYTHON_JUDGE = [sys.executable, "-I", "-u", str(HERE.parent / "iris_judge.py")]
CASES = HERE.parent / "judge-cases.jsonl"
FAILURES = []


def check(label, python, rust):
    """Record a difference between the two."""
    if python != rust:
        FAILURES.append(f"{label}\n  python: {python!r:.900}\n  rust:   {rust!r:.900}")


class FakeModel:
    """A chat completions endpoint on 127.0.0.1. `answer(user_prompt)` gives the reply text, or
    a (status, body, delay) triple; None closes the connection with no response. `delay` is
    waited before the headers. A body given as a list of pieces instead has `delay` waited
    before each piece, after the headers."""

    def __init__(self, answer):
        outer = self
        self.answer = answer
        self.requests = []
        self.arrived = []
        self.open = 0

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                outer.arrived.append(time.monotonic())
                outer.requests.append(raw)
                outer.open += 1
                try:
                    self.answer_with(raw)
                finally:
                    outer.open -= 1

            def answer_with(self, raw):
                got = outer.answer(json.loads(raw)["messages"][-1]["content"])
                if got is None:
                    self.close_connection = True
                    return
                if isinstance(got, str):
                    body = {"choices": [{"message": {"content": got}}]}
                    got = (200, json.dumps(body).encode(), 0)
                status, data, delay = got
                pieces, gap = (data, delay) if isinstance(data, list) else ([data], 0)
                time.sleep(delay - gap)
                with contextlib.suppress(OSError):
                    self.send_response(status)
                    self.send_header("Content-Length", str(sum(map(len, pieces))))
                    self.end_headers()
                    for piece in pieces:
                        time.sleep(gap)
                        self.wfile.write(piece)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{port}/v1/chat/completions"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class Sandbox:
    """A home of its own for one run of one implementation."""

    def __init__(self, url, extra=()):
        self.home = tempfile.mkdtemp(prefix="iris-judge-parity-")
        self.room = os.path.join(self.home, "room")
        self.spool = os.path.join(self.home, "spool")
        self.judge = os.path.join(self.home, "judge")
        self.env = {
            "HOME": self.home,
            "PATH": os.environ["PATH"],
            "ROOM_DIR": self.room,
            "SPOOL_DIR": self.spool,
            "IRIS_JUDGE_DIR": self.judge,
            "IRIS_JUDGE_URL": url,
            "IRIS_JUDGE_MODE": "all",
            **dict(extra),
        }
        os.makedirs(self.room)
        os.makedirs(self.judge)
        self.name_ms = 0

    def clean(self, text):
        return text.replace(self.home, "<home>")

    def read(self, *parts):
        try:
            with open(os.path.join(self.home, *parts), encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            return ""

    def dialog(self, exchanges):
        body = {
            "exchanges": [{"at": a, "said": s, "reply": r} for a, s, r in exchanges]
        }
        with open(os.path.join(self.judge, "dialog.json"), "w") as fh:
            fh.write(json.dumps(body))

    def stamp(self):
        """A file name stamp: now, and always after the last one."""
        self.name_ms = max(int(time.time() * 1000), self.name_ms + 1)
        return self.name_ms

    def put(
        self, text, route="ignored", heard_ms=None, speaking=False, wav=True, body=None
    ):
        """A recording and its json, as the listener places them: the json linked whole."""
        ms = self.stamp()
        heard = heard_ms or ms
        day = datetime.datetime.fromtimestamp(ms / 1000, datetime.UTC)
        folder = os.path.join(self.room, day.strftime("%Y-%m-%d"))
        os.makedirs(folder, exist_ok=True)
        if wav:
            with open(os.path.join(folder, f"{ms}.wav"), "wb") as fh:
                fh.write(b"RIFF" + text.encode())
        entry = {
            "text": text,
            "route": route,
            "heard_ms": heard,
            "speaking": speaking,
            "wav": f"{ms}.wav",
        }
        tmp = os.path.join(folder, f".{ms}.tmp")
        with open(tmp, "w") as fh:
            fh.write(json.dumps(entry) + "\n" if body is None else body)
        path = os.path.join(folder, f"{ms}.json")
        os.link(tmp, path)
        os.unlink(tmp)
        return path

    def sessions(self):
        found = []
        with contextlib.suppress(FileNotFoundError):
            for name in sorted(os.listdir(self.spool)):
                if not name.endswith(".json"):
                    found.extend([name] if not name.endswith(".wav") else [])
                    continue
                raw = self.read("spool", name)
                with open(os.path.join(self.spool, name[:-5] + ".wav"), "rb") as fh:
                    wav = fh.read()
                found.append((re.sub(r"\d{13}(\.wav|})", r"N\1", raw), wav))
        return found

    def remove(self):
        shutil.rmtree(self.home, ignore_errors=True)


class Daemon:
    def __init__(self, command, box):
        self.box = box
        self.out = os.path.join(box.home, "out")
        self.err = os.path.join(box.home, "err")
        with open(self.out, "w") as out, open(self.err, "w") as err:
            self.proc = subprocess.Popen(
                [*command, "run"], env=box.env, stdout=out, stderr=err
            )
        wait_for(lambda: "iris-judge up:" in box.read("out"), "the daemon to start")
        time.sleep(0.3)

    def settle(self, model, quiet=0.5, limit=20.0):
        """Wait until nothing has been written or asked for `quiet` seconds."""
        seen, since, deadline = None, time.monotonic(), time.monotonic() + limit
        while time.monotonic() < deadline:
            now = (self.box.read("judge", "log.jsonl"), self.box.read("err"))
            if now != seen or model.open:
                seen, since = now, time.monotonic()
            elif time.monotonic() - since > quiet:
                return
            time.sleep(0.02)

    def stop(self):
        self.proc.kill()
        self.proc.wait()

    def result(self):
        """What the daemon left, with what differs from one run to the next masked: the wall
        clock, the latency and the wording of a JSON parse error."""
        latency = re.compile(r'"latency_s": [0-9.e-]+')
        journal = re.compile(r"latency=[0-9.]+s")
        stamp = re.compile(r"\b1\d{12}\b")
        parse = re.compile(r"(skipping \S+\.json: )(?!not an object).*")
        log = latency.sub('"latency_s": L', self.box.read("judge", "log.jsonl"))
        stderr = parse.sub(r"\1<parse error>", self.box.read("err"))
        return {
            "log": stamp.sub("MS", log),
            "journal": self.box.clean(journal.sub("latency=L", self.box.read("out"))),
            "stderr": stamp.sub("MS", self.box.clean(stderr)),
            "spool": [
                (stamp.sub("MS", body), wav) for body, wav in self.box.sessions()
            ],
        }


def wait_for(ready, what, limit=10.0):
    deadline = time.monotonic() + limit
    while not ready():
        if time.monotonic() > deadline:
            raise TimeoutError(f"waited {limit} s for {what}")
        time.sleep(0.01)


def both(label, rust, scenario, answer, extra=()):
    """Run `scenario(box, daemon, model)` once for each and compare all it left behind."""
    results = []
    for command in (PYTHON_JUDGE, [rust]):
        model = FakeModel(answer)
        box = Sandbox(model.url, extra)
        daemon = Daemon(command, box)
        try:
            scenario(box, daemon, model)
            daemon.settle(model)
            results.append({**daemon.result(), "requests": model.requests})
        finally:
            daemon.stop()
            model.close()
            box.remove()
    python, other = results
    for key in python:
        check(f"{label}: {key}", python[key], other[key])
    return python


def load_cases():
    with open(CASES, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def cases_live(rust, mode):
    """Every case of judge-cases.jsonl as talk in the room, one after another, each a quarter
    of an hour from the next so that no case is another's context."""
    cases = load_cases()
    base = int(time.time() * 1000) - len(cases) * 1_000_000
    wanted = {c["text"] for c in cases if c["for_iris"]}

    def answer(prompt):
        last = prompt.split("<<<\n", 1)[1].split("\n>>>", 1)[0]
        return "YES" if last in wanted else "NO"

    def scenario(box, daemon, _model):
        for number, case in enumerate(cases):
            heard = base + number * 1_000_000
            box.dialog(
                [
                    (heard / 1000 - d["ago"], d["said"], d.get("reply", ""))
                    for d in case.get("dialog", [])
                ]
            )
            count = len(case.get("context", []))
            for i, line in enumerate(case.get("context", [])):
                box.put(line, route="other", heard_ms=heard - 6000 * (count - i))
            before = box.read("judge", "log.jsonl").count("\n")
            box.put(case["text"], heard_ms=heard)
            wait_for(
                lambda rows=before: box.read("judge", "log.jsonl").count("\n") > rows,
                f"case {number}",
            )

    extra = {
        "IRIS_JUDGE_MODE": mode,
        "IRIS_JUDGE_MAX_AGE_S": "1000000000",
        "IRIS_JUDGE_MAX_PER_MIN": "100000",
    }
    got = both(f"cases, mode {mode}", rust, scenario, answer, extra)
    return len(cases), len(got["requests"]), len(got["spool"])


def lines(*specs, pause=0.25):
    """A scenario that says `specs` one after another: (text, keyword arguments)."""

    def scenario(box, _daemon, _model):
        start = int(time.time() * 1000)
        for number, (text, options) in enumerate(specs):
            options = dict(options)
            # fixed gaps between the lines, so both see the same ages in the prompt
            options["heard_ms"] = start + 250 * number - options.pop("ago_ms", 0)
            box.put(text, **options)
            time.sleep(pause)

    return scenario


def shed_scenario(box, _daemon, model):
    box.put("hello Iris first", heard_ms=1_900_000_000_000)
    wait_for(lambda: model.requests, "the first request")
    for i in range(5):
        box.put(f"hello Iris number {i}", heard_ms=1_900_000_000_001 + i)
    time.sleep(1.5)


def partial_scenario(box, _daemon, _model):
    now = int(time.time() * 1000)
    path = box.put("unused", body='{"text": "half')
    time.sleep(0.5)
    box.put("hello Iris behind a partial one", heard_ms=now + 1000)
    time.sleep(0.3)
    with open(path, "w") as fh:
        fh.write(
            json.dumps({"text": "Iris whole", "route": "ignored", "heard_ms": now})
        )


def bad_json_scenario(box, _daemon, _model):
    box.put("unused", body="[1]")
    box.put("unused", body="{not json")
    time.sleep(2.5)
    box.put("hello Iris after the bad one")


def new_day_scenario(box, daemon, model):
    """The room loses its day directory and gets it again: the watch must follow."""
    start = int(time.time() * 1000)
    box.put("hello Iris before", heard_ms=start)
    daemon.settle(model)
    shutil.rmtree(box.room)
    os.makedirs(box.room)
    time.sleep(0.3)
    box.put("hello Iris after", heard_ms=start + 1000)


def scenarios(rust):
    yes = lambda _prompt: "YES"
    talk = lines(
        ("the pasta needs ten minutes", {}),
        ("good morning Iris turn on the lamp", {}),
        ("Iris what's the weather", {"route": "wake"}),
        ("and tomorrow", {}),
        ("SELF turn on the lamp", {"speaking": True}),
        ('hello Iris नमस्ते "quoted" \\ \u2028 end', {}),
    )
    both("talk", rust, talk, lambda p: "YES" if "lamp" in p[-90:] else "no.")
    both("off", rust, talk, yes, {"IRIS_JUDGE_MODE": "off"})
    both("name mode", rust, talk, yes, {"IRIS_JUDGE_MODE": "name"})
    both("unparsed", rust, lines(("hello Iris", {})), lambda _p: "perhaps")
    both("late", rust, lines(("hello Iris", {"ago_ms": 20000})), yes)
    both(
        "answer too late",
        rust,
        lines(("hello Iris", {})),
        lambda _p: (200, b'{"choices":[{"message":{"content":"YES"}}]}', 1.0),
        {"IRIS_JUDGE_MAX_AGE_S": "0.6"},
    )
    both(
        "superseded",
        rust,
        lines(("hello Iris please", {}), ("Iris stop", {"route": "wake"}), pause=0.2),
        lambda _p: (200, b'{"choices":[{"message":{"content":"YES"}}]}', 0.8),
    )
    both("missing wav", rust, lines(("hello Iris", {"wav": False})), yes)
    both(
        "rate cap",
        rust,
        lines(*[(f"plain talk {i}", {}) for i in range(3)], ("hey Iris", {})),
        lambda _p: "NO",
        {"IRIS_JUDGE_MAX_PER_MIN": "2", "IRIS_JUDGE_CONTEXT_N": "0"},
    )
    both(
        "queue shed",
        rust,
        shed_scenario,
        lambda p: (200, b'{"choices":[{"message":{"content":"NO"}}]}', 1.0),
        {"IRIS_JUDGE_MAX_AGE_S": "1000000000", "IRIS_JUDGE_CONTEXT_N": "0"},
    )
    two = lines(("hello Iris", {}), ("hello Iris again", {}))
    both("502 backs off", rust, two, lambda _p: (502, b"bad gateway", 0))
    both("404 does not", rust, two, lambda _p: (404, b"no", 0))
    both("closed with no response", rust, two, lambda _p: None)
    both("empty choices", rust, two, lambda _p: (200, b'{"choices": []}', 0))
    both(
        "timeout",
        rust,
        two,
        lambda _p: (200, b"{}", 1.0),
        {"IRIS_JUDGE_TIMEOUT_S": "0.3"},
    )
    apart = lines(("hello Iris", {}), ("hello Iris again", {}), pause=2.0)
    reply = b'{"choices":[{"message":{"content":"YES"}}]}'
    short = {"IRIS_JUDGE_TIMEOUT_S": "0.5"}
    both(
        "body stalls after the headers",
        rust,
        apart,
        lambda _p: (200, [reply], 1.0),
        short,
    )
    pieces = [reply[i : i + 1] for i in range(len(reply))]
    got = both("body in pieces", rust, apart, lambda _p: (200, pieces, 0.03), short)
    check("body in pieces: outlasts the timeout and is taken", 2, len(got["spool"]))
    both("refused", rust, two, yes, {"IRIS_JUDGE_URL": "http://127.0.0.1:1/v1"})
    both("no model", rust, two, yes, {"IRIS_JUDGE_URL": ""})
    both(
        "bad settings",
        rust,
        lines(("hello Iris", {})),
        yes,
        {"IRIS_JUDGE_TIMEOUT_S": "abc", "IRIS_JUDGE_MAX_PER_MIN": "0"},
    )
    both("partial json", rust, partial_scenario, yes)
    both("bad json", rust, bad_json_scenario, yes)
    both("room removed and made again", rust, new_day_scenario, yes)


def run(command, args, box):
    done = subprocess.run(
        [*command, *args],
        env=box.env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done.returncode, box.clean(done.stdout), box.clean(done.stderr)


def mask_latency(text):
    """The two latency columns of a bench table."""
    return re.sub(
        r"\| [0-9]+\.[0-9]{2} \| [0-9]+\.[0-9]{2} \| (\d+) \|$",
        r"| L | L | \1 |",
        text,
        flags=re.MULTILINE,
    )


def bench(rust):
    for flags in (
        ["--show-errors"],
        ["--ignore-dialog", "--repeat=2"],
        ["--mode", "name"],
    ):
        results = []
        for command in (PYTHON_JUDGE, [rust]):
            model = FakeModel(lambda p: "YES" if len(p) % 3 else "NO")
            box = Sandbox(model.url)
            code, out, err = run(command, ["bench", "--cases", str(CASES), *flags], box)
            results.append((code, mask_latency(out), err, model.requests))
            model.close()
            box.remove()
        for name, a, b in zip(("code", "stdout", "stderr", "requests"), *results):
            check(f"bench {flags}: {name}", a, b)


def report_fixture(box):
    now = int(time.time() * 1000)
    rows, outcomes = [], []
    pick = random.Random(7)
    verdicts = ["yes", "no", "late", "error", "shed", "superseded", "skipped"]
    for i in range(600):
        heard = now - pick.randrange(20 * 86_400_000)
        verdict = pick.choice(verdicts)
        sent = verdict not in ("shed", "skipped")
        row = {
            "heard_ms": heard,
            "mode": pick.choice(["all", "name"]),
            "sent": sent,
            "verdict": verdict,
            "latency_s": round(pick.random(), 3) if sent else None,
            "spooled": verdict == "yes" and i % 5 != 0,
            "text": "SECRET",
        }
        if i % 3 == 0:
            row["convo"] = True
        rows.append(row)
        if row["spooled"] and i % 2:
            what = pick.choice(["handled", "ignored", "voiceprint-dropped"])
            outcomes.append({"heard_ms": heard, "outcome": what, "at": heard + 9})
    for name, items in (("log.jsonl", rows), ("outcomes.jsonl", outcomes)):
        with open(os.path.join(box.judge, name), "w") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in items))
            fh.write("not json\n")


def prune_fixture(box):
    today = datetime.datetime.now(datetime.UTC).date()
    for back in range(5):
        folder = os.path.join(box.room, str(today - datetime.timedelta(days=back)))
        os.makedirs(folder)
        for i in range(3):
            with open(os.path.join(folder, f"{i}.wav"), "wb") as fh:
                fh.write(b"x" * 400_000)
    os.makedirs(os.path.join(box.room, "notes"))


def offline(rust):
    """report and prune over the same files."""
    results = []
    state = None
    for command in (PYTHON_JUDGE, [rust]):
        box = Sandbox(
            "",
            {
                "IRIS_JUDGE_LOG_DAYS": "7",
                "IRIS_ROOM_MAX_GB": "0.003",
                "IRIS_ROOM_MIN_FREE_GB": "0.001",
            },
        )
        if state is None:
            report_fixture(box)
            state = {n: box.read("judge", n) for n in ("log.jsonl", "outcomes.jsonl")}
        else:
            for name, text in state.items():
                with open(os.path.join(box.judge, name), "w") as fh:
                    fh.write(text)
        prune_fixture(box)
        out = os.path.join(box.home, "report.md")
        got = {
            "report": run(command, ["report"], box),
            "report 3 days": run(command, ["report", "--days=3"], box),
            "report to a file": (
                run(command, ["report", "--out", out], box),
                box.read("report.md"),
            ),
            "prune": run(command, ["prune"], box),
            "left": sorted(os.listdir(box.room)),
            "log": box.read("judge", "log.jsonl"),
            "outcomes": box.read("judge", "outcomes.jsonl"),
        }
        got["prune"] = (
            got["prune"][0],
            re.sub(r"free [0-9.]+ GB", "free F GB", got["prune"][1]),
            got["prune"][2],
        )
        results.append(got)
        box.remove()
    for key in results[0]:
        check(f"offline: {key}", results[0][key], results[1][key])


def command_line(rust):
    box = Sandbox("")
    box.env["COLUMNS"] = "80"
    box.env["PYTHON_COLORS"] = "0"
    for args in (
        "--help",
        "-h",
        "run --help",
        "bench --help",
        "prune -h",
        "report --help",
        "report --he",
        "",
        "zzz",
        "run extra",
        "run --bogus",
        "--bogus run",
        "bench --bogus",
        "report --days x",
        "report --days",
        "report --days --out",
        "bench --repeat 1.5",
        "bench --r 1",
        "bench --modes rule",
        "bench",
        "bench --cases /no/such/file",
        "bench --ignore-dialog=1",
    ):
        python = run(PYTHON_JUDGE, args.split(), box)
        other = run([rust], args.split(), box)
        check(f"command line {args!r}", python, other)
    box.remove()


def fill_room(room):
    """10,000 files in today's and yesterday's day directories, all older than the daemon."""
    today = datetime.datetime.now(datetime.UTC).date()
    for back, count in ((1, 6000), (0, 4000)):
        folder = pathlib.Path(room, str(today - datetime.timedelta(days=back)))
        folder.mkdir(parents=True)
        for i in range(count // 2):
            (folder / f"{1000 + i}.wav").touch()
            (folder / f"{1000 + i}.json").touch()


def measure(rust, samples=100):
    """Room file to model request, and idle CPU and memory, over a room of 10,000 files."""
    ticks = os.sysconf("SC_CLK_TCK")

    def cpu(pid):
        with open(f"/proc/{pid}/stat") as fh:
            fields = fh.read().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / ticks

    def status(pid):
        with open(f"/proc/{pid}/status") as fh:
            return dict(line.split(":", 1) for line in fh)

    for label, command in (("python", PYTHON_JUDGE), ("rust", [rust])):
        model = FakeModel(lambda _p: "NO")
        box = Sandbox(model.url, {"IRIS_JUDGE_MAX_PER_MIN": "100000"})
        fill_room(box.room)
        daemon = Daemon(command, box)
        time.sleep(2)
        before = cpu(daemon.proc.pid)
        time.sleep(120)
        idle = cpu(daemon.proc.pid) - before
        pick, delays = random.Random(1), []
        before = cpu(daemon.proc.pid)
        for i in range(samples):
            time.sleep(0.15 + pick.random() * 0.1)
            seen = len(model.arrived)
            started = time.monotonic()
            box.put(f"hello Iris {i}")
            wait_for(lambda m=model, n=seen: len(m.arrived) > n, "the request")
            delays.append((model.arrived[seen] - started) * 1000)
        time.sleep(0.5)
        busy = cpu(daemon.proc.pid) - before
        info = status(daemon.proc.pid)
        delays.sort()
        print(
            f"{label}: idle cpu {idle:.2f} s in 120 s ({idle / 1.2:.3f} % of a core); "
            f"rss {info['VmRSS'].strip()}; private {info['RssAnon'].strip()}; "
            f"file to request ms p50 {statistics.median(delays):.1f} "
            f"p95 {delays[int(len(delays) * 0.95) - 1]:.1f} max {delays[-1]:.1f} (n {samples}); "
            f"cpu per utterance {busy / samples * 1000:.1f} ms"
        )
        daemon.stop()
        model.close()
        box.remove()


def main():
    rust = str(pathlib.Path(sys.argv[1]).resolve())
    if "--measure" in sys.argv:
        measure(rust)
        return 0
    command_line(rust)
    offline(rust)
    bench(rust)
    for mode in ("all", "name"):
        count, asked, spooled = cases_live(rust, mode)
        print(f"cases, mode {mode}: {count} said, {asked} asked, {spooled} spooled")
    scenarios(rust)
    print("\n".join(FAILURES) or "parity: no differences")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
