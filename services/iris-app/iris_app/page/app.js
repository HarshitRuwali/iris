"use strict";
// The page of iris-app: one chat, the approvals that wait, and the notifications switch.
// Everything from the server is put in with textContent, never as HTML.

const $ = (id) => document.getElementById(id);
const items = new Map(); // id -> the item, as the feed last gave it
const busy = new Set(); // approvals being answered
const HOLD_MS = 700;
let seq = 0;
let me = null;
let newChat = false;
let agentUp = true;
let polling = false;
let problem = "";

async function api(method, path, body, signal) {
  const options = { method, signal };
  if (body !== undefined || method !== "GET") {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body || {});
  }
  const reply = await fetch(path, options);
  const doc = await reply.json().catch(() => ({}));
  if (!reply.ok) throw Object.assign(new Error(doc.error || `HTTP ${reply.status}`), { status: reply.status, doc });
  return doc;
}

function el(tag, name, text) {
  const node = document.createElement(tag);
  if (name) node.className = name;
  if (text !== undefined) node.textContent = text;
  return node;
}

function button(text, name, press) {
  const node = el("button", name, text);
  node.type = "button";
  node.addEventListener("click", press);
  return node;
}

function clock(seconds) {
  return new Date(seconds * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

// ---- drawing ----

function drawItem(item) {
  if (item.kind === "me") {
    const out = [el("div", "msg me", item.text)];
    if (item.state === "sending") out.push(el("div", "small", "Sending"));
    if (item.state === "failed") {
      const row = el("div", "small error", `${item.error} `);
      row.append(button("Use this text again", "quiet", () => { $("text").value = item.text; grow(); $("text").focus(); }));
      out.push(row);
    }
    return out;
  }
  if (item.kind === "note") return [el("div", "msg note", item.text)];
  if (item.kind === "approval") {
    const word = { approved: "You said yes", denied: "You said no", closed: "No longer needed, or answered elsewhere" }[item.state];
    return word ? [el("div", "small", `${word}: ${item.summary || item.commands}`)] : [];
  }
  const out = [];
  if (item.text) out.push(el("div", "msg iris", item.text));
  if (item.state === "running") {
    const row = el("div", "doing");
    row.append(el("span", "", item.doing || "Working"), button("Stop", "quiet", () => stop(item.run_id)));
    out.push(row);
  } else if (item.state === "stopped") out.push(el("div", "small", "Stopped"));
  else if (item.state === "failed") out.push(el("div", "small error", item.error));
  else if (!item.text) out.push(el("div", "small", "Done, with nothing to say"));
  return out;
}

function drawFeed() {
  const feed = $("feed");
  const atEnd = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80;
  const nodes = [];
  let session = null;
  for (const item of [...items.values()].sort((a, b) => a.at - b.at)) {
    if (item.kind === "me" && item.session !== session) {
      if (session) nodes.push(el("div", "small break", "New chat"));
      session = item.session;
    }
    nodes.push(...drawItem(item));
  }
  if (newChat && session) nodes.push(el("div", "small break", "New chat: your next message starts it"));
  if (!nodes.length) nodes.push(el("p", "empty", "Ask Iris anything, or hand her a job. She asks here before she changes something."));
  feed.replaceChildren(...nodes);
  if (atEnd) feed.scrollTop = feed.scrollHeight;
}

function drawAsks() {
  const open = [...items.values()].filter((i) => i.kind === "approval" && (i.state === "pending" || i.state === "answering"));
  const box = $("asks");
  const shown = new Map([...box.children].map((n) => [n.dataset.id, n]));
  // A card stays the same element while it is open, so a feed update cannot swap the button
  // under a finger that is holding it.
  for (const [id, node] of shown) if (!open.some((i) => i.id === id)) node.remove();
  for (const item of open.sort((a, b) => a.at - b.at)) {
    const card = shown.get(item.id) || box.appendChild(ask(item));
    for (const b of card.querySelectorAll("button")) b.disabled = busy.has(item.id) || item.state === "answering";
  }
  box.hidden = !open.length;
}

function ask(item) {
  const card = el("div", "ask");
  card.dataset.id = item.id;
  const who = { phone: "Iris needs a yes", desk: "Iris needs a yes, for a job from the desk" }[item.from]
    || `Iris needs a yes, for a job from ${item.from}`;
  const until = item.expires_at ? ` Open until ${clock(item.expires_at)}.` : "";
  const yes = button("Hold to approve", "yes", (event) => {
    // A keyboard or a screen reader cannot hold: it gets a question instead.
    if (event.detail === 0 && confirm("Run exactly these commands?")) answer(item, "once");
  });
  holdable(yes, () => answer(item, "once"));
  const row = el("div", "answers");
  row.append(button("No", "no", () => answer(item, "deny")), yes);
  card.append(el("strong", "", who));
  if (item.summary && item.summary !== item.commands) card.append(el("p", "", item.summary));
  const lines = item.commands.split("\n").length;
  if (lines > 6) card.append(el("p", "small", `${lines} lines. Scroll to read them all.`));
  card.append(el("pre", "", item.commands), el("p", "small", `A yes runs exactly this, once.${until}`), row);
  return card;
}

function holdable(node, done) {
  let timer = 0;
  const end = () => { clearTimeout(timer); node.classList.remove("held"); };
  node.addEventListener("pointerdown", (event) => {
    if (event.button || node.disabled) return;
    node.classList.add("held");
    timer = setTimeout(() => { end(); done(); }, HOLD_MS);
  });
  for (const name of ["pointerup", "pointercancel", "pointerleave"]) node.addEventListener(name, end);
  node.addEventListener("contextmenu", (event) => event.preventDefault());
}

function drawBanner() {
  const text = problem || (agentUp ? "" : "Iris is not answering. Her box is reachable, her agent is not.");
  $("banner").textContent = text;
  $("banner").hidden = !text;
}

function draw() { drawFeed(); drawAsks(); drawBanner(); }

function say(text) {
  problem = text;
  drawBanner();
}

// ---- doing ----

function take(doc) {
  for (const item of doc.items) items.set(item.id, item);
  seq = doc.seq ?? seq;
  agentUp = doc.agent_up ?? agentUp;
  draw();
}

async function poll() {
  if (polling) return;
  polling = true;
  while (!document.hidden && me) {
    // iOS can leave a request of a sleeping page hanging: none is waited for longer than this.
    const limit = AbortSignal.timeout(30000);
    try {
      const doc = await api("GET", `/v1/feed?after=${seq}&wait=${seq ? 20 : 0}`, undefined, limit);
      problem = "";
      if (doc.items.length || doc.agent_up !== agentUp || !seq) take(doc);
      else drawBanner();
      seq = doc.seq;
    } catch (error) {
      if (error.status === 401) { me = null; start(); break; }
      say("Can't reach Iris's box. Is Tailscale on?");
      await new Promise((r) => setTimeout(r, 2000));
    }
  }
  polling = false;
}

async function answer(item, choice) {
  if (busy.has(item.id)) return;
  busy.add(item.id);
  drawAsks();
  try {
    await api("POST", `/v1/approvals/${item.request_id}`, { choice });
    say("");
  } catch (error) {
    say(error.status === 409 ? "That one is no longer open." : "Your answer did not get through. Try again.");
  }
  busy.delete(item.id);
  drawAsks();
}

async function stop(run) {
  try { await api("POST", `/v1/runs/${run}/stop`); } catch { say("The stop did not get through. Try again."); }
}

function grow() {
  const text = $("text");
  text.style.height = "auto";
  text.style.height = `${text.scrollHeight + 2}px`;
}

// crypto.randomUUID needs a secure page, which this always is.
let pending = null; // {id, text}: kept after a failure, so sending again cannot start it twice

$("say").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = $("text").value.trim();
  if (!text || $("send").disabled) return;
  if (!pending || pending.text !== text) pending = { id: crypto.randomUUID(), text };
  $("send").disabled = true;
  try {
    const item = await api("POST", "/v1/messages", { client_id: pending.id, text, new_chat: newChat });
    items.set(item.id, item);
    pending = null;
    newChat = false;
    $("text").value = "";
    grow();
    problem = "";
    draw();
    $("feed").scrollTop = $("feed").scrollHeight;
  } catch {
    say("Not sent. Your text is still here; try again.");
  }
  $("send").disabled = false;
});

$("text").addEventListener("input", grow);
$("text").addEventListener("keydown", (event) => {
  // Enter sends with a keyboard; on a phone it is a new line, and Send sends.
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing && matchMedia("(hover: hover)").matches) {
    event.preventDefault();
    $("say").requestSubmit();
  }
});
$("new").addEventListener("click", () => { newChat = !newChat; draw(); $("text").focus(); });

$("pair").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("POST", "/v1/pair", { code: $("code").value, name: $("name").value.trim() });
    say("");
    start();
  } catch (error) {
    say(error.status ? `Not paired: ${error.message}.` : "Can't reach Iris's box. Is Tailscale on?");
  }
});

// ---- notifications ----

function bytes(text) {
  const raw = atob(text.replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

async function subscribe() {
  const worker = await navigator.serviceWorker.ready;
  const old = await worker.pushManager.getSubscription();
  const sub = old || await worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes(me.push_key) });
  await api("PUT", "/v1/push", { endpoint: sub.endpoint });
}

async function bell() {
  const can = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
  const installed = navigator.standalone || matchMedia("(display-mode: standalone)").matches;
  const apple = "standalone" in navigator;
  $("bell").hidden = true;
  if (!can) {
    if (apple && !installed) say("For notifications: Share, then Add to Home Screen, and open Iris from there.");
    return;
  }
  // The phone may have dropped the subscription since: every open checks it.
  if (Notification.permission === "granted") await subscribe().catch(() => { $("bell").hidden = false; });
  else if (Notification.permission === "default") $("bell").hidden = false;
}

$("bell").addEventListener("click", async () => {
  try {
    if (await Notification.requestPermission() !== "granted") return say("Notifications are off for Iris in the phone's settings.");
    await subscribe();
    await api("POST", "/v1/push/test");
    $("bell").hidden = true;
  } catch { say("Notifications could not be turned on. Try again."); }
});

async function clearNotices() {
  const worker = await navigator.serviceWorker?.getRegistration();
  for (const notice of await worker?.getNotifications?.() || []) notice.close();
}

// ---- start ----

async function start() {
  try {
    me = await api("GET", "/v1/me");
  } catch (error) {
    me = null;
    if (error.status !== 401) {
      say(error.status === 403 ? "Open this page by its tailnet address." : "Can't reach Iris's box. Is Tailscale on?");
      if (!error.status) setTimeout(start, 3000);
      return;
    }
  }
  for (const id of ["feed", "say", "new"]) $(id).hidden = !me;
  $("pair").hidden = Boolean(me);
  if (!me) { items.clear(); seq = 0; $("asks").hidden = true; return; }
  problem = "";
  drawBanner();
  poll();
  bell();
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  clearNotices();
  if (me) poll(); else start();
});
if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js");
clearNotices();
start();
