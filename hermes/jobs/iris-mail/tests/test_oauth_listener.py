"""The loopback sign-in: state is checked, PKCE verified by the token endpoint, one shot."""

from __future__ import annotations

import http.client
import io
import json
import os
import queue
import threading
import urllib.parse
from contextlib import redirect_stdout
from typing import Self
from unittest import mock

from iris_mail import cli, oauth_listener
from iris_mail.common import IrisMailError
from iris_mail.google_auth import (
    CALENDAR_SCOPE,
    GMAIL_SCOPE,
    ScopeRefused,
    pending_path,
    token_path,
)
from iris_mail.oauth_listener import open_in_browser, sign_in_listening

from .test_google_auth import AuthTestCase, TokenServer, local_client

BOTH = f"{GMAIL_SCOPE} {CALENDAR_SCOPE}"


def fetch(redirect_uri: str, path: str, host: str | None = None) -> tuple[int, str]:
    """GET `path` on the listener; the way a browser lands on the redirect."""
    netloc = urllib.parse.urlparse(redirect_uri).netloc
    conn = http.client.HTTPConnection(netloc, timeout=10)
    try:
        conn.putrequest("GET", path, skip_host=host is not None)
        if host is not None:
            conn.putheader("Host", host)
        conn.endheaders()
        reply = conn.getresponse()
        return reply.status, reply.read().decode("utf-8")
    finally:
        conn.close()


class Listener:
    """Runs `sign_in_listening` in a thread and hands the test the URL it announced."""

    def __init__(self, client, account: str = "personal", **kwargs) -> None:
        self.announced: queue.Queue[tuple[str, str]] = queue.Queue()
        self.outcome: queue.Queue[object] = queue.Queue()
        self.kwargs = {"port": 0, "timeout": 10, **kwargs}
        self.client, self.account = client, account

    def __enter__(self) -> Self:
        def run() -> None:
            try:
                self.outcome.put(
                    sign_in_listening(
                        self.client,
                        self.account,
                        announce=lambda url, redirect: self.announced.put(
                            (url, redirect)
                        ),
                        **self.kwargs,
                    )
                )
            except Exception as exc:  # noqa: BLE001  handed to the test thread
                self.outcome.put(exc)

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.url, self.redirect_uri = self.announced.get(timeout=10)
        self.params = {
            k: v[0]
            for k, v in urllib.parse.parse_qs(
                urllib.parse.urlparse(self.url).query
            ).items()
        }
        return self

    def __exit__(self, *exc: object) -> None:
        self.thread.join(timeout=10)

    def result(self) -> object:
        return self.outcome.get(timeout=10)


class ListenerTests(AuthTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_client_secret()

    def start(self, server: TokenServer, **kwargs) -> Listener:
        listener = Listener(local_client(server), **kwargs)
        # The consent URL is built before the thread announces it; PKCE challenge goes to the fake.
        original = oauth_listener.start_auth

        def spy(*args, **kw):
            url = original(*args, **kw)
            params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            server.expected_challenge = params["code_challenge"][0]
            return url

        patcher = mock.patch.object(oauth_listener, "start_auth", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return listener

    def test_consent_url_is_pkce_loopback_with_a_random_state(self) -> None:
        with TokenServer(scope=BOTH) as server, self.start(server) as listener:
            params = listener.params
            self.assertEqual(params["code_challenge_method"], "S256")
            self.assertEqual(params["include_granted_scopes"], "false")
            self.assertEqual(params["access_type"], "offline")
            self.assertEqual(params["prompt"], "consent")
            self.assertGreaterEqual(len(params["state"]), 20)
            self.assertTrue(params["redirect_uri"].startswith("http://127.0.0.1:"))
            self.assertEqual(params["redirect_uri"], listener.redirect_uri)
            self.assertNotIn("login_hint", params)
            fetch(listener.redirect_uri, f"/?state={params['state']}&code=good-code")
            listener.result()

    def test_a_correct_redirect_stores_the_token_and_shows_the_close_page(self) -> None:
        with TokenServer(scope=BOTH) as server, self.start(server) as listener:
            status, page = fetch(
                listener.redirect_uri,
                f"/?state={listener.params['state']}&code=good-code&scope=x",
            )
            result = listener.result()
        self.assertEqual(status, 200)
        self.assertIn("Signed in. You can close this tab.", page)
        self.assertIsInstance(result, str)
        self.assertIn("account: personal", result)
        token = json.loads(token_path("personal").read_text())
        self.assertEqual(token["scope"], BOTH)
        self.assertEqual(self.mode(token_path("personal")), 0o600)
        self.assertFalse(pending_path("personal").exists())
        self.assertNotIn("access-1", page + result)

    def test_a_forged_state_is_refused_without_touching_the_token_endpoint_then_the_real_one_works(
        self,
    ) -> None:
        with TokenServer(scope=BOTH) as server, self.start(server) as listener:
            status, page = fetch(listener.redirect_uri, "/?state=forged&code=good-code")
            self.assertEqual(status, 400)
            self.assertIn("does not belong", page)
            status, _ = fetch(listener.redirect_uri, "/?code=good-code")
            self.assertEqual(status, 400, "a redirect without state is refused too")
            self.assertEqual(server.requests, [])
            self.assertEqual(self.token_files(), [])
            fetch(
                listener.redirect_uri,
                f"/?state={listener.params['state']}&code=good-code",
            )
            self.assertIsInstance(listener.result(), str)
        self.assertEqual(self.token_files(), ["google_token_personal.json"])

    def test_other_paths_and_foreign_hosts_do_not_end_the_wait(self) -> None:
        with TokenServer(scope=BOTH) as server, self.start(server) as listener:
            state = listener.params["state"]
            self.assertEqual(fetch(listener.redirect_uri, "/favicon.ico")[0], 404)
            self.assertEqual(
                fetch(
                    listener.redirect_uri,
                    f"/?state={state}&code=good-code",
                    host="evil.example",
                )[0],
                404,
            )
            self.assertEqual(server.requests, [])
            fetch(listener.redirect_uri, f"/?state={state}&code=good-code")
            self.assertIsInstance(listener.result(), str)

    def test_a_google_error_with_the_right_state_ends_with_nothing_stored(self) -> None:
        with TokenServer(scope=BOTH) as server, self.start(server) as listener:
            status, page = fetch(
                listener.redirect_uri,
                f"/?state={listener.params['state']}&error=access_denied",
            )
            result = listener.result()
        self.assertEqual(status, 400)
        self.assertIn("access_denied", page)
        self.assertIsInstance(result, IrisMailError)
        self.assertEqual(self.token_files(), [])

    def test_a_wider_scope_is_refused_and_nothing_is_written(self) -> None:
        wide = f"{BOTH} https://www.googleapis.com/auth/calendar"
        with TokenServer(scope=wide) as server, self.start(server) as listener:
            status, page = fetch(
                listener.redirect_uri,
                f"/?state={listener.params['state']}&code=good-code",
            )
            result = listener.result()
        self.assertEqual(status, 400)
        self.assertIn("Not signed in", page)
        self.assertIsInstance(result, ScopeRefused)
        self.assertEqual(self.token_files(), [])

    def test_the_wait_times_out_and_leaves_no_session_behind(self) -> None:
        with (
            TokenServer(scope=BOTH) as server,
            self.start(server, timeout=0.6) as listener,
        ):
            result = listener.result()
        self.assertIsInstance(result, IrisMailError)
        self.assertIn("nothing was stored", str(result))
        self.assertEqual(server.requests, [])
        self.assertFalse(pending_path("personal").exists())
        self.assertEqual(self.token_files(), [])

    def test_the_default_timeout_is_ten_minutes_and_the_bind_is_loopback(self) -> None:
        self.assertEqual(oauth_listener.LISTEN_TIMEOUT_SECONDS, 600)
        self.assertEqual(oauth_listener.LOOPBACK, "127.0.0.1")

    def test_a_busy_port_says_so(self) -> None:
        with TokenServer() as server:
            taken = int(server.url.rsplit(":", 1)[1])
            with self.assertRaises(IrisMailError) as ctx:
                sign_in_listening(
                    local_client(server),
                    "personal",
                    port=taken,
                    announce=lambda *a: None,
                )
        self.assertIn("cannot listen", str(ctx.exception))

    def test_gmail_only_listener_asks_for_gmail_only(self) -> None:
        with (
            TokenServer(scope=GMAIL_SCOPE) as server,
            self.start(server, calendar=False) as listener,
        ):
            self.assertEqual(listener.params["scope"], GMAIL_SCOPE)
            fetch(
                listener.redirect_uri,
                f"/?state={listener.params['state']}&code=good-code",
            )
            self.assertIn("gmail.readonly", listener.result())


class CliListenTests(AuthTestCase):
    def test_google_auth_listen_prints_the_url_and_a_final_status_line(self) -> None:
        self.write_client_secret()
        out, err = io.StringIO(), io.StringIO()

        def fake_listen(client, account, *, announce, **kw):
            announce(
                "https://accounts.google.com/o/oauth2/auth?x=1", "http://127.0.0.1:8765"
            )
            self.assertEqual(
                (account, kw["port"], kw["calendar"], kw["login_hint"]),
                ("work", 8765, True, "me@w.example"),
            )
            return "OK: token stored"

        with (
            mock.patch.object(cli, "sign_in_listening", fake_listen),
            mock.patch.object(cli, "open_in_browser", return_value=False) as opener,
            redirect_stdout(out),
            mock.patch("sys.stderr", err),
        ):
            code = cli.main(
                [
                    "google",
                    "auth",
                    "--account",
                    "work",
                    "--listen",
                    "--login-hint",
                    "me@w.example",
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(
            out.getvalue().splitlines(),
            ["https://accounts.google.com/o/oauth2/auth?x=1", "OK: token stored"],
        )
        self.assertIn("up to 10 minutes", err.getvalue())
        opener.assert_called_once()

    def test_no_open_never_tries_the_browser(self) -> None:
        self.write_client_secret()
        with (
            mock.patch.object(
                cli,
                "sign_in_listening",
                lambda *a, announce, **k: announce("u", "r") or "OK",
            ),
            mock.patch.object(cli, "open_in_browser") as opener,
            redirect_stdout(io.StringIO()),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            cli.main(["google", "auth", "--listen", "--no-open"])
        opener.assert_not_called()

    def test_without_listen_it_prints_the_paste_flow_url_for_that_account(self) -> None:
        self.write_client_secret()
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(cli, "open_in_browser", return_value=False),
            redirect_stdout(out),
            mock.patch("sys.stderr", err),
        ):
            self.assertEqual(
                cli.main(["google", "auth", "--account", "work", "--gmail-only"]), 0
            )
        url = out.getvalue().strip()
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        self.assertEqual(params["scope"], [GMAIL_SCOPE])
        self.assertEqual(params["redirect_uri"], ["http://localhost:8765"])
        self.assertTrue(pending_path("work").exists())
        self.assertIn("gmail auth-code --account work -", err.getvalue())


class BrowserOpenTests(AuthTestCase):
    def test_opens_only_with_a_display_and_xdg_open(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("DISPLAY", "WAYLAND_DISPLAY")
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("subprocess.Popen") as popen,
        ):
            self.assertFalse(open_in_browser("https://x.example/"))
            popen.assert_not_called()
        with mock.patch.dict(os.environ, {**env, "DISPLAY": ":0"}, clear=True):
            with (
                mock.patch("shutil.which", return_value=None),
                mock.patch("subprocess.Popen") as popen,
            ):
                self.assertFalse(open_in_browser("https://x.example/"))
                popen.assert_not_called()
            with (
                mock.patch("shutil.which", return_value="/usr/bin/xdg-open"),
                mock.patch("subprocess.Popen") as popen,
            ):
                self.assertTrue(open_in_browser("https://x.example/"))
                self.assertEqual(
                    popen.call_args.args[0], ["/usr/bin/xdg-open", "https://x.example/"]
                )
