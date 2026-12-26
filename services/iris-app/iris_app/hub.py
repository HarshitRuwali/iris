"""What joins the phone to Iris: messages become runs, a run's events become the reply in the
feed, and whatever waits for an approval (the phone's own jobs, the desk's, another agent's)
becomes a card.

An answer of the agent can get lost after it did what it was asked. Then nothing is done twice
and nothing is guessed: the message or the card says that it is not sure, unless the agent can
still be asked.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from typing import Any

from .agent import Agent, AgentError
from .store import Store

_log = logging.getLogger("iris_app.hub")

ENDED = ("completed", "failed", "cancelled", "interrupted")
POLL_S = 2.0  # between two looks when the agent cannot say that something changed
WAIT_S = 20  # how long it holds a question about what waits, when nothing does
WRITE_EVERY_S = 0.4  # how often a streaming reply is written to the feed
LONG_JOB_S = 120  # a job that took longer than this rings when it is done
REMIND_S = 600  # and an approval rings again this long before it lapses
RETRY_S = 2.0
FIND_TRIES = 5
INSTRUCTIONS = (
    "The owner is typing to you from the phone app. Answer in plain text without Markdown, "
    "short enough for a phone screen. The owner can approve a plan in the app."
)
LOST = (
    "Iris no longer knows this job: she was restarted, or it ended while the app was off. "
    "Ask her how it went before you send it again."
)
UNREACHABLE = "Iris is not reachable right now. Send it again in a minute."
UNSURE = "Iris may or may not have got this. Ask her before you send it again."
BUSY = "Iris already has as many jobs as she takes at once. Try again in a moment."


class Hub:
    """The work behind the page. `notify(title, tag)` rings the phones."""

    def __init__(self, store: Store, agent: Agent, notify: Any) -> None:
        self.store = store
        self.agent = agent
        self.notify = notify
        self.stopping = threading.Event()
        self.up = True
        self.outbox: queue.Queue[tuple[str, bool]] = queue.Queue()
        self.answering: set[str] = set()  # the cards whose answer is under way now
        self.seen = 0  # the version of the agent's runs at the last look, 0: unknown

    def start(self) -> None:
        """Pick up what a restart left, then send messages and watch for approvals."""
        for message in self.store.find("me", "sending"):
            self.outbox.put((message["id"], True))
        for reply in self.store.find("iris", "running"):
            self._follow_in_thread(reply["id"], reply["run_id"])
        for name, work in (("outbox", self._send_all), ("approvals", self._watch)):
            threading.Thread(target=work, name=name, daemon=True).start()

    # ---- messages ------------------------------------------------------------------------

    def send(self, client_id: str, text: str, new_chat: bool) -> dict[str, Any]:
        """Take the owner's message; it goes to Iris from a thread of its own. The same
        `client_id` never starts a second job. Returns the message as it is in the feed."""
        item = f"me-{client_id}"
        session = self.store.meta("session")
        if new_chat or not session:
            session = f"iris-app-{uuid.uuid4().hex[:16]}"
        body = {"text": text, "state": "sending", "session": session}
        if self.store.add(item, "me", body):
            self.store.set_meta("session", session)
            self.outbox.put((item, False))
        return self.store.get(item) or {}

    def _send_all(self) -> None:
        """Hand the messages over in their order. The flag beside a message says that it may
        have been handed over before."""
        while not self.stopping.is_set():
            item, again = self.outbox.get()
            try:
                message = self.store.get(item)
                if message is not None:
                    (self._find_run if again else self._start_run)(message)
            except Exception as exc:  # noqa: BLE001  # the next message must still go
                _log.warning("a message is stuck: %s", type(exc).__name__)
                self.stopping.wait(RETRY_S)
                self.outbox.put((item, True))

    def _start_run(self, message: dict[str, Any]) -> None:
        body = {
            "input": message["text"],
            "session_id": message["session"],
            "instructions": INSTRUCTIONS,
        }
        try:
            run_id = str(self.agent.call("POST", "/v1/runs", body)["run_id"])
        except AgentError as exc:
            _log.warning("the message was not taken: %s", exc)
            if exc.unsure:
                self._find_run(message)
            else:
                error = BUSY if exc.status == 429 else UNREACHABLE
                self.store.update(message["id"], state="failed", error=error)
            return
        self._started(message, run_id)

    def _find_run(self, message: dict[str, Any]) -> None:
        """Look whether the agent has a message whose answer was lost: its job is the one of
        the same conversation, begun since, that no reply is about yet."""
        for _ in range(FIND_TRIES):
            try:
                runs = self.agent.call("GET", "/v1/runs").get("runs") or []
            except AgentError:
                runs = []
            for run in runs:
                mine = run.get("session_id") == message["session"]
                since = float(run.get("created_at") or 0) >= message["at"] - 1
                if mine and since and not self.store.get(f"iris-{run['run_id']}"):
                    self._started(message, str(run["run_id"]))
                    return
            if self.stopping.wait(RETRY_S):
                return
        self.store.update(message["id"], state="failed", error=UNSURE)

    def _started(self, message: dict[str, Any], run_id: str) -> None:
        reply = f"iris-{run_id}"
        body = {"text": "", "state": "running", "run_id": run_id, "doing": ""}
        self.store.add(reply, "iris", {**body, "session": message["session"]})
        self.store.update(message["id"], state="sent")
        self._follow_in_thread(reply, run_id)

    def stop(self, run_id: str) -> bool:
        """Stop a job of the phone's."""
        if self.store.get(f"iris-{run_id}") is None:
            return False
        self.agent.call("POST", f"/v1/runs/{run_id}/stop")
        return True

    # ---- a run's reply ---------------------------------------------------------------------

    def _follow_in_thread(self, item: str, run_id: str) -> None:
        threading.Thread(
            target=self._follow, args=(item, run_id), name=run_id[:12], daemon=True
        ).start()

    def _follow(self, item: str, run_id: str) -> None:
        """Write the run into its feed item until it has ended."""
        reply = Reply(self.store, item)
        while not self.stopping.is_set():
            try:
                if self._read(reply, run_id):
                    return
            except Exception as exc:  # noqa: BLE001  # it must not stay "running"
                _log.warning("following %s: %s", run_id, type(exc).__name__)
            self.stopping.wait(RETRY_S)

    def _read(self, reply: Reply, run_id: str) -> bool:
        """Follow the run once; whether it is over."""
        try:
            if reply.over is None:
                for seq, event in self.agent.events(run_id, reply.last):
                    reply.take(seq, event)
            if reply.over is None:
                doc = self.agent.call("GET", f"/v1/runs/{run_id}")
                if doc.get("status") in ENDED:
                    reply.over = (str(doc["status"]), str(doc.get("output") or ""))
        except AgentError as exc:
            if exc.status == 404 and reply.over is None:
                self.store.update(reply.item, state="failed", doing="", error=LOST)
                return True
        if reply.over is None:
            return False
        reply.end(*reply.over)
        began = (self.store.get(reply.item) or {}).get("at", time.time())
        if time.time() - began > LONG_JOB_S:
            self.notify("Iris has finished a job", "done")
        return True

    # ---- approvals ---------------------------------------------------------------------------

    def _watch(self) -> None:
        while not self.stopping.is_set():
            try:
                self.look(WAIT_S if self.seen else 0)
                if self.seen:
                    continue
            except Exception as exc:  # noqa: BLE001  # the watch must outlive one bad answer
                self.seen = 0  # look again soon, not at the next change
                _log.warning("looking for approvals: %s", type(exc).__name__)
            self.stopping.wait(POLL_S)

    def look(self, wait: int = 0) -> None:
        """Bring the cards in line with what the agent waits for, at its next change or after
        `wait` seconds."""
        known = [c["id"] for c in self.store.find("approval", "pending")]
        cut_off = [
            c["id"]
            for c in self.store.find("approval", "answering")
            if c["id"] not in self.answering
        ]
        wait = 0 if cut_off else wait
        try:
            path = "/v1/runs?status=waiting_for_approval"
            path += f"&seen={self.seen}&wait={wait}" if wait else ""
            doc = self.agent.call("GET", path, wait=wait)
            runs, self.seen = doc.get("runs") or [], int(doc.get("version") or 0)
        except AgentError as exc:
            if self.up:
                _log.warning("the agent does not answer: %s", exc)
            self.up, self.seen = False, 0
            return
        self.up = True
        waiting = set()
        for run in runs:
            asked = run.get("approval") or {}
            if asked.get("request_id"):
                waiting.add(self._card(run, asked))
        for item in known:
            if item not in waiting:
                self.store.update(item, only_if="pending", state="closed")
        for item in cut_off:  # an answer went out and nothing came back
            state = "pending" if item in waiting else "unsure"
            self.store.update(item, only_if="answering", state=state)

    def _card(self, run: dict[str, Any], asked: dict[str, Any]) -> str:
        """The card of one question, made (and rung for) when it is new."""
        item = f"approval-{asked['request_id']}"
        until = asked.get("expires_at")
        body = {
            "state": "pending",
            "request_id": asked["request_id"],
            "run_id": run["run_id"],
            "summary": str(asked.get("description") or "").split("\nCommands:\n")[0],
            "commands": str(asked.get("command") or ""),
            "from": self._asker(str(run.get("session_id") or "")),
            "expires_at": until,
        }
        if self.store.add(item, "approval", body):
            self.notify("Iris needs a yes", "ask")
            return item
        card = self.store.get(item) or {}
        left = until - time.time() if isinstance(until, (int, float)) else REMIND_S
        due = left < REMIND_S and time.time() - card.get("at", 0) > REMIND_S
        if due and card.get("state") == "pending" and not card.get("reminded"):
            self.store.update(item, only_if="pending", reminded=True)
            self.notify("Iris is still waiting for a yes", "ask")
        return item

    def _asker(self, session: str) -> str:
        """Whose job asks, for the card."""
        if session.startswith("a2a:"):
            return session.split(":")[1]
        return "phone" if session.startswith("iris-app-") else "desk"

    def answer(self, request_id: str, choice: str) -> tuple[bool, str]:
        """Give the owner's answer to the agent; whether it counted, and the card's state."""
        item = f"approval-{request_id}"
        card = self.store.get(item)
        if card is None:
            return False, "unknown"
        with self.store.changed:  # one answer at a time gets past the next lines
            if card["id"] in self.answering:
                return False, "answering"
            self.answering.add(item)
        try:
            fields = {"state": "answering", "choice": choice}
            if not self.store.update(item, only_if="pending", **fields):
                return False, str((self.store.get(item) or {}).get("state"))
            return self._hand_over(card, choice)
        except AgentError:
            self.answering.discard(item)
            self.look()  # the owner is waiting to know whether it counted
            raise
        finally:
            self.answering.discard(item)

    def _hand_over(self, card: dict[str, Any], choice: str) -> tuple[bool, str]:
        body = {"choice": choice, "request_id": card["request_id"]}
        try:
            self.agent.call("POST", f"/v1/runs/{card['run_id']}/approval", body)
        except AgentError as exc:
            if exc.status in (404, 409):
                self.store.update(card["id"], state="closed")
                return False, "closed"
            if not exc.unsure:  # it was not given: it can be tried again
                self.store.update(card["id"], state="pending")
            raise  # else the card stays "answering" until `look` finds out
        state = "approved" if choice == "once" else "denied"
        self.store.update(card["id"], state=state)
        return True, state


class Reply:
    """A run's reply as it grows."""

    def __init__(self, store: Store, item: str) -> None:
        self.store = store
        self.item = item
        self.last = -1
        self.text = ""
        self.fresh = False  # a tool ran since the last words
        self.written = 0.0
        self.over: tuple[str, str] | None = None  # the end's status and output

    def take(self, seq: int, event: dict[str, Any]) -> None:
        """One event of the run."""
        self.last = max(self.last, seq)
        kind = str(event.get("event"))
        if kind == "message.delta":
            gap = "\n\n" if self.fresh and self.text else ""
            self.fresh = False
            self.text += gap + str(event.get("delta") or "")
            if time.monotonic() - self.written > WRITE_EVERY_S:
                self._write(doing="")
        elif kind == "tool.started":
            self.fresh = True
            self._write(doing=str(event.get("preview") or event.get("tool") or ""))
        elif kind == "approval.request":
            self._write(doing="Waiting for your yes")
        elif kind == "approval.responded":
            self._write(doing="")
        elif kind.startswith("run.") and kind[4:] in ENDED:
            self.over = (kind[4:], str(event.get("output") or ""))

    def _write(self, **fields: Any) -> None:
        self.written = time.monotonic()
        self.store.update(self.item, text=self.text, **fields)

    def end(self, status: str, output: str) -> None:
        """The final text: the agent's own output, which leaves out what was said on the
        way."""
        fields: dict[str, Any] = {"state": "done", "doing": ""}
        if status == "failed":
            fields = {**fields, "state": "failed", "error": "This job failed."}
        elif status != "completed":
            fields["state"] = "stopped"
        self.store.update(self.item, text=output.strip() or self.text, **fields)
