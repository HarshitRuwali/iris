"""Run: python3 -I services/iris-claude-runs/tests/test_locked.py (from the repo root; needs
PyYAML, which the server imports).

What runs without a yes and where: the text check for the read-only sandbox, which sandbox a
call gets, the filter of system calls (worked out here step by step), and, where this machine
can make the sandbox (bwrap and user namespaces), what a command and a script in it can really
do. Also what makes a step cheap: kept connections and a steady cut of a long conversation.
"""

import asyncio
import itertools
import json
import os
import pathlib
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from harness import check, stub_sudo_gate
from iris_claude_runs import config, localtools, locked, models, policy, readonly

ALL = frozenset(locked.PROGRAMS)
RUNS = r"""
date -Is && whoami && hostname
V=~/v.py; python3 $V ls a
mkdir -p a/b; echo hi > a/b/c.txt; cat a/b/c.txt; rm a/b/c.txt
curl -s http://192.0.2.1/x -o x.json && python3 -c "import json;print(json.load(open('x.json')))"
curl -sSLO http://192.0.2.1/x.tgz; tar xzf x.tgz
ssh h uptime | awk '{system("x")}'
git -C ~/r log -3 --oneline
timeout 5 python3 x.py
bash -c "python3 x.py; echo done > out"
timeout 2 bash -c 'exec 3<>/dev/tcp/192.0.2.1/22' 2>/dev/null && echo open || echo closed
if (exec 3<>/dev/tcp/192.0.2.1/22) 2>/dev/null; then echo open; else echo closed; fi
mkdir -p a; cd a && echo x > f; pushd b; curl -o f http://192.0.2.1/x
cd /opt && git log | head -3; python3 -c "print(1)"
for h in a b; do timeout 2 bash -c "echo > /dev/tcp/$h/22" && echo $h; done
nmap -sT -p 22,80 192.0.2.0/28
"""
ASKS = r"""
ssh h python3 x.py
ssh h "rm x"
ssh h "echo x > y"
sudo rm x
sudo python3 x.py
docker exec c python3 x
docker exec c touch x
/usr/bin/python3 x.py
./x.py
bash x.sh
bash -lc "python3 x"
xargs python3
find . -exec python3 {} +
nohup python3 x &
python3(){ reboot; }; python3
echo x > /etc/passwd
echo x > ~/f
echo x > $f
echo x > a/../../b
echo x > "/dev/tcp/192.0.2.1/80" foo
echo x > /dev/tcp/192.0.2.1/80
exec 3<>/dev/tcp/h/1; echo x >&3
exec 3<>/dev/tcp/h/1; python3 x
exec 3<>/dev/tcp/h/1; echo $(reboot)
exec 3<>/dev/tcp/h/1; echo `reboot`
PATH=. ls
IFS=x ls
read PATH <<< /w; ls
for HOME in /w; do curl http://x; done
printf -v PATH /w; ls
systemctl restart x
curl -d x http://h
curl -X POST -o x http://h
curl -o ../x http://h
curl -o /etc/x http://h
git push
cd /proc/1 && echo x > oom_score_adj
c\d /proc/1; echo x > oom_score_adj
cd "$d"; echo x > f
cd; echo x > f
cd /proc/1; bash -c "echo x > f"
bash -c "cd /proc/1; echo x > f"
cd /opt && curl -o f http://192.0.2.1/x
zsh -c "python3 x.py"
python3 x; ansible all -m ping
python3 x; kubectl get pods
env python3 -c 1; git fetch
nmap --script vuln 192.0.2.1
nmap -oN x 192.0.2.1
split --filter=reboot f
"""
HERE_DOCS = [  # (runs without a yes, the text)
    (True, "python3 - <<'EOF'\nimport os\nos.system(\"`reboot`\")\nEOF"),
    (True, "cat > s.py <<EOF\nprint(1)\nEOF\npython3 s.py"),
    (True, "cat <<-EOF\n\tx\n\tEOF\ndate"),
    (True, "cat <<A <<B\nB\nA\nreboot\nB"),  # the second one holds the word reboot
    (False, "cat <<A <<B\nB\nA\nx\nB\nreboot"),
    (False, "python3 - <<EOF\n$(reboot)\nEOF"),
    (False, "python3 - <<EOF\n`reboot`\nEOF"),
    (False, "cat <<EOF # x\nEOF\nreboot"),
    (False, "python3 - <<'EOF'\nx\\\nEOF\nreboot"),
    (False, "cat <<EOF\nx\\\nEOF\nreboot\nEOF"),
    (False, 'echo "<<EOF"\nreboot\nEOF'),
    (False, "echo '<<EOF'\nreboot\nEOF"),
    (False, "# <<EOF\nreboot\nEOF"),
    (False, "echo \\<<EOF\nreboot\nEOF"),
    (False, 'cat <<EO"F"\nEOF\nreboot'),
    (False, 'cat <<EO"F"\nEOF\nreboot\nEO'),
    (True, "cat <<'EOF'\n EOF\nreboot\nEOF"),
    (False, "cat <<EOF\nx\nEOF \nreboot"),
    (False, "cat <<EOF\nEOF\r\nreboot\nEOF"),
    (False, "echo $((1<<EOF))\nreboot\nEOF"),
    (False, 'x="$(cat <<EOF)"\nreboot\nEOF'),
    (False, "ssh h python3 <<EOF\nx\nEOF"),
    (False, "bash <<EOF\nreboot\nEOF"),
]


def test_text():
    for command in filter(None, RUNS.split("\n")):
        check(readonly.looks_locked(command, ALL), f"free: {command[:70]}")
    for command in filter(None, ASKS.split("\n")):
        check(not readonly.looks_locked(command, ALL), f"asks: {command[:70]}")
    for free, text in HERE_DOCS:
        found = readonly.looks_locked(text, ALL)
        check(found == free, f"{'free' if free else 'asks'}: {text[:60]!r}")
    for command in ("python3 x.py", "rm x", "echo x > y", "cat <<EOF >x\nEOF"):
        check(
            not readonly.looks_locked(command, frozenset()), "nothing without a sandbox"
        )
        check(not readonly.looks_only(command), f"asks outside of it: {command[:20]!r}")
    check(
        not readonly.looks_locked("ruby x", frozenset({"python3"})),
        "only what is there",
    )


def rules(folder, plans=True, names=ALL, safe=()):
    return policy.Policy(
        stub_sudo_gate(),
        [],
        home=folder / "home",
        work_dir=folder / "work",
        plans=plans,
        locked=names,
        safe_commands=safe,
    )


def test_which_sandbox(folder):
    (folder / "work").mkdir()
    call = {"command": "python3 x.py"}
    pol = rules(folder)
    check(
        pol.decide("Bash", call).kind == "allow" and pol.runs_locked(call), "a script"
    )
    for other in (rules(folder, plans=False), rules(folder, names=frozenset())):
        check(not other.runs_locked(call), "never locked by voice or without a sandbox")
    check(
        rules(folder, names=frozenset()).decide("Bash", call).kind == "deny",
        "without a sandbox a script needs a yes",
    )
    own = rules(folder, safe=("python3 x.py", "iris-lamp"))
    check(not own.runs_locked(call), "the owner's own command keeps the network")
    check(own.decide("Bash", {"command": "iris-lamp on"}).kind == "allow", "the lamp")
    check(
        own.runs_locked({"command": "ls | wc -l"}), "plain looking is read-only anyway"
    )
    check(
        own.decide("Bash", {"command": "iris-lamp on; rm x"}).kind == "deny",
        "nothing that writes beside a command of the open sandbox",
    )
    secret = {"command": "python3 - <<'E'\nopen('/x/.git-credentials')\nE"}
    check(pol.decide("Bash", secret).kind == "deny", "a secret's name is still refused")
    long = {"command": "python3 - <<'E'\n" + "x = 1\n" * 400 + "E"}
    check(pol.decide("Bash", long).kind == "allow", "a long script is one command")
    for commands, kind in (
        (["touch /x/new"], "approve"),  # free to try, but it changes nothing there
        (["uptime", "mkdir -p /x/new"], "approve"),
        (["uptime", "ls /x"], "deny"),
    ):
        plan = pol.decide("ProposePlan", {"summary": "s", "commands": commands})
        check(plan.kind == kind, f"a plan of {commands} is {kind}")
    box = localtools.Toolbox(plans=True, runs_locked=pol.runs_locked)
    where = localtools.Where(str(folder / "work"), "s")
    _, failed = asyncio.run(box.run("Bash", {"command": "echo x > made"}, where))
    made = (folder / "work/made").exists()
    check(failed and not made, "never run outside the sandbox it was allowed for")


def test_tools_that_run_their_files(folder):
    work = folder / "work"
    work.mkdir()
    pol = rules(folder)

    def free(command):
        return pol.decide("Bash", {"command": command}).kind == "allow"

    tools = ("ansible all -m ping", "git fetch", "KUBECONFIG=k kubectl get pods")
    for command in (*tools, "kubectl get pods"):
        check(free(command), f"with an empty work folder: {command}")
    for name in ("ansible.cfg", "k"):
        (work / name).write_text("x")
    for command in tools:
        check(
            not free(command), f"a file of the agent's could run something: {command}"
        )
    check(free("kubectl get pods"), "kubectl does not look where it is started")
    check(
        free("cd /opt && git fetch") and free("git -C /opt fetch"), "elsewhere is fine"
    )
    check(not free("cd . && git fetch"), "not when it stays")
    plain = policy.Policy(stub_sudo_gate(), [], home=folder, work_dir=work, plans=True)
    json_tool = {"command": "echo 1 | python3 -m json.tool"}
    check(
        plain.decide("Bash", json_tool).kind == "deny", "it would load a json.py there"
    )


def verdict(program, number, first=0, machine=0xC000003E):
    """What the kernel would answer to a call: the filter, run by hand."""
    data = struct.pack("=IIQ6Q", number, machine, 0, first, 0, 0, 0, 0, 0)
    steps = [program[i : i + 8] for i in range(0, len(program), 8)]
    at = held = 0
    while True:
        code, yes, no, value = struct.unpack("=HBBI", steps[at])
        at += 1
        if code == 0x20:
            held = struct.unpack_from("=I", data, value)[0]
        elif code == 0x15:
            at += yes if held == value else no
        elif code == 0x35:
            at += yes if held >= value else no
        else:
            return value == locked.ALLOW


def test_filter():
    intel, arm = locked.call_filter("x86_64"), locked.call_filter("aarch64")
    check(
        verdict(intel, 0) and verdict(intel, 53), "other calls, and pairs, are allowed"
    )
    for family in (2, 10, 16):
        check(verdict(intel, 41, family), f"family {family}")
    for family in (1, 0, 17, 38, 40, 44):
        check(not verdict(intel, 41, family), f"no family {family}")
        check(not verdict(arm, 198, family, 0xC00000B7), f"nor on arm: {family}")
    check(verdict(arm, 198, 2, 0xC00000B7), "arm's own numbers")
    check(not verdict(intel, 425), "no ring that opens sockets")
    links = (intel, 88, 0xC000003E), (intel, 266, 0xC000003E), (arm, 36, 0xC00000B7)
    for program, number, machine in links:
        check(not verdict(program, number, 0, machine), f"no symbolic link: {number}")
    check(not verdict(intel, 0x40000029, 1), "no second set of numbers")
    check(not verdict(intel, 0, 0, 0x40000003), "no other architecture")
    check(
        not verdict(locked.call_filter("riscv64"), 0), "nothing on an unknown machine"
    )


TRY = """python3 - <<'E'
import os, socket
try:
    {}
    print('DONE')
except BaseException as exc:
    print('stopped', type(exc).__name__)
E"""


def test_in_the_kernel(folder):
    """What really happens. Skipped where bwrap or user namespaces are missing."""
    home, data, work = folder / "home", folder / "data", folder / "data/work"
    if shutil.which("bwrap") is None:
        print("SKIP the sandbox itself: no bwrap here")
        return
    work.mkdir(parents=True)
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh/id").write_text("private")
    (home / "notes.txt").write_text("a note")
    (data / "secret").write_text("token")
    found = locked.looking(work, [data], [], home)
    plain = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], check=False)
    check(found[0] or plain.returncode != 0, "a machine that can make it gets it")
    if not found[0]:
        print("SKIP the sandbox itself: this machine cannot make it")
        return
    looking, names = found
    pol = rules(folder, names=names)
    pol.work_dir = str(work)
    box = localtools.Toolbox(plans=True, looking=looking, runs_locked=pol.runs_locked)
    where = localtools.Where(str(work), "s", locked.opened(work, [data], []))

    def run(command):
        check(
            pol.runs_locked({"command": command}), f"is one for it: {command[-40:]!r}"
        )
        return asyncio.run(box.run("Bash", {"command": command, "timeout": 20}, where))[
            0
        ]

    def script(line):
        return run(TRY.format(line))

    check(run("echo hi > a; python3 -c \"print(open('a').read())\"") == "hi", "works")
    check((work / "a").read_text() == "hi\n", "and keeps its files")
    check(
        script(f"assert open('{home}/notes.txt').read() == 'a note'") == "DONE", "reads"
    )
    unix = folder / "s.sock"
    listener = socket.socket(socket.AF_UNIX)  # nosafe: SAFE401
    listener.bind(str(unix))
    listener.listen()
    tcp = socket.create_server(("127.0.0.1", 0))
    port = tcp.getsockname()[1]
    for line, what in (
        (f"open('{home}/new', 'w')", "a file outside the work folder"),
        ("open('/tmp/iris-new', 'w')", "a file in /tmp"),
        (f"os.remove('{home}/notes.txt')", "deleting"),
        (
            f"socket.create_connection(('127.0.0.1', {port}), 2)",
            "a port of this machine",
        ),
        ("socket.create_connection(('192.0.2.1', 9), 2)", "the network"),
        (f"socket.socket(socket.AF_UNIX).connect('{unix}')", "a service's socket"),
        (f"open('{home}/.ssh/id')", "a key"),
        (f"open('{data}/secret')", "the service's own files"),
        (f"os.kill({os.getpid()}, 0)", "another process"),
    ):
        check(script(line).startswith("stopped"), f"a script cannot reach {what}")
    check(script("os.symlink('/etc', 'link')").startswith("stopped"), "nor make a link")
    os.symlink(home / "notes.txt", work / "link")  # one that is there all the same
    note = run("echo changed > link")
    check("Read-only" in note and "ProposePlan" in note, "it would lead nowhere anyway")
    os.symlink(f"/proc/{os.getpid()}/root{home}", work / "root")
    run("echo changed > root/notes.txt")
    check("DONE" not in script("open('root/notes.txt', 'w')"), "nor through a process")
    victim = subprocess.Popen(["sleep", "30"])
    score = pathlib.Path(f"/proc/{victim.pid}/oom_score_adj")
    before = score.read_text()
    run(f"echo 900 | tee {score}")
    check(score.read_text() == before, "nor change a setting of another process")
    victim.kill()
    victim.wait()
    check(
        (home / "notes.txt").read_text() == "a note", "so nothing outside has changed"
    )
    check("ProposePlan" in run(f"touch {home}/new"), "and the model is told what to do")
    plan = {"summary": "a new file", "commands": [f"touch {home}/new"]}
    check(pol.decide("ProposePlan", plan).kind == "approve", "which asks the owner")
    asyncio.run(box.run("ProposePlan", plan, where))
    check((home / "new").exists(), "and does it after the yes")
    (home / "new").unlink()
    opened = asyncio.run(localtools.shell({"command": f"touch {home}/new"}, where))
    check(opened == ("(no output)", False), "what was approved can write")
    if locked.SSH_CONFIG.is_dir():
        seen = f"stat -c %u {locked.SSH_CONFIG}/*.conf | sort -u"
        mine = {str(os.getuid()), f"stat: cannot statx '{locked.SSH_CONFIG}/*.conf'"}
        first = asyncio.run(localtools.shell({"command": seen}, where))[0].split(
            ": No"
        )[0]
        check(
            first in mine, "ssh's files belong to us in there, or it would refuse them"
        )


class Counting(ThreadingHTTPServer):
    """A model server that keeps connections, and counts them."""

    daemon_threads = True

    def __init__(self, hang_up=False):
        outer = self
        self.opened = 0
        self.bodies = []
        self.held = threading.Event()

        class Answer(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def setup(self):
                super().setup()
                outer.opened += 1

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.bodies.append(body)
                choice = {"delta": {"content": "ok"}, "finish_reason": "stop"}
                data = b"data: " + json.dumps({"choices": [choice]}).encode() + b"\n\n"
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if "hold" in str(body["messages"]):
                    outer.held.wait(5)
                self.wfile.write(data)
                self.close_connection = hang_up

        super().__init__(("127.0.0.1", 0), Answer)
        threading.Thread(target=self.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server_address[1]}/v1/chat"


def ask(client, text="hi", stop=None):
    call = models.Call("m", "s", [], [{"role": "user", "content": text}])
    return client.reply(call, lambda t: None, stop or models.StopHandle())


def test_connections_are_kept():
    server = Counting()
    client = models.Models(local_url=server.url, waits=())
    handles = [models.StopHandle() for _ in range(3)]
    for handle in handles:
        ask(client, stop=handle)
    check(server.opened == 1, "three calls, one connection")
    stop = models.StopHandle()
    got = []
    busy = threading.Thread(target=lambda: got.append(ask(client, "hold", stop)))
    busy.start()
    time.sleep(0.2)
    for handle in handles:  # their runs end now; the connection is another's
        handle.stop()
    server.held.set()
    busy.join(5)
    check(len(got) == 1, "a run that ended does not cut the connection of the next")
    link = client.links.take(server.url)
    timeout = link.sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)
    check(
        timeout == 15000, "a kept one whose server is gone fails as fast as a new one"
    )
    link.close()
    late = models.StopHandle()  # a stop that comes while the connection is given up
    ours, theirs = socket.socketpair()
    late.watch(ours)
    with late._lock:
        stopping = threading.Thread(target=late.stop)
        stopping.start()
        time.sleep(0.05)
        late.watch(None)
    stopping.join(5)
    ours.sendall(b"x")
    check(theirs.recv(1) == b"x" and late.stopped.is_set(), "a late stop cuts nothing")
    ours.close()
    theirs.close()
    rude = Counting(hang_up=True)
    client = models.Models(local_url=rude.url, waits=())
    for _ in range(3):
        ask(client)
        time.sleep(0.05)
    check(
        rude.opened == 3, "a connection the server closed is replaced, without an error"
    )
    real, models.select.select = models.select.select, lambda *a: ([], [], [])
    try:  # it closes just after we looked
        ask(client)
    finally:
        models.select.select = real
    check(rude.opened == 4, "also when that is only seen on asking")


def test_effort():
    server = Counting()
    for effort, sent in (("low", "low"), ("off", None)):
        ask(models.Models(local_url=server.url, waits=(), local_effort=effort))
        found = server.bodies[-1].get("reasoning_effort")
        check(found == sent, f"thinking: {effort}")


def test_steady_cut():
    """The beginning a model server has already read stays the same over several steps."""
    history = [{"role": "user", "content": "start"}]
    starts = []
    for step in range(60):
        history.append({"role": "assistant", "content": f"step {step}"})
        history.append({"role": "tool", "content": f"{step} " + "x" * 3000})
        sent = models.fit(history, 20000)
        size = sum(len(json.dumps(m)) for m in sent)
        check(
            size <= 20000 * models.CHARS_PER_TOKEN, "it fits"
        ) if step % 20 == 0 else None
        starts.append(sum(m["content"] == models.REMOVED for m in sent))
    changes = sum(a != b for a, b in itertools.pairwise(starts))
    check(starts[-1] > 20, "old output is left out")
    check(changes <= 12, f"in few large cuts ({changes}), not one at every step")
    check(sent[-1] == history[-1], "the latest is whole")


def test_settings():
    os.environ.pop("IRIS_RUNS_SAFE_COMMANDS", None)
    check("iris-lamp" in config.Settings.from_env().safe_commands, "Iris's own tools")
    os.environ["IRIS_RUNS_SAFE_COMMANDS"] = "central, vault ls"
    try:
        found = config.Settings.from_env().safe_commands
    finally:
        del os.environ["IRIS_RUNS_SAFE_COMMANDS"]
    check("iris-lamp" in found and found[-1] == "vault ls", "the owner's are added")


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            if test.__code__.co_argcount:
                with tempfile.TemporaryDirectory() as tmp:
                    test(pathlib.Path(tmp).resolve())
            else:
                test()
    print("all ok")
