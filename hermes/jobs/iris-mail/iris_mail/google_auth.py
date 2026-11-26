"""Google OAuth for a headless box: installed-app flow, PKCE, a fixed narrow scope set.

One shared OAuth client (a Desktop app) signs in any number of named accounts
(`personal`, `work`, ...). Each account has its own token file and may hold exactly the
scopes in `ALLOWED_SCOPES`: `gmail.readonly` (required, Gmail stays read-only) and
`calendar.events` (optional: read and create events, no calendar settings or sharing).

Two ways to sign in, both ending in `finish_auth`:

* Paste flow: `auth-url` writes a pending session (state and PKCE verifier) and prints a
  URL. The browser lands on an unreachable `http://localhost` page; its address is pasted
  to `auth-code`.
* Loopback flow (`oauth_listener.py`): a one-shot listener on 127.0.0.1 catches the
  redirect itself, so nothing needs pasting when the browser runs on the same machine.

The token is stored only if Google granted a subset of the allowed scopes that includes
Gmail; anything wider is refused and never written. The scopes are re-checked on every
load and refresh.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .common import (
    IrisMailError,
    config_dir,
    read_json,
    read_secret_json,
    write_private_json,
)

log = logging.getLogger("iris_mail")

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
# calendar.events: read and create events on the account's calendars. It does not cover
# calendar settings, sharing (ACL) or the calendar list itself (`calendarList.list` is not
# authorised by it, so the Calendar reader falls back to the primary calendar).
CALENDAR_SCOPE = "https://www.googleapis.com/auth/calendar.events"
SCOPE = GMAIL_SCOPE
ALLOWED_SCOPES = frozenset({GMAIL_SCOPE, CALENDAR_SCOPE})
SCOPE_NAMES = {GMAIL_SCOPE: "gmail.readonly", CALENDAR_SCOPE: "calendar.events"}

DEFAULT_ACCOUNT = "personal"
ALL_ACCOUNTS = "all"
DEFAULT_REDIRECT_URI = "http://localhost:8765"
CLIENT_SECRET_NAMES = ("gmail_client_secret.json", "google_client_secret.json")
PENDING_MAX_AGE_SECONDS = 3600
REFRESH_MARGIN_SECONDS = 120
_GOOGLE_SUFFIXES = ("googleapis.com", "google.com")
_ACCOUNT = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_TOKEN_FILE = re.compile(r"google_token_([a-z][a-z0-9_-]{0,31})\.json")


class ScopeRefused(IrisMailError):
    """Google granted a scope outside the allowed read-only set."""


class CalendarNotGranted(IrisMailError):
    """The account was signed in with Gmail only."""


class OAuthError(IrisMailError):
    """The token endpoint rejected a request."""


@dataclass(frozen=True)
class ClientSecret:
    """The OAuth client from the Google Cloud console (Desktop app type)."""

    client_id: str
    client_secret: str
    auth_uri: str
    token_uri: str


# ---- accounts and file locations -------------------------------------------------


def validate_account(name: str) -> str:
    """An account name is a short lowercase word; it ends up in a file name."""
    if name == ALL_ACCOUNTS:
        raise IrisMailError(
            f"'{ALL_ACCOUNTS}' is not an account name; it only selects every signed-in account"
        )
    if not _ACCOUNT.fullmatch(name):
        raise IrisMailError(
            f"bad account name {name!r}: use a lowercase word such as personal or work"
        )
    return name


def client_secret_path(account: str | None = None) -> Path:
    """The OAuth client file for an account.

    An account's own `google_client_secret_<account>.json` wins (a work account whose
    organisation requires its own internal client); otherwise the shared file, under the
    first of the accepted names that exists.
    """
    if account is not None:
        own = config_dir() / f"google_client_secret_{validate_account(account)}.json"
        if own.exists():
            return own
    for name in CLIENT_SECRET_NAMES:
        if (config_dir() / name).exists():
            return config_dir() / name
    return config_dir() / CLIENT_SECRET_NAMES[0]


LEGACY_TOKEN_FILE = "gmail_token.json"


def migrate_legacy_token() -> None:
    """Rename the pre-multi-account `gmail_token.json` to `google_token_personal.json`.

    One-time and safe: it only acts when the new file is missing and the old one exists.
    When both exist the new file wins and the old one is left alone. The link-then-unlink
    step never overwrites a file that appears in between, the mode is forced to 0600, and
    the log line names the files only, never their content.
    """
    old = config_dir() / LEGACY_TOKEN_FILE
    new = config_dir() / f"google_token_{DEFAULT_ACCOUNT}.json"
    if new.exists() or not old.is_file():
        return
    try:
        os.link(old, new)
    except OSError:
        return
    new.chmod(0o600)
    old.unlink()
    log.info("renamed %s to %s", old.name, new.name)


def token_path(account: str = DEFAULT_ACCOUNT) -> Path:
    account = validate_account(account)
    if account == DEFAULT_ACCOUNT:
        migrate_legacy_token()
    return config_dir() / f"google_token_{account}.json"


def pending_path(account: str = DEFAULT_ACCOUNT) -> Path:
    return config_dir() / f"google_pending_{validate_account(account)}.json"


def list_accounts() -> list[str]:
    """Names of the accounts that have a token file, `personal` first, then alphabetical."""
    if not config_dir().is_dir():
        return []
    migrate_legacy_token()
    matches = (_TOKEN_FILE.fullmatch(p.name) for p in config_dir().iterdir())
    found = [m.group(1) for m in matches if m]
    return sorted(found, key=lambda n: (n != DEFAULT_ACCOUNT, n))


def resolve_accounts(name: str) -> list[str]:
    """`all` means every signed-in account; anything else is that one account."""
    if name != ALL_ACCOUNTS:
        return [validate_account(name)]
    accounts = list_accounts()
    if not accounts:
        raise IrisMailError(
            "no Google account is signed in yet: run "
            "`iris-mail google auth --account personal --listen` (README, Credentials)"
        )
    return accounts


def _require_google_https(url: str, what: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    trusted = any(host == s or host.endswith("." + s) for s in _GOOGLE_SUFFIXES)
    if parsed.scheme != "https" or not trusted:
        raise IrisMailError(f"{what} must be an https Google URL, got {url!r}")
    return url


def require_setup(account: str = DEFAULT_ACCOUNT, service: str = "Gmail") -> None:
    """Say what is missing, in setup order, instead of a bare file-not-found."""
    if not client_secret_path(account).exists():
        raise IrisMailError(
            f"{service} is not configured: no OAuth client at {client_secret_path(account)}. "
            "See the README, Credentials."
        )
    if not token_path(account).exists():
        raise IrisMailError(
            f"{service} is not authorised yet for the account '{account}': run "
            f"`iris-mail google auth --account {account} --listen` "
            f"(or the paste flow: `iris-mail gmail auth-url --account {account}`, "
            f"then `iris-mail gmail auth-code --account {account} -`) and approve the access it asks for."
        )


def load_client_secret(
    path: Path | None = None, account: str | None = None
) -> ClientSecret:
    """Read and validate an OAuth client file (an installed-app client)."""
    path = path or client_secret_path(account)
    data = read_secret_json(path, "Google client secret")
    block = data.get("installed") if isinstance(data, dict) else None
    if not isinstance(block, dict):
        raise IrisMailError(
            f"{path} has no 'installed' section: create the OAuth client with "
            "application type 'Desktop app' and download its JSON."
        )
    try:
        return ClientSecret(
            client_id=str(block["client_id"]),
            client_secret=str(block["client_secret"]),
            auth_uri=_require_google_https(str(block["auth_uri"]), "auth_uri"),
            token_uri=_require_google_https(str(block["token_uri"]), "token_uri"),
        )
    except KeyError as exc:
        raise IrisMailError(f"{path} is missing the key {exc.args[0]!r}") from exc


# ---- the authorisation request -----------------------------------------------------


def pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def requested_scopes(calendar: bool = True) -> list[str]:
    return [GMAIL_SCOPE, CALENDAR_SCOPE] if calendar else [GMAIL_SCOPE]


def start_auth(
    client: ClientSecret,
    account: str = DEFAULT_ACCOUNT,
    redirect_uri: str = DEFAULT_REDIRECT_URI,
    *,
    calendar: bool = True,
    login_hint: str | None = None,
) -> str:
    """Create the account's pending session and return the URL to open in the browser."""
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    scopes = requested_scopes(calendar)
    write_private_json(
        pending_path(account),
        {
            "state": state,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "scopes": scopes,
            "created_at": time.time(),
        },
    )
    params = {
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{client.auth_uri}?{urllib.parse.urlencode(params)}"


def load_pending(account: str = DEFAULT_ACCOUNT) -> dict[str, Any]:
    """Load the account's pending session or explain how to start one."""
    path = pending_path(account)
    if not path.exists():
        raise IrisMailError(
            f"no pending sign-in for the account '{account}': run "
            f"`iris-mail google auth --account {account}` (or `gmail auth-url`) first"
        )
    data = read_secret_json(path, "pending Google auth session")
    fresh = time.time() - float(data.get("created_at", 0)) < PENDING_MAX_AGE_SECONDS
    if not fresh or not data.get("state") or not data.get("code_verifier"):
        raise IrisMailError(
            f"the pending sign-in for '{account}' is stale: run "
            f"`iris-mail google auth --account {account}` again"
        )
    return data


def parse_callback(text: str) -> tuple[str, str | None]:
    """Accept a full redirect URL, a query string, or a bare code; return (code, state)."""
    text = text.strip()
    if not text:
        raise IrisMailError("empty authorization code")
    looks_like_url = text.startswith(("http://", "https://", "?")) or "code=" in text
    if not looks_like_url:
        return urllib.parse.unquote(text), None
    query = text.split("?", 1)[1] if "?" in text else text
    params = urllib.parse.parse_qs(query.split("#", 1)[0])
    if "error" in params:
        raise IrisMailError(
            f"Google returned an error instead of a code: {params['error'][0]}"
        )
    if "code" not in params:
        raise IrisMailError("no 'code' parameter found in the pasted URL")
    return params["code"][0], params.get("state", [None])[0]


def granted_scopes(scope_text: str | None) -> set[str]:
    return set((scope_text or "").split())


def scope_label(scope_text: str | None) -> str:
    """Short names of the known scopes, for status lines (`gmail.readonly calendar.events`)."""
    return " ".join(
        SCOPE_NAMES[s]
        for s in (GMAIL_SCOPE, CALENDAR_SCOPE)
        if s in granted_scopes(scope_text)
    )


def check_scopes(granted: str | None) -> None:
    """Refuse anything outside the allowed read-only set, and a token without Gmail."""
    scopes = granted_scopes(granted)
    if not scopes:
        raise ScopeRefused(
            "Google did not report the granted scopes; refusing to store the token."
        )
    extra = sorted(scopes - ALLOWED_SCOPES)
    if extra:
        raise ScopeRefused(
            "Refusing to store the token: Google granted more than read-only Gmail and "
            f"calendar event access ({', '.join(extra)}). Gmail is read-only by design and "
            "calendar access is limited to events. The token was discarded without being "
            "written. Create a dedicated OAuth client and approve only what it asks for."
        )
    if GMAIL_SCOPE not in scopes:
        raise ScopeRefused(
            f"Refusing to store the token: {GMAIL_SCOPE} was not granted."
        )


# ---- the token endpoint ------------------------------------------------------------


def post_form(url: str, fields: dict[str, str], timeout: int = 30) -> dict[str, Any]:
    """POST an OAuth form to Google's token endpoint and return the JSON reply."""
    body = urllib.parse.urlencode(fields).encode("ascii")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise OAuthError(_oauth_error_text(exc)) from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise OAuthError(
            f"token endpoint unreachable or malformed reply: {exc}"
        ) from exc


def _oauth_error_text(exc: urllib.error.HTTPError) -> str:
    """Google's error code and description only; never echo request fields."""
    try:
        payload = json.loads(exc.read().decode("utf-8"))
        return f"{exc.code} {payload.get('error')}: {payload.get('error_description', '')}".strip()
    except (ValueError, OSError):
        return f"HTTP {exc.code} from the token endpoint"
    finally:
        exc.close()


def exchange_code(
    client: ClientSecret, code: str, pending: dict[str, Any]
) -> dict[str, Any]:
    """Swap the authorization code for tokens (PKCE verifier included)."""
    return post_form(
        client.token_uri,
        {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": client.client_id,
            "client_secret": client.client_secret,
            "redirect_uri": pending["redirect_uri"],
            "code_verifier": pending["code_verifier"],
        },
    )


def token_record(
    client: ClientSecret, reply: dict[str, Any], old: str = ""
) -> dict[str, Any]:
    """The on-disk token. Scope is verified before this is ever written."""
    refresh = reply.get("refresh_token") or old
    if not refresh:
        raise IrisMailError(
            "Google returned no refresh token. Remove the app at "
            "https://myaccount.google.com/permissions and sign in again."
        )
    return {
        "access_token": reply["access_token"],
        "refresh_token": refresh,
        "expires_at": time.time() + float(reply.get("expires_in", 3600)),
        "scope": reply["scope"],
        "token_type": reply.get("token_type", "Bearer"),
        "client_id": client.client_id,
    }


def finish_auth(
    client: ClientSecret,
    pasted: str,
    account: str = DEFAULT_ACCOUNT,
    *,
    require_state: bool = False,
) -> str:
    """Exchange the code, verify scopes, store the account's token. Returns a status line.

    `require_state` is set by the loopback listener, which always has a state to compare;
    the paste flow also accepts a bare code, which PKCE still binds to this session.
    """
    pending = load_pending(account)
    code, state = parse_callback(pasted)
    if state is None and require_state:
        raise IrisMailError("the redirect carried no state parameter; refusing it")
    if state is not None and not secrets.compare_digest(state, pending["state"]):
        raise IrisMailError(
            "OAuth state mismatch: start the sign-in again for a fresh session"
        )
    reply = exchange_code(client, code, pending)
    check_scopes(reply.get("scope"))
    write_private_json(token_path(account), token_record(client, reply))
    pending_path(account).unlink(missing_ok=True)
    return (
        f"OK: token stored at {token_path(account)} "
        f"(account: {account}, scopes: {scope_label(reply.get('scope'))})"
    )


# ---- stored tokens -----------------------------------------------------------------


def load_token(account: str = DEFAULT_ACCOUNT) -> dict[str, Any]:
    """Load the account's stored token and re-verify its scopes."""
    data = read_secret_json(token_path(account), f"Google token for '{account}'")
    if not isinstance(data, dict) or not data.get("refresh_token"):
        raise IrisMailError(
            f"the Google token for '{account}' is malformed: run "
            f"`iris-mail google auth --account {account}` again"
        )
    check_scopes(data.get("scope"))
    return data


def refresh_token(
    client: ClientSecret, token: dict[str, Any], account: str = DEFAULT_ACCOUNT
) -> dict[str, Any]:
    """Use the refresh token for a new access token; persist and return it."""
    reply = post_form(
        client.token_uri,
        {
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
            "client_id": client.client_id,
            "client_secret": client.client_secret,
        },
    )
    reply.setdefault("scope", token["scope"])
    check_scopes(reply["scope"])
    updated = token_record(client, reply, old=token["refresh_token"])
    write_private_json(token_path(account), updated)
    return updated


def valid_access_token(
    client: ClientSecret | None = None, account: str = DEFAULT_ACCOUNT
) -> str:
    """An access token good for at least two minutes, refreshing if needed."""
    token = load_token(account)
    if token["expires_at"] - time.time() > REFRESH_MARGIN_SECONDS:
        return str(token["access_token"])
    client = client or load_client_secret()
    return str(refresh_token(client, token, account)["access_token"])


def calendar_granted(account: str = DEFAULT_ACCOUNT) -> bool:
    """Whether the account's stored token includes calendar read access."""
    return CALENDAR_SCOPE in granted_scopes(load_token(account).get("scope"))


def require_calendar(account: str = DEFAULT_ACCOUNT) -> None:
    """Calendar commands call this: say plainly when the account was signed in Gmail-only."""
    require_setup(account, "Calendar")
    if not calendar_granted(account):
        raise CalendarNotGranted(
            f"Calendar is not granted for the account '{account}': it was signed in with "
            f"Gmail only. Run `iris-mail google auth --account {account} --listen` again "
            "and approve calendar event access."
        )


def stored_scope_summary(account: str = DEFAULT_ACCOUNT) -> str:
    """A non-secret description of the stored token for `check`."""
    data = read_json(token_path(account), f"Google token for '{account}'")
    expires = float(data.get("expires_at", 0)) - time.time()
    return f"scope={data.get('scope')} access_token_expires_in={int(expires)}s"
