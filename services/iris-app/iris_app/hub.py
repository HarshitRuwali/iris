"""What joins the phone to Iris: messages become runs, a run's events become the reply in the
feed, and whatever waits for an approval (the phone's own jobs, the desk's, another agent's)
becomes a card.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from typing import Any

from .agent import Agent, AgentError
from .store import Store

_log = logging.getLogger("iris_app.hub")

ENDED = ("completed", "failed", "cancelled", "interrupted")
POLL_S = 2.0
WRITE_EVERY_S = 0.4  # how often a streaming reply is written to the feed
LONG_JOB_S = 120  # a job that took longer than this rings when it is done
REMIND_S = 600  # and an approval rings again this long before it lapses
RETRY_S = 2.0
INSTRUCTIONS = (
    "The owner is typing to you from the phone app. Answer in plain text without Markdown, "
    "short enough for a phone screen. The owner can approve a plan in the app."
)
LOST = (
    "Iris was restarted while she worked on this. What she had done is done; ask again."
)
UNREACHABLE = "Iris is not reachable right now. Send it again in a minute."
UNSURE = (
    "The app restarted while sending this. Iris may have it: ask her before resending."
)
BUSY = "Iris already has as many jobs as she takes at once. Try again in a moment."


class Hub:
    """The work behind the page. `notify` rings the phones."""

    def __init__(self, store: Store, agent: Agent, notify: Any) -> None:
        self.store = store
        self.agent = agent
        self.notify = notify
        self.stopping = threading.Event()
        self.up = True

    def start(self) -> None:
        """Pick up what a restart left, then watch for approvals."""
        for message in self.store.find("me", "sending"):
            self.store.update(message["id"], state="failed", error=UNSURE)
        for card in self.store.find("approval", "answering"):
            self.store.update(card["id"], state="pending")
        for reply in self.store.find("iris", "running"):
            self._follow_in_thread(reply["id"], reply["run_id"])
        threading.Thread(target=self._watch, name="approvals", daemon=True).start()

    # ---- messages ------------------------------------------------------------------------

    def send(self, client_id: str, text: str, new_chat: bool) -> dict[str, Any]:
        """Hand the owner's message to Iris. The same `client_id` never starts a second
        job. Returns the message as it is in the feed."""
        item = f"me-{client_id}"
        session = self.store.meta("session")
        if new_chat or not session:
            session = f"iris-app-{uuid.uuid4().hex[:16]}"
        body = {"text": text, "state": "sending", "session": session}
        if self.store.add(item, "me", body):
            self.store.set_meta("session", session)
            self._start_run(item, text, session)
        return self.store.get(item) or {}

    def _start_run(self, item: str, text: str, session: str) -> None:
        body = {"input": text, "session_id": session, "instructions": INSTRUCTIONS}
        try:
            run_id = str(self.agent.call("POST", "/v1/runs", body)["run_id"])
        except (AgentError, KeyError) as exc:
            busy = getattr(exc, "status", 0) == 429
            _log.warning("the message was not taken: %s", exc)
            self.store.update(item, state="failed", error=BUSY if busy else UNREACHABLE)
            return
        reply = f"iris-{run_id}"
        body = {"text": "", "state": "running", "run_id": run_id, "session": session}
        self.store.add(reply, "iris", {**body, "doing": ""})
        self.store.update(item, state="sent")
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
        began = time.time()
        reply = Reply(self.store, item)
        while not self.stopping.is_set():
            try:
                for seq, event in self.agent.events(run_id, reply.last):
                    reply.take(seq, event)
                doc = self.agent.call("GET", f"/v1/runs/{run_id}")
            except AgentError as exc:
                if exc.status == 404:
                    self.store.update(item, state="failed", doing="", error=LOST)
                    return
                self.stopping.wait(RETRY_S)
                continue
            if doc.get("status") in ENDED:
                reply.end(doc)
                began = min(began, float(doc.get("created_at") or began))
                if time.time() - began > LONG_JOB_S:
                    self.notify("Iris has finished a job")
                return
            self.stopping.wait(RETRY_S)

    # ---- approvals ---------------------------------------------------------------------------

    def _watch(self) -> None:
        while not self.stopping.wait(POLL_S):
            try:
                self.look()
            except Exception as exc:  # noqa: BLE001  # the watch must outlive one bad answer
                _log.warning("looking for approvals: %s", type(exc).__name__)

    def look(self) -> None:
        """Bring the cards in line with what the agent waits for."""
        path = "/v1/runs?status=waiting_for_approval"
        known = {c["id"] for c in self.store.find("approval", "pending")}
        try:
            runs = self.agent.call("GET", path).get("runs") or []
        except AgentError as exc:
            if self.up:
                _log.warning("the agent does not answer: %s", exc)
            self.up = False
            return
        self.up = True
        waiting = set()
        for run in runs:
            asked = run.get("approval") or {}
            if asked.get("request_id"):
                waiting.add(self._card(run, asked))
        for item in known - waiting:
            self.store.update(item, only_if="pending", state="closed")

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
            self.notify("Iris needs a yes")
            return item
        card = self.store.get(item) or {}
        left = until - time.time() if isinstance(until, (int, float)) else REMIND_S
        due = left < REMIND_S and time.time() - card.get("at", 0) > REMIND_S
        if due and card.get("state") == "pending" and not card.get("reminded"):
            self.store.update(item, only_if="pending", reminded=True)
            self.notify("Iris is still waiting for a yes")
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
        if not self.store.update(item, only_if="pending", state="answering"):
            return False, str((self.store.get(item) or {}).get("state"))
        body = {"choice": choice, "request_id": request_id}
        try:
            self.agent.call("POST", f"/v1/runs/{card['run_id']}/approval", body)
        except AgentError as exc:
            gone = exc.status in (404, 409)
            state = (
                "closed" if gone else "pending"
            )  # not reached: it can be tried again
            self.store.update(item, only_if="answering", state=state)
            if gone:
                return False, state
            raise
        state = "approved" if choice == "once" else "denied"
        self.store.update(item, state=state)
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

    def take(self, seq: int, event: dict[str, Any]) -> None:
        """One event of the run."""
        self.last = max(self.last, seq)
        kind = event.get("event")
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

    def _write(self, **fields: Any) -> None:
        self.written = time.monotonic()
        self.store.update(self.item, text=self.text, **fields)

    def end(self, doc: dict[str, Any]) -> None:
        """The final text: the agent's own output, which leaves out what was said on the
        way."""
        status = str(doc["status"])
        fields: dict[str, Any] = {"state": "done", "doing": ""}
        if status == "failed":
            fields = {**fields, "state": "failed", "error": "This job failed."}
        elif status != "completed":
            fields["state"] = "stopped"
        self.store.update(
            self.item, text=str(doc.get("output") or "").strip() or self.text, **fields
        )
