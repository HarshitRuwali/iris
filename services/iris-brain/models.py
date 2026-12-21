"""Model clients for the router: one call each, no loop, no streaming. A client has
`name` (what the metrics line shows: the model id), `cap_s` (the most one call may take, or
None for the router's whole budget), `down_until` (the router's circuit breaker) and
`complete(system, user, timeout) -> str`, which raises ModelError for any failure.

LocalClient: an OpenAI-style chat completions endpoint, by default the model-queue proxy on
the tailnet with qwen3.8-27b and reasoning off (never LM Studio directly). It is often down,
so the router skips it for a while after a failure.

AnthropicClient: the Messages API called directly, with the key read from a file on each
call (default ~/.config/iris/anthropic.key, which must be readable by its owner only). The
key is never logged, printed or put in an error. The system prompt carries a cache marker,
so the static part of the prompt is cached."""

import json
import os
import pathlib
import stat
import urllib.request

LOCAL_URL = "http://127.0.0.1:8099/v1/chat/completions"
LOCAL_MODEL = "qwen3.8-27b"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_MODEL = "claude-haiku-5-5"
ANTHROPIC_VERSION = "2023-06-01"
MAX_TOKENS = 160  # a skill call or one sentence
REPLY_MAX = 1 << 16  # bytes read from a reply


class ModelError(Exception):
    """A model call failed. The text names the kind of failure, never a key, a header or
    his words."""


def post_json(opener, url, headers, body, timeout):
    """POST `body` as JSON; the decoded JSON reply, or ModelError."""
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as reply:
            return json.loads(reply.read(REPLY_MAX).decode("utf-8"))
    except (OSError, ValueError) as e:  # URLError, HTTPError, timeouts, bad JSON
        raise ModelError(type(e).__name__) from None


class LocalClient:
    cap_s = None  # set from settings
    min_s = 0.0
    ready = None  # a callable: False while the model is not loaded, see build_clients

    def __init__(self, url=LOCAL_URL, model=LOCAL_MODEL, opener=urllib.request.urlopen):
        self.url, self.name, self.opener = url, model, opener
        self.down_until = 0.0

    def complete(self, system, user, timeout):
        body = {
            "model": self.name,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "temperature": 0,
            "max_tokens": MAX_TOKENS,
            "reasoning_effort": "none",
            "stream": False,
        }
        data = post_json(self.opener, self.url, {}, body, timeout)
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ModelError("unexpected reply") from None
        if not isinstance(text, str):
            raise ModelError("unexpected reply")
        return text


class AnthropicClient:
    cap_s = None
    min_s = 0.0  # the least one call is given, set from settings
    ready = None

    def __init__(self, key_file, model=ANTHROPIC_MODEL, opener=urllib.request.urlopen):
        self.key_file, self.name, self.opener = key_file, model, opener
        self.down_until = 0.0

    def read_key(self):
        """The key, from a file only its owner can read; ModelError otherwise."""
        try:
            info = os.stat(self.key_file)
            if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
                raise ModelError("key file is not private")
            key = pathlib.Path(self.key_file).read_text(encoding="utf-8").strip()
        except OSError:
            raise ModelError("key file unreadable") from None
        if not key:
            raise ModelError("key file empty")
        return key

    def complete(self, system, user, timeout):
        headers = {"x-api-key": self.read_key(), "anthropic-version": ANTHROPIC_VERSION}
        body = {
            "model": self.name,
            "max_tokens": MAX_TOKENS,
            "temperature": 0,
            "system": [
                {
                    "type": "text",
                    "text": system,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user}],
        }
        data = post_json(self.opener, ANTHROPIC_URL, headers, body, timeout)
        try:
            blocks = [b["text"] for b in data["content"] if b.get("type") == "text"]
        except (KeyError, TypeError, AttributeError):
            raise ModelError("unexpected reply") from None
        if not blocks or not isinstance(blocks[0], str):
            raise ModelError("unexpected reply")
        return blocks[0]


class Settings:
    """The router's settings, from the environment (read once, when the router is built):

    IRIS_BRAIN_MODELS      comma list of "local" and "anthropic", in the order tried
                           (default "local,anthropic"; anthropic is skipped without a key file)
    IRIS_BRAIN_BUDGET_S    seconds the whole routing decision may take (default 1.5)
    IRIS_BRAIN_LOCAL_S     the most the local model may take of it (default 1.0)
    IRIS_BRAIN_ANTHROPIC_S the least an Anthropic call is given, even when the local model
                           used up the budget (default 0.8)
    IRIS_BRAIN_BREAK_S     seconds a failed model is skipped (default 60)
    IRIS_BRAIN_LOCAL_URL (default IRIS_FAST_URL, the fast tier's server) / IRIS_BRAIN_LOCAL_MODEL
    IRIS_BRAIN_ANTHROPIC_MODEL, IRIS_BRAIN_KEY_FILE (default ~/.config/iris/anthropic.key)
    """

    def __init__(self, env):
        self.models = [
            m.strip()
            for m in env.get("IRIS_BRAIN_MODELS", "local,anthropic").split(",")
            if m.strip()
        ]
        self.budget_s = number(env, "IRIS_BRAIN_BUDGET_S", 1.5)
        self.local_s = number(env, "IRIS_BRAIN_LOCAL_S", 1.0)
        self.anthropic_s = number(env, "IRIS_BRAIN_ANTHROPIC_S", 0.8)
        self.break_s = number(env, "IRIS_BRAIN_BREAK_S", 60.0)
        self.local_url = (
            env.get("IRIS_BRAIN_LOCAL_URL") or env.get("IRIS_FAST_URL") or LOCAL_URL
        )
        self.local_model = env.get("IRIS_BRAIN_LOCAL_MODEL") or LOCAL_MODEL
        self.anthropic_model = env.get("IRIS_BRAIN_ANTHROPIC_MODEL") or ANTHROPIC_MODEL
        home = env.get("HOME") or os.path.expanduser("~")
        self.key_file = env.get("IRIS_BRAIN_KEY_FILE") or os.path.join(
            home, ".config/iris/anthropic.key"
        )


def number(env, name, default):
    """A positive float setting; the default when it is unset or not one."""
    try:
        value = float(env.get(name, default))
    except ValueError:
        return default
    return value if value > 0 else default


def local_client(settings, opener, local_ready):
    client = LocalClient(settings.local_url, settings.local_model, opener)
    client.cap_s = settings.local_s
    if local_ready is not None:
        client.ready = lambda model=settings.local_model: local_ready(model)
    return client


def anthropic_client(settings, opener):
    client = AnthropicClient(settings.key_file, settings.anthropic_model, opener)
    client.min_s = settings.anthropic_s
    return client


def build_clients(settings, opener=urllib.request.urlopen, local_ready=None):
    """The clients to try, in order. Anthropic is left out when the key file is missing.
    `local_ready(model)`, when given, is asked before each local call: the model queue loads
    a model on demand (about 11 s) and the box holds one model at a time, so a call for a
    model that is not loaded would stall and evict another. The relay answers from its fast
    tier's keepalive. A local model that is not ready is skipped, not marked down."""
    made = []
    for kind in settings.models:
        if kind == "local":
            made.append(local_client(settings, opener, local_ready))
        elif kind == "anthropic" and os.path.isfile(settings.key_file):
            made.append(anthropic_client(settings, opener))
    return made
