#!/usr/bin/env python3
"""Run: python3 -I services/iris-app/tests/test_app.py (from the repo root; needs openssl).

iris-app over real HTTP, against a fake agent that speaks the runs API and a fake push
service that checks the signature: pairing and who may ask, the feed, one job per message, a
reply that grows, approvals (answered here, elsewhere, late, twice, by the wrong device), what a
restart keeps, and when the phone rings.
"""

import base64
import gzip
import http.client
import json
import pathlib
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from iris_app import agent as agent_module
from iris_app import hub as hub_module
from iris_app import push, server
from iris_app.agent import Agent, AgentError
from iris_app.hub import Hub
from iris_app.store import CODE_TRIES, NameTaken, Store

LOGIN = "owner@example.com"
HOST = "box.example.ts.net:8443"
hub_module.RETRY_S = 0.05
hub_module.POLL_S = 3600  # the tests look for approvals themselves


class FakeAgent:
    """The runs API as the agent serves it: runs are made by a POST and driven by the test."""

    def __init__(self):
        self.runs = {}
        self.started = []
        self.answers = []
        self.refuse = 0
        self.swallow = False  # do what is asked, but give no answer
        self.lock = threading.Condition()
        self.version = 1
        self.versions = False  # an older agent has none; most tests look by themselves
        self.looks = 0
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, status, doc):
                data = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                fake.get(self)

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                fake.post(self, json.loads(self.rfile.read(size) or b"null"))

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(
            target=self.httpd.serve_forever, args=(0.02,), daemon=True
        ).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def waiting(self, h):
        self.looks += 1
        held = re.search(r"&seen=(\d+)&wait=(\d+)", h.path)
        with self.lock:
            if held and self.versions:
                self.lock.wait_for(
                    lambda: self.version != int(held.group(1)), int(held.group(2))
                )
            more = {"version": self.version} if self.versions else {}
        waiting = [
            r["doc"]
            for r in self.runs.values()
            if r["doc"]["status"] == "waiting_for_approval"
        ]
        return h.reply(self.refuse or 200, {"runs": waiting, **more})

    def get(self, h):
        if h.headers.get("Authorization") != "Bearer agent-token":
            return h.reply(401, {})
        if h.path == "/v1/runs":
            return h.reply(200, {"runs": [r["doc"] for r in self.runs.values()][::-1]})
        if h.path.startswith("/v1/runs?"):
            return self.waiting(h)
        run = self.runs.get(h.path.split("/")[3])
        if run is None:
            return h.reply(404, {})
        if not h.path.endswith("/events"):
            return h.reply(200, run["doc"])
        h.send_response(200)
        h.end_headers()
        at = int(h.headers.get("Last-Event-ID") or -1) + 1
        run["readers"] = run.get("readers", 0) + 1
        mine = run["cut"] = run.get("cut", 0)
        while True:
            with self.lock:
                self.lock.wait_for(
                    lambda n=at: (
                        len(run["events"]) > n or run["closed"] or run["cut"] != mine
                    ),
                    10,
                )
                new, closed = run["events"][at:], run["closed"] or run["cut"] != mine
            for event in new:
                h.wfile.write(
                    f"id: {at}\ndata: {json.dumps({**event, 'seq': at})}\n\n".encode()
                )
                at += 1
            h.wfile.flush()
            if closed:
                return None

    def post(self, h, body):
        parts = h.path.split("/")
        if self.refuse:
            return h.reply(self.refuse, {})
        if len(parts) == 3 and self.swallow == "before":
            return self.hang_up(h)
        if len(parts) == 3:
            self.started.append(body)
            run_id = self.make(body["session_id"])
            if self.swallow:
                return self.hang_up(h)
            return h.reply(202, {"run_id": run_id})
        run = self.runs.get(parts[3])
        if parts[4] == "stop":
            self.end(parts[3], "cancelled")
            return h.reply(200, {})
        asked = (run or {"doc": {}})["doc"].get("approval") or {}
        if asked.get("request_id") != body["request_id"]:
            return h.reply(409, {})
        self.answers.append((body["request_id"], body["choice"]))
        run["doc"].pop("approval")
        run["doc"]["status"] = "running"
        self.change()
        return self.hang_up(h) if self.swallow else h.reply(200, {})

    @staticmethod
    def hang_up(h):
        h.close_connection = True

    def make(self, session, age=0):
        run_id = f"run_{len(self.runs)}"
        doc = {
            "run_id": run_id,
            "status": "running",
            "session_id": session,
            "created_at": time.time() - age,
        }
        self.runs[run_id] = {"doc": doc, "events": [], "closed": False}
        return run_id

    def emit(self, run_id, name, **fields):
        with self.lock:
            self.runs[run_id]["events"].append({"event": name, **fields})
            self.lock.notify_all()

    def cut(self, run_id):
        """Drop the connections that follow the run."""
        with self.lock:
            self.runs[run_id]["cut"] += 1
            self.lock.notify_all()

    def ask(self, run_id, request_id, command="touch a", life=3600):
        self.runs[run_id]["doc"].update(
            status="waiting_for_approval",
            approval={
                "request_id": request_id,
                "command": command,
                "description": f"Make a file\nCommands:\n{command}",
                "expires_at": time.time() + life,
            },
        )
        self.change()

    def change(self):
        with self.lock:
            self.version += 1
            self.lock.notify_all()

    def end(self, run_id, status="completed", **fields):
        with self.lock:
            self.version += 1
            self.runs[run_id]["doc"].update(status=status, **fields)
            self.runs[run_id]["closed"] = True
            self.lock.notify_all()


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(  # nosafe: SAFE401
            prefix="iris-app-test-"
        )
        self.folder = pathlib.Path(self.tmp.name)
        (self.folder / "agent.env").write_text("API_SERVER_KEY=agent-token\n")
        self.agent = FakeAgent()
        self.rung = []
        self.start()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.agent.httpd.shutdown)
        self.addCleanup(self.close)

    def start(self):
        self.store = Store(self.folder / "app")
        self.vapid = push.Vapid(self.folder / "app", "mailto:push@example.com")
        self.pusher = push.Pusher(self.store, self.vapid)
        self.hub = Hub(
            self.store,
            Agent(self.agent.url, self.folder / "agent.env"),
            lambda title, tag: self.rung.append(title),
        )
        self.httpd = server.serve(server.App(self.store, self.hub, self.pusher), 0)
        threading.Thread(
            target=self.httpd.serve_forever, args=(0.02,), daemon=True
        ).start()
        self.hub.start()

    def close(self):
        self.hub.stopping.set()
        self.httpd.shutdown()
        self.httpd.server_close()

    def ask(self, method, path, body=None, token=None, **headers):
        """One request as `tailscale serve` hands it on; (status, document, headers)."""
        conn = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_address[1], timeout=20
        )
        head = {"Host": HOST, "Tailscale-User-Login": LOGIN}
        if token:
            head["Cookie"] = f"iris_app={token}"
        if method != "GET":
            head |= {"Content-Type": "application/json", "Origin": f"https://{HOST}"}
        head |= {k.replace("_", "-"): v for k, v in headers.items()}
        head = {k: v for k, v in head.items() if v is not None}
        conn.request(method, path, None if body is None else json.dumps(body), head)
        reply = conn.getresponse()
        raw = reply.read()
        conn.close()
        is_json = reply.headers["Content-Type"] == "application/json"
        return reply.status, json.loads(raw) if is_json else raw, reply.headers

    def pair(self, name="phone"):
        code = self.store.new_code()
        status, _, headers = self.ask("POST", "/v1/pair", {"code": code, "name": name})
        self.assertEqual(status, 200)
        return headers["Set-Cookie"].split(";")[0].split("=", 1)[1]

    def say(self, token, text="hello", client_id="message-0001", **more):
        body = {"client_id": client_id, "text": text, **more}
        return self.ask("POST", "/v1/messages", body, token)

    def said(self, token, text="hello", client_id="message-0001", state="sent", **more):
        """Send a message and wait until it has been handed over."""
        self.assertEqual(self.say(token, text, client_id, **more)[0], 202)
        return self.item(f"me-{client_id}", state=state)

    def until(self, check, what, limit=6):
        end = time.monotonic() + limit
        while time.monotonic() < end:
            value = check()
            if value:
                return value
            time.sleep(0.01)
        return self.fail(f"never came: {what}")

    def item(self, item, limit=6, **want):
        """The item once it has these values."""

        def ready():
            now = self.store.get(item)
            return (
                now if now and all(now.get(k) == v for k, v in want.items()) else None
            )

        return self.until(ready, f"{item} {want}, is {self.store.get(item)}", limit)


class Access(Case):
    def test_the_page_needs_the_tailnet_login_only(self):
        for path in server.FILES:
            status, data, headers = self.ask("GET", path)
            self.assertEqual((status, bool(data)), (200, True), path)
            self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.ask("GET", "/", Tailscale_User_Login=None)[0], 403)
        self.assertEqual(self.ask("GET", "/../store.py", token=self.pair())[0], 404)

    def test_nothing_else_without_a_paired_device(self):
        token = self.pair()
        for method, path in (
            ("GET", "/v1/feed"),
            ("GET", "/v1/me"),
            ("GET", "/v1/notice"),
            ("POST", "/v1/messages"),
            ("POST", "/v1/approvals/abc"),
            ("POST", "/v1/runs/run_0/stop"),
            ("PUT", "/v1/push"),
            ("DELETE", "/v1/push"),
            ("POST", "/v1/push/test"),
        ):
            body = None if method == "GET" else {}
            self.assertEqual(self.ask(method, path, body)[0], 401, path)
            self.assertEqual(self.ask(method, path, body, "x" * 43)[0], 401, path)
            other = self.ask(
                method, path, body, token, Tailscale_User_Login="guest@example.com"
            )
            self.assertEqual(other[0], 401, "a stolen cookie under another login")
            nobody = self.ask(method, path, body, token, Tailscale_User_Login=None)
            self.assertEqual(nobody[0], 403)
        self.assertEqual(self.ask("GET", "/v1/me", token=token)[0], 200)
        bearer = self.ask("GET", "/v1/me", Authorization=f"Bearer {token}")
        self.assertEqual(bearer[1]["device"], "phone")

    def test_the_cookie_is_out_of_reach_of_scripts_and_other_sites(self):
        body = {"code": self.store.new_code(), "name": "phone"}
        cookie = self.ask("POST", "/v1/pair", body)[2]["Set-Cookie"]
        for flag in ("HttpOnly", "Secure", "SameSite=Strict"):
            self.assertIn(flag, cookie)
        saved = (self.folder / "app/app.db").read_bytes()
        self.assertNotIn(cookie.split(";")[0].split("=", 1)[1].encode(), saved)

    def test_a_change_from_another_site_is_refused(self):
        token = self.pair()
        for origin in ("https://evil.example", "null", f"http://{HOST}"):
            self.assertEqual(self.say(token)[0], 202)
            reply = self.ask("POST", "/v1/push/test", {}, token, Origin=origin)
            self.assertEqual(reply[0], 403, origin)
        plain = self.ask("POST", "/v1/push/test", {}, token, Content_Type="text/plain")
        self.assertEqual(plain[0], 415)

    def test_a_code_works_once(self):
        code = self.store.new_code()
        spaced = f"{code[:4]} {code[4:]}"
        self.assertEqual(
            self.ask("POST", "/v1/pair", {"code": spaced, "name": "a"})[0], 200
        )
        self.assertEqual(
            self.ask("POST", "/v1/pair", {"code": code, "name": "b"})[0], 403
        )

    def test_a_second_phone_does_not_push_out_the_first(self):
        first = self.pair("phone")
        body = {"code": self.store.new_code(), "name": "phone"}
        self.assertEqual(self.ask("POST", "/v1/pair", body)[0], 409)
        self.assertEqual(self.ask("GET", "/v1/me", token=first)[0], 200)
        self.assertEqual(self.ask("POST", "/v1/pair", {**body, "name": "two"})[0], 200)
        with self.assertRaises(NameTaken):
            self.store.pair(self.store.new_code(), "two", LOGIN)

    def test_a_malformed_cookie_of_another_service_does_no_harm(self):
        cookie = 'other="a;b c@=1; {x; iris_app=' + self.pair() + "; z"
        self.assertEqual(self.ask("GET", "/v1/me", Cookie=cookie)[0], 200)

    def test_what_is_left_of_a_refused_request_is_not_the_next_one(self):
        token = self.pair()
        hidden = b"GET /v1/notice HTTP/1.1\r\nHost: x\r\n\r\n"
        for method, extra in (
            ("POST", f"Origin: https://evil.example\r\nContent-Length: {len(hidden)}"),
            ("POST", "Transfer-Encoding: chunked"),
            ("GET", "Transfer-Encoding: chunked"),
            ("GET", f"Content-Length: {len(hidden)}"),
        ):
            head = f"{method} /v1/me HTTP/1.1\r\nHost: {HOST}\r\n"
            head += f"Tailscale-User-Login: {LOGIN}\r\nCookie: iris_app={token}\r\n"
            got = b""
            with socket.create_connection(
                self.httpd.server_address, timeout=10
            ) as conn:
                conn.sendall(f"{head}{extra}\r\n\r\n".encode() + hidden)
                try:
                    while chunk := conn.recv(65536):
                        got += chunk
                except ConnectionResetError:
                    pass  # closed with something unread: that is what is wanted
            self.assertEqual(got.count(b"HTTP/1.1 "), 1, extra)

    def test_a_code_is_void_after_a_few_guesses(self):
        code = self.store.new_code()
        for _ in range(CODE_TRIES):
            self.assertIsNone(self.store.pair("nope", "a", LOGIN))
        self.assertIsNone(self.store.pair(code, "a", LOGIN))

    def test_a_code_grows_old(self):
        code = self.store.new_code()
        value = json.loads(self.store.meta("code"))
        self.store.set_meta("code", json.dumps({**value, "until": time.time() - 1}))
        self.assertIsNone(self.store.pair(code, "a", LOGIN))

    def test_a_removed_phone_is_out(self):
        token = self.pair()
        self.assertTrue(self.store.revoke("phone"))
        self.assertEqual(self.ask("GET", "/v1/feed", token=token)[0], 401)

    def test_bad_requests(self):
        token = self.pair()
        for body in (
            {},
            {"client_id": "short", "text": "x"},
            {"client_id": "message-0001", "text": "  "},
            {"client_id": "message-0001", "text": "x" * (server.MAX_TEXT + 1)},
            {"client_id": "message-0001", "text": 5},
            [],
        ):
            self.assertEqual(self.ask("POST", "/v1/messages", body, token)[0], 400)
        self.assertEqual(self.ask("GET", "/v1/feed?after=x", token=token)[0], 400)
        big = {"client_id": "message-0001", "text": "x" * 70000}
        self.assertEqual(self.ask("POST", "/v1/messages", big, token)[0], 413)
        self.assertEqual(self.agent.started, [])


class Chat(Case):
    def test_a_reply_grows_and_ends_with_the_agents_own_text(self):
        token = self.pair()
        self.said(token, "how full is the disk?")
        self.assertEqual(self.agent.started[0]["input"], "how full is the disk?")
        self.agent.emit("run_0", "message.delta", delta="Let me ")
        self.agent.emit("run_0", "message.delta", delta="look.")
        self.agent.emit("run_0", "tool.started", tool="terminal", preview="df -h /")
        self.item("iris-run_0", state="running", text="Let me look.", doing="df -h /")
        self.agent.emit("run_0", "message.delta", delta="It is half full.")
        self.agent.end("run_0", output="It is half full.")
        self.item("iris-run_0", state="done", text="It is half full.", doing="")
        self.assertEqual(self.rung, [], "a short job does not ring")

    def test_the_same_message_never_starts_two_jobs(self):
        token = self.pair()
        for _ in range(3):
            self.said(token)
        self.assertEqual(len(self.agent.started), 1)

    def test_one_conversation_until_a_new_chat(self):
        token = self.pair()
        self.said(token, client_id="message-0001")
        self.said(token, client_id="message-0002")
        self.said(token, client_id="message-0003", new_chat=True)
        self.said(token, client_id="message-0004")
        one, two, three, four = (s["session_id"] for s in self.agent.started)
        self.assertEqual((one, three), (two, four))
        self.assertNotEqual(one, three)

    def test_a_dropped_stream_goes_on_where_it_was(self):
        self.said(self.pair())
        self.agent.emit("run_0", "message.delta", delta="One ")
        self.agent.emit("run_0", "tool.started", tool="t", preview="x")
        self.item("iris-run_0", text="One ")
        self.agent.cut("run_0")
        self.until(lambda: self.agent.runs["run_0"]["readers"] > 1, "a new connection")
        self.agent.emit("run_0", "tool.started", tool="t", preview="y")
        self.item("iris-run_0", text="One ", doing="y")
        self.agent.end("run_0", output="")
        self.item("iris-run_0", state="done", text="One ")

    def test_failures_are_said(self):
        token = self.pair()
        self.agent.refuse = 429
        item = self.said(token, client_id="message-0001", state="failed")
        self.assertEqual(item["error"], hub_module.BUSY)
        self.agent.refuse = 500
        item = self.said(token, client_id="message-0002", state="failed")
        self.assertEqual(item["error"], hub_module.UNREACHABLE)
        self.agent.refuse = 0
        self.said(token, client_id="message-0003")
        self.agent.end("run_0", "failed")
        self.item("iris-run_0", state="failed", error="This job failed.")

    def test_stop(self):
        token = self.pair()
        self.said(token)
        self.assertEqual(self.ask("POST", "/v1/runs/run_0/stop", {}, token)[0], 200)
        self.item("iris-run_0", state="stopped")
        self.agent.make("iris-voice-1")
        self.assertEqual(self.ask("POST", "/v1/runs/run_1/stop", {}, token)[0], 404)

    def test_a_long_job_rings_when_it_is_done(self):
        self.said(self.pair())
        with self.store.change() as db:
            db.execute("UPDATE items SET at = at - ?", (hub_module.LONG_JOB_S + 5,))
        self.agent.end("run_0", output="Done.")
        self.item("iris-run_0", state="done")
        self.until(lambda: self.rung == ["Iris has finished a job"], "the ring")

    def test_a_lost_answer_does_not_start_the_job_twice(self):
        token = self.pair()
        self.said(token, "first")
        self.agent.swallow = True
        self.said(token, "second", "message-0002")
        self.agent.end("run_1", output="Once.")
        self.item("iris-run_1", state="done", text="Once.")
        self.assertEqual(len(self.agent.started), 2)

    def test_a_lost_message_is_not_taken_for_an_earlier_job(self):
        token = self.pair()
        session = self.said(token)["session"]
        self.agent.make(
            session, age=60
        )  # one of this conversation the app never showed
        self.agent.swallow = "before"
        item = self.said(token, "second", "message-0002", state="failed")
        self.assertEqual(item["error"], hub_module.UNSURE)
        self.assertIsNone(self.store.get("iris-run_1"))

    def test_not_sure_is_said(self):
        token = self.pair()
        self.agent.httpd.shutdown()  # it takes connections and never answers
        self.addCleanup(setattr, agent_module, "TIMEOUT_S", agent_module.TIMEOUT_S)
        agent_module.TIMEOUT_S = 0.2
        item = self.said(token, state="failed")
        self.assertEqual(item["error"], hub_module.UNSURE)

    def test_the_end_counts_also_when_the_agent_is_gone_right_after(self):
        self.said(self.pair())
        self.until(lambda: self.agent.runs["run_0"].get("readers"), "a reader")
        self.agent.emit("run_0", "run.completed", output="Done it.")
        with self.agent.lock:
            run = self.agent.runs.pop("run_0")
            run["closed"] = True
            self.agent.lock.notify_all()
        self.item("iris-run_0", state="done", text="Done it.")

    def test_a_database_that_is_busy_for_a_while(self):
        self.said(self.pair())
        real, left = self.store.update, [3]

        def update(*args, **fields):
            if left[0] and fields.get("state") == "done":
                left[0] -= 1
                raise sqlite3.OperationalError("database is locked")
            return real(*args, **fields)

        self.store.update = update
        self.agent.end("run_0", output="Done.")
        self.item("iris-run_0", state="done")
        self.assertEqual(left, [0])

    def test_waiting_for_a_yes_ends_with_the_answer(self):
        self.said(self.pair())
        self.agent.emit("run_0", "approval.request")
        self.item("iris-run_0", doing="Waiting for your yes")
        self.agent.emit("run_0", "approval.responded", choice="once")
        self.item("iris-run_0", doing="")


class Feed(Case):
    def test_each_change_comes_once_and_wakes_who_waits(self):
        token = self.pair()
        self.store.add("a", "note", {"text": "1"})
        self.store.add("b", "note", {"text": "2"})
        first = self.ask("GET", "/v1/feed", token=token)[1]
        self.assertEqual([i["id"] for i in first["items"]], ["a", "b"])
        threading.Timer(0.3, self.store.update, ("a",), {"text": "3"}).start()
        began = time.monotonic()
        path = f"/v1/feed?after={first['seq']}&wait=10"
        second = self.ask("GET", path, token=token)[1]
        self.assertLess(time.monotonic() - began, 1.5)
        self.assertEqual([(i["id"], i["text"]) for i in second["items"]], [("a", "3")])
        third = self.ask("GET", f"/v1/feed?after={second['seq']}", token=token)[1]
        self.assertEqual((third["items"], third["seq"]), ([], second["seq"]))

    def test_a_post_from_another_process_reaches_a_page_that_waits(self):
        token = self.pair()
        self.store.add("a", "note", {"text": "1"})
        got = []

        def wait():
            began = time.monotonic()
            items = self.ask("GET", "/v1/feed?after=1&wait=15", token=token)[1]["items"]
            got.append(
                (time.monotonic() - began, [(i["kind"], i["text"]) for i in items])
            )

        page = threading.Thread(target=wait)
        page.start()
        time.sleep(0.3)
        done = subprocess.run(
            [sys.executable, "-m", "iris_app", "--post"],
            input="Good morning.",
            text=True,
            env={"IRIS_APP_DIR": str(self.folder / "app"), "PATH": "/usr/bin:/bin"},
            cwd=pathlib.Path(__file__).resolve().parent.parent,
            check=False,
        )
        page.join()
        self.assertEqual((done.returncode, got[0][1]), (0, [("note", "Good morning.")]))
        self.assertLess(got[0][0], 8)

    def test_only_the_newest_are_kept_and_no_seq_comes_twice(self):
        from iris_app import store as store_module

        store_module.KEEP_ITEMS, before = 5, store_module.KEEP_ITEMS
        self.addCleanup(setattr, store_module, "KEEP_ITEMS", before)
        for n in range(8):
            self.store.add(f"n{n}", "note", {"text": str(n)})
        seq, items = self.store.feed(0, 0)
        self.assertEqual([i["id"] for i in items], ["n3", "n4", "n5", "n6", "n7"])
        self.assertEqual(seq, 8)


class Approvals(Case):
    def card(self, session="iris-app-1", request_id="req1", **more):
        run_id = self.agent.make(session)
        self.agent.ask(run_id, request_id, **more)
        self.hub.look()
        return self.store.get(f"approval-{request_id}")

    def test_a_yes_goes_to_the_agent_once(self):
        token = self.pair()
        card = self.card(command="touch a\ntouch b")
        self.assertEqual(card["summary"], "Make a file")
        self.assertEqual(card["commands"], "touch a\ntouch b")
        self.assertEqual((card["state"], card["from"]), ("pending", "phone"))
        self.assertEqual(self.rung, ["Iris needs a yes"])
        reply = self.ask("POST", "/v1/approvals/req1", {"choice": "once"}, token)
        self.assertEqual((reply[0], reply[1]["state"]), (200, "approved"))
        again = self.ask("POST", "/v1/approvals/req1", {"choice": "deny"}, token)
        self.assertEqual((again[0], again[1]["state"]), (409, "approved"))
        self.assertEqual(self.agent.answers, [("req1", "once")])
        self.hub.look()
        self.assertEqual(self.store.get("approval-req1")["state"], "approved")

    def test_a_no(self):
        token = self.pair()
        self.card()
        reply = self.ask("POST", "/v1/approvals/req1", {"choice": "deny"}, token)
        self.assertEqual(reply[1]["state"], "denied")
        self.assertEqual(self.agent.answers, [("req1", "deny")])

    def test_only_a_clear_answer_counts(self):
        token = self.pair()
        self.card()
        for body in ({}, {"choice": "always"}, {"choice": True}, {"choice": "ONCE"}):
            self.assertEqual(
                self.ask("POST", "/v1/approvals/req1", body, token)[0], 400
            )
        gone = self.ask("POST", "/v1/approvals/other", {"choice": "once"}, token)
        self.assertEqual(gone[0], 404)
        self.assertEqual(self.agent.answers, [])

    def test_two_answers_at_once_give_one(self):
        self.card()
        results = []
        threads = [
            threading.Thread(
                target=lambda c=c: results.append(self.hub.answer("req1", c)[0])
            )
            for c in ("once", "deny") * 4
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((results.count(True), len(self.agent.answers)), (1, 1))

    def test_answered_elsewhere_closes_the_card(self):
        self.card()
        self.agent.end("run_0")
        self.hub.look()
        self.assertEqual(self.store.get("approval-req1")["state"], "closed")

    def test_too_late_is_said(self):
        token = self.pair()
        self.card()
        self.agent.runs["run_0"]["doc"].pop("approval")
        reply = self.ask("POST", "/v1/approvals/req1", {"choice": "once"}, token)
        self.assertEqual((reply[0], reply[1]["state"]), (409, "closed"))
        self.assertEqual(self.store.get("approval-req1")["state"], "closed")

    def test_an_answer_the_agent_refused_can_be_given_again(self):
        token = self.pair()
        self.card()
        self.agent.refuse = 500
        reply = self.ask("POST", "/v1/approvals/req1", {"choice": "once"}, token)
        self.assertEqual(reply[0], 502)
        self.hub.look()
        self.assertEqual(self.store.get("approval-req1")["state"], "pending")
        self.assertFalse(self.hub.up)
        self.agent.refuse = 0
        reply = self.ask("POST", "/v1/approvals/req1", {"choice": "once"}, token)
        self.assertEqual(reply[1]["state"], "approved")

    def test_an_answer_that_was_not_confirmed_is_not_called_missed(self):
        self.card()
        self.agent.swallow = True
        with self.assertRaises(AgentError):
            self.hub.answer("req1", "once")
        self.assertEqual(self.agent.answers, [("req1", "once")])
        self.assertEqual(self.hub.answer("req1", "once"), (False, "unsure"))
        card = self.store.get("approval-req1")
        self.assertEqual((card["state"], card["choice"]), ("unsure", "once"))

    def test_a_card_under_way_is_left_alone(self):
        self.card()
        self.store.update("approval-req1", state="answering")
        self.hub.answering.add("approval-req1")
        self.hub.look()
        self.assertEqual(self.store.get("approval-req1")["state"], "answering")
        self.hub.answering.clear()
        self.hub.look()
        self.assertEqual(self.store.get("approval-req1")["state"], "pending")

    def test_who_asks(self):
        self.assertEqual(self.card("iris-voice-5", "r1")["from"], "desk")
        self.assertEqual(self.card("a2a:argus:ctx", "r2")["from"], "argus")

    def test_one_reminder_before_it_lapses(self):
        self.card(life=300)
        self.hub.look()
        self.assertEqual(
            len(self.rung), 1, "a card that never had long is not repeated"
        )
        with self.store.change() as db:
            db.execute("UPDATE items SET at = at - 3000")
        for _ in range(3):
            self.hub.look()
        self.assertEqual(self.rung[1:], ["Iris is still waiting for a yes"])


class Pushed(Case):
    """With an agent that says when something changed."""

    def setUp(self):
        super().setUp()
        self.close()
        self.agent.versions = True
        self.start()

    def test_a_card_comes_at_once_and_goes_at_once(self):
        self.until(lambda: self.agent.looks > 1, "the first looks")
        before = self.agent.looks
        time.sleep(0.6)
        self.assertEqual(self.agent.looks, before, "quiet while nothing changes")
        run_id = self.agent.make("a2a:argus:x")
        for request_id in ("r1", "r2"):
            began = time.monotonic()
            self.agent.ask(run_id, request_id)
            self.item(f"approval-{request_id}", state="pending")
            self.assertLess(time.monotonic() - began, 0.4)
        self.item("approval-r1", state="closed")
        self.agent.end(run_id)
        self.item("approval-r2", state="closed")

    def test_a_card_is_never_locked_for_long(self):
        self.until(lambda: self.agent.looks > 1, "the first looks")
        self.agent.ask(self.agent.make("iris-voice-1"), "r1")
        self.item("approval-r1", state="pending")
        self.store.update("approval-r1", state="answering")  # as a restart leaves one
        self.agent.change()
        self.item("approval-r1", state="pending", limit=2)

    def test_a_look_that_failed_is_made_again_soon(self):
        self.until(lambda: self.agent.looks > 1, "the first looks")
        hub_module.POLL_S, before = 0.05, hub_module.POLL_S
        self.addCleanup(setattr, hub_module, "POLL_S", before)
        real, failures = self.store.add, []

        def add(*args):
            if not failures:
                failures.append(1)
                raise sqlite3.OperationalError("database is locked")
            return real(*args)

        self.store.add = add
        self.agent.ask(self.agent.make("iris-voice-1"), "r1")
        self.item("approval-r1", state="pending", limit=2)
        self.assertEqual(failures, [1])

    def test_it_goes_on_after_the_agent_was_away(self):
        self.until(lambda: self.agent.looks > 1, "the first looks")
        hub_module.POLL_S, before = 0.05, hub_module.POLL_S
        self.addCleanup(setattr, hub_module, "POLL_S", before)
        self.agent.refuse = 500
        self.agent.change()
        self.until(lambda: not self.hub.up, "it notices")
        self.agent.refuse = 0
        self.agent.ask(self.agent.make("iris-voice-1"), "r1")
        self.item("approval-r1", state="pending")
        self.assertTrue(self.hub.up)


class Light(Case):
    def test_answers_are_packed_when_the_phone_can(self):
        token = self.pair()
        for n in range(50):
            self.store.add(f"n{n}", "note", {"text": "The disk is half full. " * 10})
        plain = self.ask("GET", "/v1/feed", token=token)
        self.assertIsNone(plain[2]["Content-Encoding"])
        for path in ("/v1/feed", "/app.js"):
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1])
            head = {
                "Host": HOST,
                "Tailscale-User-Login": LOGIN,
                "Accept-Encoding": "gzip",
            }
            conn.request("GET", path, headers={**head, "Cookie": f"iris_app={token}"})
            reply = conn.getresponse()
            raw = reply.read()
            conn.close()
            self.assertEqual(reply.headers["Content-Encoding"], "gzip")
            self.assertEqual(int(reply.headers["Content-Length"]), len(raw))
            whole = gzip.decompress(raw)
            self.assertLess(len(raw) * 2, len(whole))
            if path == "/v1/feed":
                self.assertEqual(json.loads(whole), plain[1])

    def test_the_files_of_the_page_know_each_other(self):
        marks = set()
        for path in ("/", "/app.js", "/sw.js"):
            found = re.search(
                rb'ersion="(\w{12})"|ERSION = "(\w{12})"', self.ask("GET", path)[1]
            )
            marks.add(found.group(1) or found.group(2))
        self.assertEqual(len(marks), 1)

    def test_an_older_database_is_switched_while_another_program_writes(self):
        folder = self.folder / "old"
        folder.mkdir()
        name = folder / "app.db"
        other = sqlite3.connect(name, check_same_thread=False)  # nosafe: SAFE401
        self.addCleanup(other.close)
        other.execute("CREATE TABLE t(x)")
        other.execute("BEGIN IMMEDIATE")
        timer = threading.Timer(0.4, other.commit)
        timer.start()
        found = Store(folder)
        self.addCleanup(found.close)
        self.assertEqual(found.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_the_worker_is_a_new_one_when_a_file_is_new(self):
        first = self.ask("GET", "/sw.js")[1]
        self.assertNotIn(b"@VERSION@", first)
        self.assertEqual(self.ask("GET", "/sw.js")[1], first)
        page = pathlib.Path(self.tmp.name) / "page"
        shutil.copytree(server.PAGE, page)
        self.addCleanup(setattr, server, "PAGE", server.PAGE)
        server.PAGE = page
        self.assertEqual(self.ask("GET", "/sw.js")[1], first)
        (page / "style.css").write_text("body{}")
        self.assertNotEqual(self.ask("GET", "/sw.js")[1], first)

    def test_a_write_does_not_wait_for_the_disk(self):
        mode = self.store.db.execute("PRAGMA journal_mode").fetchone()[0]
        level = self.store.db.execute("PRAGMA synchronous").fetchone()[0]
        self.assertEqual((mode, level), ("wal", 1))


class Restart(Case):
    def test_nothing_is_lost(self):
        token = self.pair()
        self.said(token)
        self.agent.emit("run_0", "message.delta", delta="Half")
        self.agent.ask("run_0", "req1")
        self.hub.look()
        self.store.update("approval-req1", state="answering")
        self.close()
        body = {"text": "x", "state": "sending", "session": "iris-app-lost"}
        self.store.add("me-lost", "me", body)
        self.store.add("me-had", "me", {**body, "session": "iris-app-had"})
        self.agent.make("iris-app-had")
        self.store.close()
        self.start()
        self.assertEqual(self.ask("GET", "/v1/me", token=token)[0], 200)
        self.item("me-had", state="sent")
        self.item("iris-run_1", state="running")
        self.item("me-lost", state="failed", error=hub_module.UNSURE)
        self.hub.look()
        self.item("approval-req1", state="pending")
        self.assertEqual(self.hub.answer("req1", "once"), (True, "approved"))
        self.agent.end("run_0", output="Half full.")
        self.item("iris-run_0", state="done", text="Half full.")
        self.assertEqual(len(self.agent.started), 1)

    def test_a_job_the_agent_forgot(self):
        self.said(self.pair())
        self.close()
        self.agent.runs.clear()
        self.start()
        self.item("iris-run_0", state="failed", error=hub_module.LOST)


class Push(Case):
    def service(self, statuses):
        """A push service that answers with these statuses in turn."""
        got = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                size = int(self.headers.get("Content-Length") or 0)
                got.append((dict(self.headers), self.rfile.read(size)))
                self.send_response(statuses[min(len(got), len(statuses)) - 1])
                self.send_header("Location", "http://127.0.0.1:9/")
                self.send_header("Content-Length", "0")
                self.end_headers()

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(httpd.shutdown)
        return got, f"http://127.0.0.1:{httpd.server_address[1]}"

    def verify(self, token, key):
        """Whether openssl accepts the signature under the public key the phone was given."""
        point = base64.urlsafe_b64decode(key + "=" * (-len(key) % 4))
        head = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")
        (self.folder / "pub.der").write_bytes(head + point)
        text, _, signature = token.rpartition(".")
        raw = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
        self.assertEqual(len(raw), 64)
        numbers = b""
        for part in (raw[:32], raw[32:]):
            part = part.lstrip(b"\0")
            part = b"\0" + part if part[0] & 0x80 else part
            numbers += bytes([2, len(part)]) + part
        (self.folder / "sig").write_bytes(bytes([0x30, len(numbers)]) + numbers)
        args = ["-keyform", "DER", "-verify", str(self.folder / "pub.der")]
        args += ["-signature", str(self.folder / "sig")]
        done = subprocess.run(
            ["openssl", "dgst", "-sha256", *args],
            input=text.encode(),
            capture_output=True,
            check=False,
        )
        return done.returncode == 0

    def test_a_push_is_signed_and_says_nothing(self):
        got, url = self.service([201])
        self.pair()
        self.store.set_push("phone", {"endpoint": f"{url}/abc"})
        self.pusher.start()
        self.pusher.notify("Iris needs a yes", "ask")
        self.until(lambda: self.store.devices()[0]["push_ok"], "the push")
        headers, body = got[0]
        self.assertEqual(body, b"")
        self.assertNotIn("yes", json.dumps(headers))
        token, key = headers["Authorization"].removeprefix("vapid t=").split(", k=")
        claims = json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))
        self.assertEqual(claims["aud"], url)
        self.assertLess(claims["exp"], time.time() + 24 * 3600)
        self.assertTrue(self.verify(token, key))
        self.assertFalse(self.verify("x" + token, key))
        self.store.add("approval-x", "approval", {"state": "pending"})
        self.store.add("approval-y", "approval", {"state": "denied"})
        notice = self.ask("GET", "/v1/notice", token=self.pair("b"))[1]
        want = {"title": "Iris needs a yes", "tag": "ask", "waiting": 1}
        self.assertEqual(notice, want)

    def test_signatures_with_short_numbers(self):
        der = bytes([0x30, 8, 2, 1, 5, 2, 3, 0, 0x80, 1])
        self.assertEqual(
            push.raw_signature(der), bytes(31) + b"\5" + bytes(30) + b"\x80\1"
        )

    def test_an_ended_subscription_is_dropped(self):
        _, url = self.service([410])
        self.pair()
        self.store.set_push("phone", {"endpoint": url})
        self.pusher._try("phone", url)
        self.assertIsNone(self.store.devices()[0]["push"])

    def test_an_error_does_not_end_the_notifications(self):
        got, url = self.service([201])
        for name in ("a", "b"):
            self.pair(name)
            self.store.set_push(name, {"endpoint": f"{url}/{name}"})
        real, failures = self.store.push_worked, []

        def broken(name):
            if name == "a":
                failures.append(name)
                raise sqlite3.OperationalError("disk full")
            real(name)

        self.store.push_worked = broken
        self.pusher.start()
        self.pusher.notify("one", "ask")
        self.pusher.notify("two", "ask")
        self.until(lambda: len(got) == 4, "both to both phones")
        self.assertEqual(failures, ["a", "a"])

    def test_no_redirect_is_followed(self):
        got, url = self.service([302])
        self.assertEqual((self.pusher.send(url), len(got)), (302, 1))

    def test_only_push_services_are_accepted(self):
        token = self.pair()
        good = "https://web.push.apple.com/abc"
        self.assertEqual(self.ask("PUT", "/v1/push", {"endpoint": good}, token)[0], 200)
        self.assertTrue(self.ask("GET", "/v1/me", token=token)[1]["push"])
        for bad in (
            "http://web.push.apple.com/a",
            "https://web.push.apple.com.evil.example/a",
            "https://web.push.apple.com@127.0.0.1/a",
            "https://web.push.apple.com:8443/a",
            "https://127.0.0.1/a",
            "https://evil.example/web.push.apple.com",
            "https://a.b.notify.windows.com/",
            "https://[/",
            "https://web.push.apple.com/\u00e9",
            None,
        ):
            reply = self.ask("PUT", "/v1/push", {"endpoint": bad}, token)
            self.assertEqual(reply[0], 400, bad)
        self.assertEqual(self.ask("DELETE", "/v1/push", {}, token)[1], {"push": False})
        self.assertIsNone(self.store.devices()[0]["push"])

    def test_the_key_is_kept_and_private(self):
        path = self.folder / "app/vapid.pem"
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual((self.folder / "app").stat().st_mode & 0o777, 0o700)
        self.assertEqual(push.Vapid(self.folder / "app", "").public, self.vapid.public)
        self.assertTrue(
            push.Vapid(self.folder / "new/one", "").public, "makes its folder"
        )


if __name__ == "__main__":
    unittest.main()
