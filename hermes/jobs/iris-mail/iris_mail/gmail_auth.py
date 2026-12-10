"""Gmail OAuth for a headless box: installed-app flow, PKCE, readonly scope only.

Flow (mirrors Hermes's google-workspace skill, with one scope instead of eight):

1. `auth-url` writes a pending session (state and PKCE verifier) and prints a URL.
2. The owner opens the URL on his laptop, approves, and the browser lands on an
   unreachable `http://localhost` page. He copies that page's address.
3. `auth-code` exchanges the code. The token is stored only if Google granted
   exactly `gmail.readonly`; anything wider is refused and never written.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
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

SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
DEFAULT_REDIRECT_URI = "http://localhost:8765"
PENDING_MAX_AGE_SECONDS = 3600
REFRESH_MARGIN_SECONDS = 120
_GOOGLE_SUFFIXES = ("googleapis.com", "google.com")


class ScopeRefused(IrisMailError):
    """Google granted a scope other than gmail.readonly."""


class OAuthError(IrisMailError):
    """The token endpoint rejected a request."""


@dataclass(frozen=True)
class ClientSecret:
    """The OAuth client from the Google Cloud console (Desktop app type)."""

    client_id: str
    client_secret: str
    auth_uri: str
    token_uri: str


def client_secret_path() -> Path:
    return config_dir() / "gmail_client_secret.json"


def token_path() -> Path:
    return config_dir() / "gmail_token.json"


def pending_path() -> Path:
    return config_dir() / "gmail_pending.json"


def _require_google_https(url: str, what: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    trusted = any(host == s or host.endswith("." + s) for s in _GOOGLE_SUFFIXES)
    if parsed.scheme != "https" or not trusted:
        raise IrisMailError(f"{what} must be an https Google URL, got {url!r}")
    return url


def require_setup() -> None:
    """Say what is missing, in setup order, instead of a bare file-not-found."""
    if not client_secret_path().exists():
        raise IrisMailError(
            f"Gmail is not configured: no OAuth client at {client_secret_path()}. "
            "See the README, Credentials, Gmail."
        )
    if not token_path().exists():
        raise IrisMailError(
            "Gmail is not authorised yet: run `iris-mail gmail auth-url`, approve "
            "read-only access, then `iris-mail gmail auth-code -`."
        )


def load_client_secret(path: Path | None = None) -> ClientSecret:
    """Read and validate gmail_client_secret.json (an installed-app client)."""
    path = path or client_secret_path()
    data = read_secret_json(path, "Gmail client secret")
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


def pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, S256 code_challenge)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def start_auth(client: ClientSecret, redirect_uri: str = DEFAULT_REDIRECT_URI) -> str:
    """Create the pending session and return the URL the owner must open."""
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)
    write_private_json(
        pending_path(),
        {
            "state": state,
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
            "created_at": time.time(),
        },
    )
    query = urllib.parse.urlencode(
        {
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": SCOPE,
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "false",
        }
    )
    return f"{client.auth_uri}?{query}"


def load_pending() -> dict[str, Any]:
    """Load the pending session or explain how to start one."""
    path = pending_path()
    if not path.exists():
        raise IrisMailError("no pending Gmail auth session: run `gmail auth-url` first")
    data = read_secret_json(path, "pending Gmail auth session")
    fresh = time.time() - float(data.get("created_at", 0)) < PENDING_MAX_AGE_SECONDS
    if not fresh or not data.get("state") or not data.get("code_verifier"):
        raise IrisMailError(
            "pending Gmail auth session is stale: run `gmail auth-url` again"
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


def check_scopes(granted: str | None) -> None:
    """Refuse anything but exactly gmail.readonly."""
    scopes = set((granted or "").split())
    if not scopes:
        raise ScopeRefused(
            "Google did not report the granted scopes; refusing to store the token."
        )
    extra = sorted(scopes - {SCOPE})
    if extra:
        raise ScopeRefused(
            "Refusing to store the token: Google granted more than gmail.readonly "
            f"({', '.join(extra)}). iris-mail is read-only by design. The token was "
            "discarded without being written. Create a dedicated OAuth client and "
            "approve only 'Read all resources and their metadata'."
        )
    if SCOPE not in scopes:
        raise ScopeRefused(f"Refusing to store the token: {SCOPE} was not granted.")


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
            "https://myaccount.google.com/permissions and run `gmail auth-url` again."
        )
    return {
        "access_token": reply["access_token"],
        "refresh_token": refresh,
        "expires_at": time.time() + float(reply.get("expires_in", 3600)),
        "scope": reply["scope"],
        "token_type": reply.get("token_type", "Bearer"),
        "client_id": client.client_id,
    }


def finish_auth(client: ClientSecret, pasted: str) -> str:
    """Exchange the pasted code, verify scopes, store the token. Returns a status line."""
    pending = load_pending()
    code, state = parse_callback(pasted)
    if state is not None and not secrets.compare_digest(state, pending["state"]):
        raise IrisMailError(
            "OAuth state mismatch: run `gmail auth-url` again for a fresh session"
        )
    reply = exchange_code(client, code, pending)
    check_scopes(reply.get("scope"))
    write_private_json(token_path(), token_record(client, reply))
    pending_path().unlink(missing_ok=True)
    return f"OK: token stored at {token_path()} (scope: gmail.readonly)"


def load_token() -> dict[str, Any]:
    """Load the stored token and re-verify its scope."""
    data = read_secret_json(token_path(), "Gmail token")
    if not isinstance(data, dict) or not data.get("refresh_token"):
        raise IrisMailError("Gmail token file is malformed: run `gmail auth-url` again")
    check_scopes(data.get("scope"))
    return data


def refresh_token(client: ClientSecret, token: dict[str, Any]) -> dict[str, Any]:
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
    write_private_json(token_path(), updated)
    return updated


def valid_access_token(client: ClientSecret | None = None) -> str:
    """An access token good for at least two minutes, refreshing if needed."""
    token = load_token()
    if token["expires_at"] - time.time() > REFRESH_MARGIN_SECONDS:
        return str(token["access_token"])
    client = client or load_client_secret()
    return str(refresh_token(client, token)["access_token"])


def stored_scope_summary() -> str:
    """A non-secret description of the stored token for `gmail check`."""
    data = read_json(token_path(), "Gmail token")
    expires = float(data.get("expires_at", 0)) - time.time()
    return f"scope={data.get('scope')} access_token_expires_in={int(expires)}s"
