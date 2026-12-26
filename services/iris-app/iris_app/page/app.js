"use strict";
// The page of iris-app: one chat, the approvals that wait, and the notifications switch.
// Everything from the server is put in with textContent, never as HTML.

const $ = (id) => document.getElementById(id);
const items = new Map(); // id -> the item, as the feed last gave it
const drawn = new Map(); // id -> {seq, nodes}: what is on the screen for it
const busy = new Set(); // approvals being answered
const HOLD_MS = 700;
const VERSION = "@VERSION@"; // the same in the page, or one of them is an old one
let seq = 0;
let me = null;
let newChat = false;
let agentUp = true;
let polling = false;
let loaded = false; // the feed has come once
let problem = ""; // what the owner should know, until the next thing they do
let offline = false;

// iOS can leave a request of a sleeping page hanging for good: every one has an end, later than
// the 15 s the server itself waits for the agent.
async function api(method, path, body) {
  const options = { method, signal: AbortSignal.timeout(28000) };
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

// Characters that do not show, or that turn the text around them: written out, so that what is
// read is what would run.
function plain(text) {
  return text.replace(/[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u00ad\u061c\u200b-\u200f\u2028-\u202e\u2060-\u206f\ufeff]/g,
    (c) => `<U+${c.codePointAt(0).toString(16).toUpperCase().padStart(4, "0")}>`);
}

// ---- drawing ----

// The nodes of an item. They stay the same while they can, so that an update of the feed does
// not take a button from under a finger.
function nodesOf(item) {
  const old = drawn.get(item.id);
  if (old && old.seq === item.seq) return old.nodes;
  let nodes;
  const row = old?.nodes.at(-1);
  if (item.kind === "iris" && item.state === "running" && row?.className === "doing") {
    row.firstChild.textContent = item.doing || "Working";
    nodes = item.text ? [el("div", "msg iris", item.text), row] : [row];
  } else nodes = drawItem(item);
  drawn.set(item.id, { seq: item.seq, nodes });
  return nodes;
}

function put(parent, nodes) {
  nodes.forEach((node, i) => {
    if (parent.childNodes[i] === node) return;
    // A node that moves up because the ones before it went stays in place: they are removed.
    while (parent.childNodes[i] && !nodes.includes(parent.childNodes[i])) parent.childNodes[i].remove();
    if (parent.childNodes[i] !== node) parent.insertBefore(node, parent.childNodes[i] || null);
  });
  while (parent.childNodes.length > nodes.length) parent.lastChild.remove();
}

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
    const said = item.choice === "once" ? "yes" : "no";
    const word = {
      approved: "You said yes", denied: "You said no", closed: "No longer open",
      unsure: `Your ${said} was sent, but Iris did not confirm it. Ask her`,
    }[item.state];
    return word ? [el("div", "small", `${word}: ${plain(item.summary || item.commands)}`)] : [];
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
    nodes.push(...nodesOf(item));
  }
  if (newChat && session) nodes.push(el("div", "small break", "New chat: your next message starts it"));
  if (!nodes.length) nodes.push(el("p", "empty", "Ask Iris anything, or hand her a job. She asks here before she changes something."));
  put(feed, nodes);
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
    card.update(busy.has(item.id) || item.state === "answering");
  }
  box.hidden = !open.length;
}

// Yes can be pressed only once the end of the commands has been on the screen.
function readFirst(card, end, yes, no) {
  let read = !("IntersectionObserver" in window);
  let waits = false;
  const show = () => {
    yes.disabled = waits || !read;
    no.disabled = waits;
    yes.textContent = read ? "Hold to approve" : "Scroll to the end first";
  };
  card.update = (now) => { waits = now; show(); };
  if (!read) {
    // The answers row covers the last 70 px of the list.
    const watch = new IntersectionObserver((seen) => {
      if (!seen.some((s) => s.isIntersecting)) return;
      read = true;
      watch.disconnect();
      show();
    }, { root: $("asks"), rootMargin: "0px 0px -70px 0px" });
    watch.observe(end);
  }
  show();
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
  const no = button("No", "no", () => answer(item, "deny"));
  row.append(no, yes);
  card.append(el("strong", "", who));
  if (item.summary && item.summary !== item.commands) card.append(el("p", "", plain(item.summary)));
  const end = el("p", "small", `A yes runs exactly this, once.${until}`);
  card.append(el("pre", "", plain(item.commands)), end, row);
  readFirst(card, end, yes, no);
  return card;
}

function holdable(node, done) {
  let timer = 0;
  const end = () => { clearTimeout(timer); node.classList.remove("held"); };
  node.addEventListener("pointerdown", (event) => {
    end();
    // One finger, and it stays on the button: a second one, or sliding off, is no yes. A touch
    // belongs to where it began until it is let go, or leaving would not be noticed.
    if (!event.isPrimary || event.button || node.disabled) return;
    if (node.hasPointerCapture(event.pointerId)) node.releasePointerCapture(event.pointerId);
    node.classList.add("held");
    timer = setTimeout(() => { end(); done(); }, HOLD_MS);
  });
  for (const name of ["pointerup", "pointercancel", "pointerleave"]) node.addEventListener(name, end);
  node.addEventListener("contextmenu", (event) => event.preventDefault());
}

function drawBanner() {
  const text = problem || (offline ? "Can't reach Iris's box. Is Tailscale on?" : "") || (agentUp ? "" : "Iris is not answering. Her box is reachable, her agent is not.");
  $("banner").textContent = text;
  $("banner").hidden = !text;
}

function draw() { drawFeed(); drawAsks(); drawBanner(); }

function say(text) {
  problem = text;
  drawBanner();
}

// ---- doing ----

// An answer that was long on its way must not undo a newer one.
function keep(item) {
  if (!(items.get(item.id)?.seq > item.seq)) items.set(item.id, item);
}

function take(doc) {
  doc.items.forEach(keep);
  seq = Math.max(seq, doc.seq ?? 0);
  agentUp = doc.agent_up ?? agentUp;
  draw();
}

async function poll() {
  if (polling) return;
  polling = true;
  while (!document.hidden && me) {
    try {
      const doc = await api("GET", `/v1/feed?after=${seq}&wait=${loaded ? 20 : 0}`);
      offline = false;
      if (doc.items.length || doc.agent_up !== agentUp || !loaded) take(doc);
      else drawBanner();
      loaded = true;
    } catch (error) {
      if (error.status === 401) { me = null; start(); break; }
      offline = true;
      drawBanner();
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
    say(error.status === 409 ? "That one is no longer open." : "Your answer was not confirmed. The card will show whether it counted.");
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
    keep(item);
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
  let old = await worker.pushManager.getSubscription();
  // The box forgets a subscription its push service has ended, and one of another key is no
  // use to it: a new one is made then.
  const key = old?.options?.applicationServerKey;
  if (old && (!me.push || (key && String(new Uint8Array(key)) !== String(bytes(me.push_key))))) {
    await old.unsubscribe();
    old = null;
  }
  const sub = old || await worker.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: bytes(me.push_key) });
  await api("PUT", "/v1/push", { endpoint: sub.endpoint });
  me.push = true;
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
  // Both at once: most opens need both, and each is a trip to the box and back.
  const first = loaded ? null : api("GET", "/v1/feed?after=0&wait=0");
  first?.catch(() => {});
  try {
    me = await api("GET", "/v1/me");
  } catch (error) {
    me = null;
    if (error.status !== 401) {
      if (error.status === 403) return say("Open this page by its tailnet address.");
      offline = true;
      drawBanner();
      setTimeout(start, 3000);
      return;
    }
  }
  for (const id of ["feed", "say", "new"]) $(id).hidden = !me;
  $("pair").hidden = Boolean(me);
  offline = false;
  if (!me) { items.clear(); drawn.clear(); seq = 0; loaded = false; $("asks").replaceChildren(); $("asks").hidden = true; drawBanner(); return; }
  drawBanner();
  try {
    if (first) { take(await first); loaded = true; }
  } catch { /* poll asks again */ }
  poll();
  bell();
}

// iOS lays the keyboard over the page: the page is made as high as what is left.
function fit() {
  document.body.style.height = `${window.visualViewport.height}px`;
  window.scrollTo(0, 0);
}
if (window.visualViewport) {
  window.visualViewport.addEventListener("resize", fit);
  window.visualViewport.addEventListener("scroll", fit);
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  clearNotices();
  if (me) poll(); else start();
  // iOS keeps the page for days without loading it: ask for a new version here.
  navigator.serviceWorker?.getRegistration().then((r) => r?.update()).catch(() => {});
});

// Whether starting again would lose something the owner has begun.
function begun() {
  return Boolean($("text").value || $("code").value || newChat || busy.size || document.querySelector(".held"));
}

if (document.documentElement.dataset.version !== VERSION && sessionStorage.getItem("mixed") !== VERSION) {
  sessionStorage.setItem("mixed", VERSION); // once: it must not go round in circles
  location.reload();
}
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js");
  // A new version has taken over: start again with it. If not now, the next open has it.
  const before = navigator.serviceWorker.controller;
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (before && !begun()) location.reload();
  });
}
clearNotices();
start();
