"""Gmail OAuth: PKCE, a single readonly scope, and refusal of anything wider."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import time
import urllib.parse
from contextlib import redirect_stdout
from unittest import mock

from iris_mail import cli, gmail_auth
from iris_mail.common import IrisMailError
from iris_mail.gmail_auth import (
    SCOPE,
    ClientSecret,
    OAuthError,
    ScopeRefused,
    check_scopes,
    finish_auth,
    load_client_secret,
    load_token,
    parse_callback,
    start_auth,
    valid_access_token,
)

from .helpers import FakeServer, IsolatedCase, Recorded, Reply

CLIENT_JSON = {
    "installed": {
        "client_id": "test-client.apps.googleusercontent.com",
        "client_secret": "test-client-secret-value",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "redirect_uris": ["http://localhost"],
    }
}


class TokenServer(FakeServer):
    """Pretends to be Google's token endpoint and checks the PKCE verifier."""

    def __init__(
        self,
        scope: str | None = SCOPE,
        refresh_scope: str | None = None,
        with_refresh: bool = True,
    ) -> None:
        self.scope = scope
        self.refresh_scope = refresh_scope
        self.with_refresh = with_refresh
        self.expected_challenge = ""
        super().__init__(self._token)

    def _token(self, req: Recorded) -> Reply:
        form = {k: v[0] for k, v in urllib.parse.parse_qs(req.body.decode()).items()}
        if form.get("grant_type") == "authorization_code":
            return self._code(form)
        if (
            form.get("grant_type") == "refresh_token"
            and form.get("refresh_token") == "refresh-1"
        ):
            body = {
                "access_token": "access-2",
                "expires_in": 3599,
                "token_type": "Bearer",
            }
            if self.refresh_scope:
                body["scope"] = self.refresh_scope
            return Reply(200, body)
        return Reply(
            400, {"error": "invalid_grant", "error_description": "Bad Request"}
        )

    def _code(self, form: dict[str, str]) -> Reply:
        digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if form.get("code") != "good-code" or challenge != self.expected_challenge:
            return Reply(
                400, {"error": "invalid_grant", "error_description": "Bad Request"}
            )
        body = {"access_token": "access-1", "expires_in": 3599, "token_type": "Bearer"}
        if self.with_refresh:
            body["refresh_token"] = "refresh-1"
        if self.scope:
            body["scope"] = self.scope
        return Reply(200, body)


def local_client(server: FakeServer) -> ClientSecret:
    return ClientSecret(
        "test-client",
        "test-secret",
        "https://accounts.google.com/o/oauth2/auth",
        server.url + "/token",
    )


class AuthTestCase(IsolatedCase):
    def write_client_secret(self, payload: dict | None = None) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        path = self.config_dir / "gmail_client_secret.json"
        path.write_text(json.dumps(payload or CLIENT_JSON), encoding="utf-8")
        path.chmod(0o600)

    def begin(self, server: TokenServer) -> tuple[ClientSecret, dict[str, str]]:
        """Run auth-url against the real client file; return the local client and URL params."""
        self.write_client_secret()
        url = start_auth(load_client_secret())
        params = {
            k: v[0]
            for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()
        }
        server.expected_challenge = params["code_challenge"]
        return local_client(server), params

    def token_files(self) -> list[str]:
        return sorted(p.name for p in self.config_dir.iterdir() if "token" in p.name)


class AuthUrlTests(AuthTestCase):
    def test_url_asks_for_exactly_the_readonly_scope_with_pkce(self) -> None:
        self.write_client_secret()
        url = start_auth(load_client_secret())
        parsed = urllib.parse.urlparse(url)
        self.assertEqual(
            f"{parsed.scheme}://{parsed.netloc}{parsed.path}",
            CLIENT_JSON["installed"]["auth_uri"],
        )
        params = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(
            params["scope"], ["https://www.googleapis.com/auth/gmail.readonly"]
        )
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["access_type"], ["offline"])
        self.assertEqual(params["include_granted_scopes"], ["false"])
        self.assertEqual(params["redirect_uri"], ["http://localhost:8765"])
        pending = json.loads((self.config_dir / "gmail_pending.json").read_text())
        digest = hashlib.sha256(pending["code_verifier"].encode()).digest()
        self.assertEqual(
            params["code_challenge"],
            [base64.urlsafe_b64encode(digest).rstrip(b"=").decode()],
        )
        self.assertEqual(params["state"], [pending["state"]])
        self.assertNotIn("client_secret", url)

    def test_credential_files_are_private(self) -> None:
        self.write_client_secret()
        start_auth(load_client_secret())
        self.assertEqual(self.mode(self.config_dir), 0o700)
        self.assertEqual(self.mode(self.config_dir / "gmail_pending.json"), 0o600)

    def test_client_secret_must_be_a_desktop_client_on_google_hosts(self) -> None:
        self.write_client_secret({"web": CLIENT_JSON["installed"]})
        with self.assertRaises(IrisMailError):
            load_client_secret()
        evil = {
            "installed": {
                **CLIENT_JSON["installed"],
                "token_uri": "https://evil.example/token",
            }
        }
        self.write_client_secret(evil)
        with self.assertRaises(IrisMailError):
            load_client_secret()
        plain = {
            "installed": {
                **CLIENT_JSON["installed"],
                "token_uri": "http://oauth2.googleapis.com/token",
            }
        }
        self.write_client_secret(plain)
        with self.assertRaises(IrisMailError):
            load_client_secret()

    def test_loose_client_secret_permissions_are_tightened(self) -> None:
        self.write_client_secret()
        (self.config_dir / "gmail_client_secret.json").chmod(0o644)
        load_client_secret()
        self.assertEqual(self.mode(self.config_dir / "gmail_client_secret.json"), 0o600)


class ExchangeTests(AuthTestCase):
    def test_exchange_stores_a_private_token_when_only_readonly_was_granted(
        self,
    ) -> None:
        with TokenServer() as server:
            client, params = self.begin(server)
            pasted = f"http://localhost:8765/?state={params['state']}&code=good-code&scope={urllib.parse.quote(SCOPE)}"
            status = finish_auth(client, pasted)
        self.assertIn("gmail.readonly", status)
        token = json.loads((self.config_dir / "gmail_token.json").read_text())
        self.assertEqual(token["scope"], SCOPE)
        self.assertEqual(token["refresh_token"], "refresh-1")
        self.assertEqual(self.mode(self.config_dir / "gmail_token.json"), 0o600)
        self.assertFalse((self.config_dir / "gmail_pending.json").exists())
        self.assertEqual(load_token()["access_token"], "access-1")

    def test_wider_scopes_are_refused_and_nothing_is_stored(self) -> None:
        wider = [
            f"{SCOPE} https://www.googleapis.com/auth/gmail.send",
            f"{SCOPE} https://www.googleapis.com/auth/gmail.modify",
            f"{SCOPE} https://www.googleapis.com/auth/drive",
            "https://www.googleapis.com/auth/gmail.modify",
            "https://mail.google.com/",
            f"{SCOPE} openid",
        ]
        for scope in wider:
            with self.subTest(scope=scope):
                self.assert_scope_refused(scope)

    def assert_scope_refused(self, scope: str) -> None:
        server = self.serve(TokenServer(scope=scope))
        client, params = self.begin(server)
        pasted = f"http://localhost:8765/?state={params['state']}&code=good-code"
        with self.assertRaises(ScopeRefused) as ctx:
            finish_auth(client, pasted)
        self.assertIn("read-only", str(ctx.exception))
        self.assertEqual(self.token_files(), [], "a refused token was written")

    def test_missing_scope_report_is_refused(self) -> None:
        with TokenServer(scope=None) as server:
            client, params = self.begin(server)
            with self.assertRaises(ScopeRefused):
                finish_auth(client, f"?state={params['state']}&code=good-code")
        self.assertEqual(self.token_files(), [])

    def test_no_refresh_token_is_an_error_and_nothing_is_stored(self) -> None:
        with TokenServer(with_refresh=False) as server:
            client, params = self.begin(server)
            with self.assertRaises(IrisMailError):
                finish_auth(client, f"?state={params['state']}&code=good-code")
        self.assertEqual(self.token_files(), [])

    def test_state_mismatch_never_reaches_the_token_endpoint(self) -> None:
        with TokenServer() as server:
            client, _ = self.begin(server)
            with self.assertRaises(IrisMailError):
                finish_auth(
                    client, "http://localhost:8765/?state=forged&code=good-code"
                )
            self.assertEqual(server.requests, [])

    def test_bare_code_works_thanks_to_pkce(self) -> None:
        with TokenServer() as server:
            client, _ = self.begin(server)
            finish_auth(client, "good-code")
        self.assertEqual(self.token_files(), ["gmail_token.json"])

    def test_stale_pending_session_is_rejected(self) -> None:
        with TokenServer() as server:
            client, _ = self.begin(server)
            path = self.config_dir / "gmail_pending.json"
            data = json.loads(path.read_text())
            data["created_at"] = time.time() - 7200
            path.write_text(json.dumps(data))
            with self.assertRaises(IrisMailError):
                finish_auth(client, "good-code")

    def test_no_pending_session_says_what_to_do(self) -> None:
        self.write_client_secret()
        with TokenServer() as server, self.assertRaises(IrisMailError) as ctx:
            finish_auth(local_client(server), "good-code")
        self.assertIn("auth-url", str(ctx.exception))

    def test_token_endpoint_errors_do_not_leak_secrets(self) -> None:
        with TokenServer() as server:
            client, params = self.begin(server)
            with self.assertRaises(OAuthError) as ctx:
                finish_auth(client, f"?state={params['state']}&code=wrong-code")
        message = str(ctx.exception)
        self.assertIn("invalid_grant", message)
        for secret in ("test-secret", "wrong-code"):
            self.assertNotIn(secret, message)


class CallbackParsingTests(IsolatedCase):
    def test_accepts_url_query_or_bare_code(self) -> None:
        self.assertEqual(
            parse_callback("http://localhost:8765/?state=s1&code=4%2F0AbC&scope=x"),
            ("4/0AbC", "s1"),
        )
        self.assertEqual(parse_callback("?code=abc&state=s2"), ("abc", "s2"))
        self.assertEqual(parse_callback("  4%2F0AbC \n"), ("4/0AbC", None))

    def test_errors_and_garbage_are_reported(self) -> None:
        with self.assertRaises(IrisMailError):
            parse_callback("http://localhost:8765/?error=access_denied")
        with self.assertRaises(IrisMailError):
            parse_callback("http://localhost:8765/?state=abc")
        with self.assertRaises(IrisMailError):
            parse_callback("   ")


class ScopeCheckTests(IsolatedCase):
    def test_only_the_exact_readonly_scope_passes(self) -> None:
        check_scopes(SCOPE)
        for bad in (None, "", "openid", f"{SCOPE} email", "https://mail.google.com/"):
            with self.subTest(scope=bad), self.assertRaises(ScopeRefused):
                check_scopes(bad)


class RefreshTests(AuthTestCase):
    def store_token(self, scope: str = SCOPE, expires_in: float = -10) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        token = {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_at": time.time() + expires_in,
            "scope": scope,
            "token_type": "Bearer",
            "client_id": "test-client",
        }
        path = self.config_dir / "gmail_token.json"
        path.write_text(json.dumps(token))
        path.chmod(0o600)

    def test_fresh_token_is_used_without_network(self) -> None:
        self.store_token(expires_in=3000)
        self.assertEqual(
            valid_access_token(
                ClientSecret(
                    "c",
                    "s",
                    "https://accounts.google.com/x",
                    "http://127.0.0.1:9/token",
                )
            ),
            "access-1",
        )

    def test_expired_token_is_refreshed_and_persisted(self) -> None:
        self.store_token()
        with TokenServer() as server:
            token = valid_access_token(local_client(server))
            self.assertEqual(len(server.requests), 1)
        self.assertEqual(token, "access-2")
        stored = json.loads((self.config_dir / "gmail_token.json").read_text())
        self.assertEqual(stored["access_token"], "access-2")
        self.assertEqual(stored["refresh_token"], "refresh-1")
        self.assertEqual(self.mode(self.config_dir / "gmail_token.json"), 0o600)

    def test_a_widened_scope_on_refresh_is_refused_and_the_token_file_is_untouched(
        self,
    ) -> None:
        self.store_token()
        before = (self.config_dir / "gmail_token.json").read_text()
        with (
            TokenServer(refresh_scope=f"{SCOPE} https://mail.google.com/") as server,
            self.assertRaises(ScopeRefused),
        ):
            valid_access_token(local_client(server))
        self.assertEqual((self.config_dir / "gmail_token.json").read_text(), before)

    def test_a_hand_edited_wide_token_is_refused_on_load(self) -> None:
        self.store_token(
            scope=f"{SCOPE} https://www.googleapis.com/auth/gmail.send", expires_in=3000
        )
        with self.assertRaises(ScopeRefused):
            load_token()
        with self.assertRaises(ScopeRefused):
            valid_access_token(
                ClientSecret(
                    "c",
                    "s",
                    "https://accounts.google.com/x",
                    "http://127.0.0.1:9/token",
                )
            )


class CliAuthTests(AuthTestCase):
    def test_auth_code_dash_reads_stdin_and_the_code_never_enters_argv(self) -> None:
        with TokenServer() as server:
            client, params = self.begin(server)
            pasted = f"http://localhost:8765/?state={params['state']}&code=good-code\n"
            argv = ["gmail", "auth-code", "-"]
            out = io.StringIO()
            with (
                mock.patch("sys.stdin", io.StringIO(pasted)),
                mock.patch.object(cli, "load_client_secret", return_value=client),
                redirect_stdout(out),
            ):
                self.assertEqual(cli.main(argv), 0)
        self.assertNotIn("good-code", " ".join(argv))
        self.assertIn("OK: token stored", out.getvalue())
        self.assertNotIn("access-1", out.getvalue())
        self.assertEqual(self.token_files(), ["gmail_token.json"])

    def test_cli_reports_scope_refusal_with_exit_code_1_and_stores_nothing(
        self,
    ) -> None:
        err = io.StringIO()
        with TokenServer(scope=f"{SCOPE} https://mail.google.com/") as server:
            client, params = self.begin(server)
            with (
                mock.patch(
                    "sys.stdin", io.StringIO(f"?state={params['state']}&code=good-code")
                ),
                mock.patch.object(cli, "load_client_secret", return_value=client),
                mock.patch("sys.stderr", err),
            ):
                self.assertEqual(cli.main(["gmail", "auth-code", "-"]), 1)
        self.assertIn("Refusing to store the token", err.getvalue())
        self.assertEqual(self.token_files(), [])

    def test_gmail_auth_url_prints_only_the_url_on_stdout(self) -> None:
        self.write_client_secret()
        out = io.StringIO()
        with redirect_stdout(out), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(cli.main(["gmail", "auth-url"]), 0)
        self.assertTrue(out.getvalue().startswith("https://accounts.google.com/"))
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)


assert gmail_auth.SCOPE == "https://www.googleapis.com/auth/gmail.readonly"
