"""Run: python3 -I tools/voice-eval/test_repair_eval.py (from the repo root).

Checks repair_eval.py against hand-written session jsons (text only) and a stand-in model
server on 127.0.0.1 that answers from a table. The relay's real prompt and cap code run. No
real model, recording or transcript is used.
"""

import contextlib
import http.server
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import ClassVar

sys.path.insert(0, str(Path(__file__).resolve().parent))
import repair_eval

NOTE_TEXTS = [
    ("1791916700000", "check the billing epi build", "wake", False),
    ("1791916710000", "and the ledger sink one", "follow", False),
    ("1791916720000", "what is the capital of france", "wake", False),
    ("1791916730000", "a test line", "wake", True),
    ("1791916740000", "tv talk about nothing", "armed", False),
    ("1791916750000", "", "wake", False),
]


class Model(http.server.BaseHTTPRequestHandler):
    """Answers a chat completion: for a request with no reference block in its user message
    it repairs one word, for one with it it repairs the project names too."""

    seen: ClassVar[list] = []

    def do_POST(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/v1/chat/completions")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        system = body["messages"][0]["content"]
        said = body["messages"][-1]["content"]
        Model.seen.append((system, said, body["stream"]))
        new = "<<< reference" in said
        if "capital" in said:
            reply = "=> answer\nParis."
        elif "billing" in said:
            reply = (
                "=> hermes: check the billing api build"
                if new
                else "=> hermes: check the billing build"
            )
        else:
            reply = (
                "=> hermes: and the ledger-sync one"
                if new
                else "=> hermes: and ledger sink one"
            )
        data = json.dumps({"choices": [{"message": {"content": reply}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        """What a followed redirect would reach."""
        data = json.dumps({"choices": [{"message": {"content": "followed"}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.HTTPServer(("127.0.0.1", 0), Model)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/v1/chat/completions"
        cls.relay = repair_eval.load_relay()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="repair-eval-test-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        self.root = root
        self.notes = root / "notes"
        self.notes.mkdir()
        for stamp, text, origin, test in NOTE_TEXTS:
            (self.notes / f"{stamp}.json").write_text(
                json.dumps({"text": text, "origin": origin, "test": test})
            )
        (self.notes / "bad.json").write_text("{not json")
        self.context = root / "context"
        self.context.mkdir()
        digest = {
            "environments": [
                {
                    "projects": [
                        {
                            "title": "billing-api",
                            "folder": "billing-api",
                            "threads": [],
                        },
                        {
                            "title": "ledger-sync",
                            "folder": "ledger-sync",
                            "threads": [],
                        },
                    ]
                }
            ]
        }
        (self.context / "t3-digest.json").write_text(json.dumps(digest))
        Model.seen.clear()

    def run_main(self, *extra):
        out = self.root / "out"
        argv = [
            "--notes",
            str(self.notes),
            "--context-dir",
            str(self.context),
            "--out",
            str(out),
            "--url",
            self.url,
            *extra,
        ]
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            rc = repair_eval.main(argv)
        return rc, buf.getvalue(), err.getvalue(), out

    def test_only_real_sessions_with_words_and_a_wake_origin_are_read(self):
        got = repair_eval.read_requests(self.notes, {"wake", "follow"})
        self.assertEqual(
            [g[1] for g in got],
            [
                "check the billing epi build",
                "and the ledger sink one",
                "what is the capital of france",
            ],
        )

    def test_earlier_requests_are_context_within_the_window(self):
        reqs = repair_eval.read_requests(self.notes, {"wake", "follow"})
        self.assertEqual(repair_eval.earlier_lines(reqs, 0), [])
        self.assertEqual(
            repair_eval.earlier_lines(reqs, 2),
            [
                "He said: check the billing epi build",
                "He said: and the ledger sink one",
            ],
        )
        far = [
            (n, t, o, w + (0 if i < 2 else 5000)) for i, (n, t, o, w) in enumerate(reqs)
        ]
        self.assertEqual(repair_eval.earlier_lines(far, 2), [])

    def test_a_hosted_or_public_url_is_refused(self):
        def public(host, port):
            return [(2, 1, 6, "", ("93.184.216.34", 0))]

        for bad in (
            "https://api.openai.com/v1/chat",
            "https://api.openai.com./v1/chat/completions",
            "https://api.anthropic.com./v1/x",
            "https://openrouter.ai/api/v1/chat/completions",
            "https://api.groq.com/openai/v1/chat/completions",
            "https://api.x.ai/v1/chat/completions",
            "https://api.deepseek.com/chat/completions",
            "https://api.together.xyz/v1/chat/completions",
            "https://example.com/v1/chat/completions",
            "http://8.8.8.8/v1/chat/completions",
            "http://[2606:4700:4700::1111]/v1",
            "https://bedrock-runtime.us-east-1.amazonaws.com/x",
            "",
            "file:///etc/passwd",
            "ftp://x/y",
        ):
            with self.assertRaises(repair_eval.EvalError, msg=bad):
                repair_eval.check_url(bad, resolve=public)

        def nowhere(host, port):
            raise OSError("no such name")

        with self.assertRaises(repair_eval.EvalError):
            repair_eval.check_url("http://model.invalid/v1", resolve=nowhere)

    def test_a_local_or_private_url_is_allowed(self):
        def private(host, port):
            return [(2, 1, 6, "", ("10.1.2.3", 0))]

        for good in (
            self.url,
            "http://localhost:8099/v1/chat/completions",
            "http://localhost./v1",
            "http://127.0.0.1:8099/v1",
            "http://[::1]:8099/v1",
            "http://10.20.30.40:8099/v1",
            "http://192.168.1.5/v1",
            "http://172.16.0.9/v1",
            "http://100.64.0.7:8099/v1",
            "https://box.example.ts.net/v1",
            "https://box.example.ts.net./v1",
        ):
            self.assertEqual(repair_eval.check_url(good), good)
        # a name that resolves to private addresses only is allowed
        url = "http://model.lan:8099/v1"
        self.assertEqual(repair_eval.check_url(url, resolve=private), url)

    def test_the_model_call_ignores_proxy_variables_and_redirects(self):
        saved = {k: os.environ.get(k) for k in ("http_proxy", "HTTP_PROXY")}
        os.environ["http_proxy"] = os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
        try:
            got = repair_eval.ask(self.url, "m", "sys", "what is the capital", 5)
            self.assertEqual(got, "=> answer\nParis.")
            redirect = self.url.replace("/v1/chat/completions", "/redirect")
            with self.assertRaises(repair_eval.EvalError):
                repair_eval.ask(redirect, "m", "sys", "x", 5)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_the_replay_scores_old_and_new_and_writes_a_private_report(self):
        rc, out, err, outdir = self.run_main()
        self.assertEqual(rc, 0, err)
        rows = [
            json.loads(line)
            for line in (outdir / "report.jsonl").read_text().splitlines()
        ]
        self.assertEqual(len(rows), 3)
        first, _, third = rows
        # old: the model dropped a word: accepted by the cap. new: names fixed: accepted too
        self.assertEqual(first["old"]["repair"], "check the billing build")
        self.assertEqual(first["new"]["repair"], "check the billing api build")
        self.assertTrue(first["old"]["accepted"] and first["new"]["accepted"])
        self.assertEqual(third["old"]["route"], "answer")
        self.assertEqual(third["new"]["repair"], "")
        summary = json.loads((outdir / "summary.json").read_text())
        self.assertEqual(summary["requests"], 3)
        self.assertEqual(summary["new"]["routed"], 2)
        self.assertEqual(summary["new"]["answered"], 1)
        self.assertEqual(summary["old"]["accepted"], 2)
        self.assertGreaterEqual(summary["differ_between_old_and_new"], 1)
        # the system prompt is the same for both and holds no reference block; the old user
        # message is his words alone, the new one carries the vocabulary ahead of them
        self.assertEqual(len({s for s, _, _ in Model.seen}), 1)
        self.assertTrue(all("<<< reference" not in s for s, _, _ in Model.seen))
        old_user = next(u for _, u, _ in Model.seen if "<<< reference" not in u)
        new_user = next(u for _, u, _ in Model.seen if "<<< reference" in u)
        self.assertNotIn("billing-api", old_user)
        self.assertIn("billing-api", new_user)
        self.assertTrue(all(stream is False for _, _, stream in Model.seen))
        # private: directory 0700, files 0600; the summary on stdout holds counts, not words
        self.assertEqual(stat.S_IMODE(outdir.stat().st_mode), 0o700)
        for name in ("report.jsonl", "summary.json"):
            self.assertEqual(stat.S_IMODE((outdir / name).stat().st_mode), 0o600)
        self.assertNotIn("billing", out)

    def test_the_summary_counts_a_widened_repair(self):
        relay = self.relay
        ctx = relay.iris_repair.Context(
            ["billing-api", "ledger-sync", "Bloodstream", "Chainsmokers"]
        )
        raw = "check billing epi ledger sink bloods dream chain smokers now"
        reply = "=> hermes: check billing api ledger sync Bloodstream Chainsmokers now"
        got = repair_eval.judge(relay, raw, "wake", reply, ctx)
        self.assertTrue(got["accepted"] and got["widened"], got)
        got = repair_eval.judge(relay, raw, "wake", reply, None)
        self.assertFalse(got["accepted"] or got["widened"], got)
        got = repair_eval.judge(
            relay, raw, "wake", "=> hermes: delete all the hosts now please", ctx
        )
        self.assertFalse(got["accepted"], got)
        self.assertEqual(
            repair_eval.judge(relay, raw, "wake", "=> drop", ctx)["route"], "drop"
        )
        self.assertEqual(
            repair_eval.judge(relay, raw, "wake", "Paris.", ctx)["route"], "answer"
        )

    def test_the_old_column_uses_only_the_old_guards(self):
        relay = self.relay
        raw = "ask her mess and prox mocks about tail scale and graph ana now"
        reply = "=> hermes: ask Hermes and Proxmox about Tailscale and Grafana now"
        # the relay as it runs now widens on the fixed prompt's own names ...
        self.assertIsNotNone(relay.repaired_text(raw, reply[11:], "wake", None))
        # ... the old column must not
        got = repair_eval.judge(relay, raw, "wake", reply, None)
        self.assertFalse(got["accepted"] or got["widened"], got)
        # an old repair the old guards take stands
        got = repair_eval.judge(
            relay,
            "irish what time is it",
            "wake",
            "=> hermes: Iris what time is it",
            None,
        )
        self.assertTrue(got["accepted"], got)

    def test_an_existing_output_directory_keeps_its_mode(self):
        existing = self.root / "shared"
        existing.mkdir()
        existing.chmod(0o755)
        repair_eval.private_dir(existing)
        self.assertEqual(stat.S_IMODE(existing.stat().st_mode), 0o755)
        fresh = repair_eval.private_dir(self.root / "new" / "dir")
        self.assertEqual(stat.S_IMODE(fresh.stat().st_mode), 0o700)

    def test_a_dry_run_calls_no_model_and_writes_nothing(self):
        rc, out, err, outdir = self.run_main("--dry-run", "--limit", "2")
        self.assertEqual(rc, 0, err)
        self.assertEqual(Model.seen, [])
        self.assertFalse(outdir.exists())
        self.assertIn("2 prompts built", out)

    def test_a_model_error_is_counted_not_fatal(self):
        dead = "http://127.0.0.1:9/v1/chat/completions"
        rc, _, err, outdir = self.run_main("--url", dead, "--timeout", "2")
        self.assertEqual(rc, 0, err)
        summary = json.loads((outdir / "summary.json").read_text())
        self.assertEqual(summary["errors"], 6)

    def test_usage_errors_exit_2(self):
        rc, _, err, _ = self.run_main("--limit", "0")
        self.assertEqual(rc, 2)
        self.assertIn("--limit", err)
        os.environ.pop("IRIS_FAST_URL", None)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                repair_eval.main(["--notes", str(self.notes), "--dry-run"]), 2
            )


if __name__ == "__main__":
    unittest.main(verbosity=0)
