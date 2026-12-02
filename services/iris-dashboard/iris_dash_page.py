"""The page: one HTML document with inline CSS and script (no CDN, no npm, no external file),
and the server-side rendering of the Stats charts."""

from iris_dash_charts import CSS as CHART_CSS
from iris_dash_charts import bars_chart, time_chart

BASE_CSS = """
:root{color-scheme:light;--surface:#ffffff;--page:#f6f6f6;--text:#191919;--text-2:#666666;--grid:#e4e4e4;
--hover:rgba(0,0,0,.05);--line:#d9d9d9;--series-1:#257de0;--series-2:#f47230;--series-3:#00b894;--series-4:#f2a600;
--ok:#008a17;--bad:#c62828;--warn:#9a6700;--idle:#666666;--accent:#257de0}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){color-scheme:dark;--surface:#191919;--page:#101010;
--text:#efefef;--text-2:#9c9c9c;--grid:#333333;--hover:rgba(255,255,255,.07);--line:#3a3a3a;--series-1:#338ced;
--series-2:#e76624;--series-3:#00a888;--series-4:#d28e05;--ok:#0aac23;--bad:#ef6a6a;--warn:#d9a020;--idle:#9c9c9c;--accent:#338ced}}
:root[data-theme="dark"]{color-scheme:dark;--surface:#191919;--page:#101010;--text:#efefef;--text-2:#9c9c9c;--grid:#333333;
--hover:rgba(255,255,255,.07);--line:#3a3a3a;--series-1:#338ced;--series-2:#e76624;--series-3:#00a888;--series-4:#d28e05;
--ok:#0aac23;--bad:#ef6a6a;--warn:#d9a020;--idle:#9c9c9c;--accent:#338ced}
*{box-sizing:border-box}html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--page);color:var(--text);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
header{position:sticky;top:0;z-index:2;background:var(--surface);border-bottom:1px solid var(--line);padding:8px 16px 0}
header h1{font-size:18px;margin:0 0 6px;display:flex;justify-content:space-between;align-items:baseline}
header h1 small{font-size:12px;font-weight:400;color:var(--text-2)}
nav{display:flex;gap:4px;overflow-x:auto}
nav button{flex:1 0 auto;background:none;border:0;border-bottom:3px solid transparent;color:var(--text-2);font:inherit;
padding:8px 12px;min-height:44px;cursor:pointer}
nav button[aria-selected="true"]{color:var(--text);border-bottom-color:var(--accent);font-weight:600}
main{padding:16px;max-width:960px;margin:0 auto}
section[hidden]{display:none}
h2{font-size:15px;margin:22px 0 8px;color:var(--text-2);text-transform:uppercase;letter-spacing:.04em}
h2:first-child{margin-top:0}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:12px 14px;min-width:0}
.card h3{margin:0 0 6px;font-size:13px;color:var(--text-2);font-weight:600}
.big{font-size:20px;font-weight:600;overflow-wrap:anywhere}.sub{color:var(--text-2);font-size:13px;overflow-wrap:anywhere}
.units{list-style:none;margin:0;padding:0;background:var(--surface);border:1px solid var(--line);border-radius:10px}
.units li{display:flex;align-items:center;gap:10px;padding:9px 14px;border-bottom:1px solid var(--line);min-width:0}
.units li:last-child{border-bottom:0}.units .name{flex:1;min-width:0;overflow-wrap:anywhere}
.units .meta{color:var(--text-2);font-size:13px;white-space:nowrap}
.badge{display:inline-flex;align-items:center;gap:4px;font-size:13px;font-weight:600;white-space:nowrap}
.badge.ok{color:var(--ok)}.badge.bad{color:var(--bad)}.badge.warn{color:var(--warn)}.badge.idle{color:var(--idle)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:10px;margin:0 0 16px}
.tile{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:10px 12px}
.tile b{display:block;font-size:22px}.tile span{font-size:12px;color:var(--text-2)}
.bar-row,.row{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:6px 0}
button.act,select,input[type=text],input[type=range]{font:inherit;color:var(--text)}
button.act{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:8px 14px;min-height:44px;cursor:pointer}
button.act:hover{border-color:var(--accent)}button.act:disabled{opacity:.5;cursor:default}
button.act.danger{border-color:var(--bad)}
select,input[type=text]{background:var(--surface);border:1px solid var(--line);border-radius:8px;padding:8px 10px;min-height:44px}
input[type=range]{flex:1;min-width:140px;min-height:44px}
.log{list-style:none;margin:8px 0 0;padding:0;background:var(--surface);border:1px solid var(--line);border-radius:10px;font:12.5px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace}
.log li{padding:6px 10px;border-bottom:1px solid var(--line);overflow-wrap:anywhere}.log li:last-child{border-bottom:0}
.log time{color:var(--text-2);margin-right:8px}.log button{font:inherit;margin-left:8px;background:none;border:1px solid var(--line);
border-radius:6px;color:var(--accent);cursor:pointer;padding:2px 8px}
.note{color:var(--text-2);font-size:13px}.result{margin-top:10px;padding:10px 12px;border-radius:8px;border:1px solid var(--line);background:var(--surface)}
.result.ok{border-color:var(--ok)}.result.bad{border-color:var(--bad)}
code{font:13px ui-monospace,SFMono-Regular,Menlo,monospace;background:var(--hover);padding:1px 5px;border-radius:4px;overflow-wrap:anywhere}
@media (max-width:480px){.units .meta{display:none}}
"""

SCRIPT = r"""
(function () {
  'use strict';
  var base = location.pathname.endsWith('/') ? location.pathname : location.pathname + '/';
  var tabs = ['overview', 'stats', 'logs', 'controls'];
  var timers = {};

  function el(tag, props) {
    var node = document.createElement(tag);
    Object.keys(props || {}).forEach(function (k) {
      if (k === 'class') node.className = props[k];
      else if (k.slice(0, 2) === 'on') node.addEventListener(k.slice(2), props[k]);
      else node.setAttribute(k, props[k]);
    });
    function add(c) {
      if (Array.isArray(c)) { c.forEach(add); return; }
      if (c === null || c === undefined || c === false) return;
      node.appendChild(typeof c === 'string' || typeof c === 'number' ? document.createTextNode(String(c)) : c);
    }
    for (var i = 2; i < arguments.length; i++) add(arguments[i]);
    return node;
  }
  function $(id) { return document.getElementById(id); }
  function fill(id) { var n = $(id); n.textContent = ''; for (var i = 1; i < arguments.length; i++) if (arguments[i]) n.appendChild(arguments[i]); return n; }

  function api(path, body) {
    var opts = body === undefined ? { credentials: 'same-origin' } : {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
    };
    return fetch(base + path, opts).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) { j._status = r.status; return j; });
    });
  }
  function span(s) {
    s = Math.max(0, Math.floor(s));
    if (s < 90) return s + ' s';
    if (s < 5400) return Math.round(s / 60) + ' min';
    if (s < 172800) return Math.round(s / 3600) + ' h';
    return Math.round(s / 86400) + ' d';
  }
  function ago(epoch) { return epoch ? span(Date.now() / 1000 - epoch) : ''; }
  function until(epoch) { return epoch ? span(epoch - Date.now() / 1000) : ''; }
  var ICON = { ok: '✓', bad: '✕', warn: '!', idle: '–' };

  // ---- overview
  function unitRow(u) {
    var meta = u.kind === 'timer' ? (u.next ? 'next in ' + until(u.next) : '') :
      (u.since && u.state === 'ok' ? 'up ' + ago(u.since) : '');
    if (u.restarts) meta += (meta ? ', ' : '') + u.restarts + ' restarts';
    return el('li', {}, el('span', { class: 'name' }, u.name),
      el('span', { class: 'meta' }, meta),
      el('span', { class: 'badge ' + u.state }, ICON[u.state] + ' ' + u.label));
  }
  function card(title, big, sub) {
    return el('div', { class: 'card' }, el('h3', {}, title), el('div', { class: 'big' }, big), sub ? el('div', { class: 'sub' }, sub) : null);
  }
  function renderOverview(d) {
    var u = d.units || {};
    fill('units', (u.items || []).length ? el('ul', { class: 'units' }, (u.items || []).map(unitRow)) :
      el('p', { class: 'note' }, u.available === false ? 'systemctl unavailable: ' + (u.error || '') : 'no units found'));
    var p = d.presence || {};
    var pf = p.fields || {};
    var pc = !p.installed ? card('Presence', 'not installed', 'needs the presence feature') :
      p.error ? card('Presence', 'unreadable', p.error) :
        card('Presence', pf.state || 'no state yet', ['reason', 'since', 'checked', 'last_voice', 'last_seen_lan'].filter(function (k) { return pf[k] !== undefined; })
          .map(function (k) { return k.replace(/_/g, ' ') + ': ' + (typeof pf[k] === 'number' && pf[k] > 1e9 ? ago(pf[k]) + ' ago' : pf[k]); }).join(' · '));
    var l = d.lamp || {};
    var lc = l.available ? card('Lamp', l.link || 'unknown', l.state) : card('Lamp', 'unavailable', l.error);
    var n = d.now_playing || {};
    var nc = !n.available ? card('Now playing', 'unavailable') :
      card('Now playing', n.title || 'nothing loaded', [n.artist, n.status, n.volume !== null && n.volume !== undefined ? 'volume ' + Math.round(n.volume) : null].filter(Boolean).join(' · '));
    var m = d.mic || {};
    var mc = !m.available ? card('Microphone', 'unknown') :
      card('Microphone', m.state === 'silent' ? '✕ silent' : '✓ hearing sound', m.since ? (m.state === 'silent' ? 'silent since ' : 'last silence ended ') + ago(m.since) + ' ago' : 'no silence in 24 h');
    var c = d.corpus || {};
    var cc = card('Speech corpus', c.clips_today + ' clips today', (c.seconds_today || 0) + ' s kept · ' + (c.paused ? 'PAUSED' : 'collecting'));
    fill('cards', pc, lc, nc, mc, card('Speech model', d.model || 'unknown', 'from the running listener'), cc);
    $('stamp').textContent = 'updated ' + new Date(d.generated * 1000).toLocaleTimeString();
  }
  function loadOverview() {
    return api('api/overview').then(function (d) {
      if (d._status === 200) renderOverview(d); else $('stamp').textContent = 'error ' + d._status;
    }).catch(function () { $('stamp').textContent = 'offline'; });
  }

  // ---- stats
  function renderStats(d) {
    var t = d.tiles || [];
    fill('tiles');
    t.forEach(function (x) { $('tiles').appendChild(el('div', { class: 'tile' }, el('b', {}, String(x[1])), el('span', {}, x[0]))); });
    var out = $('charts');
    out.innerHTML = d.charts.join('');
  }
  function loadStats() {
    var w = $('window').value;
    $('statnote').textContent = 'loading…';
    return api('api/stats?window=' + encodeURIComponent(w)).then(function (d) {
      if (d._status === 200) { renderStats(d); $('statnote').textContent = 'counts only, cached for 60 s'; }
      else $('statnote').textContent = 'error ' + d._status;
    });
  }

  // ---- logs
  var lines = [];
  function renderLogs() {
    var f = $('filter').value.toLowerCase();
    var unit = $('unit').value;
    var items = lines.filter(function (x) { return !f || x.text.toLowerCase().indexOf(f) >= 0; });
    fill('loglist', el('ul', { class: 'log' }, items.map(function (x) {
      var textNode = el('span', {}, x.text);
      var li = el('li', {}, el('time', {}, x.ts), textNode);
      if (x.masked) {
        var b = el('button', { type: 'button', 'aria-label': 'reveal this line' }, 'reveal');
        b.addEventListener('click', function () {
          b.disabled = true;
          api('api/logs/reveal', { unit: unit, cursor: x.cursor }).then(function (r) {
            if (r._status === 200) { textNode.textContent = r.text; b.remove(); } else { b.textContent = 'failed'; }
          });
        });
        li.appendChild(b);
      }
      return li;
    })));
    $('lognote').textContent = items.length + ' of ' + lines.length + ' lines, newest first; speech is hidden until revealed';
  }
  function loadLogs() {
    var unit = $('unit').value;
    $('lognote').textContent = 'loading…';
    return api('api/logs?unit=' + encodeURIComponent(unit)).then(function (d) {
      if (d._status === 200) { lines = d.lines; renderLogs(); } else { lines = []; $('lognote').textContent = 'error ' + d._status; }
    });
  }

  // ---- controls
  function send(action, args, label) {
    var box = $('result');
    box.className = 'result'; box.textContent = label + '…';
    return api('api/control', { action: action, args: args || {} }).then(function (r) {
      var ok = r._status === 200 && r.ok;
      box.className = 'result ' + (ok ? 'ok' : 'bad');
      box.textContent = (ok ? '✓ ' : '✕ ') + label + ': ' + (r.detail || r.error || ('HTTP ' + r._status));
      loadActions();
      if (action.indexOf('corpus') === 0) loadControls();
    });
  }
  function btn(text, action, args, cls) {
    return el('button', { type: 'button', class: 'act ' + (cls || ''), onclick: function () { send(action, args, text); } }, text);
  }
  function range(label, action, key, min, max, start) {
    var out = el('span', { class: 'sub' }, String(start));
    var input = el('input', { type: 'range', min: min, max: max, value: start, 'aria-label': label });
    input.addEventListener('input', function () { out.textContent = input.value; });
    var args = function () { var a = {}; a[key] = Number(input.value); return a; };
    return el('div', { class: 'row' }, el('span', {}, label), input, out, el('button', { type: 'button', class: 'act', onclick: function () { send(action, args(), label + ' ' + input.value); } }, 'Set'));
  }
  function renderControls(o) {
    var kids = [];
    var lamp = o.lamp || {};
    kids.push(el('h2', {}, 'Lamp'));
    if (!lamp.available) kids.push(el('p', { class: 'note' }, 'iris-lamp is not installed.'));
    else {
      kids.push(el('div', { class: 'row' }, btn('On', 'lamp.on'), btn('Off', 'lamp.off'), btn('Music mode', 'lamp.music')));
      kids.push(el('div', { class: 'row' }, el('span', { class: 'note' }, 'Look'), (lamp.looks || []).map(function (n) { return btn(n, 'lamp.preset', { name: n }); })));
      kids.push(el('div', { class: 'row' }, el('span', { class: 'note' }, 'Party'), (lamp.party || []).map(function (n) { return btn(n === 'off' ? 'party off' : n, 'lamp.party', { name: n }); })));
      kids.push(range('Brightness', 'lamp.brightness', 'value', 0, 100, 60));
      kids.push(el('div', { class: 'row' }, btn('Brighter', 'lamp.brightness', { value: 'up' }), btn('Dimmer', 'lamp.brightness', { value: 'down' }),
        btn('Restart lamp service', 'lamp.restart', {}, 'danger')));
    }
    kids.push(el('h2', {}, 'Music'));
    if (!(o.music || {}).available) kids.push(el('p', { class: 'note' }, 'soloist is not installed.'));
    else {
      kids.push(el('div', { class: 'row' }, btn('Play', 'music.play'), btn('Pause', 'music.pause'), btn('Previous', 'music.prev'), btn('Next', 'music.next')));
      kids.push(range('Volume', 'music.volume', 'value', 0, 100, 50));
    }
    var pr = o.presence || {};
    if (pr.installed) {
      kids.push(el('h2', {}, 'Presence'));
      kids.push(el('div', { class: 'row' }, (pr.modes || []).map(function (m) { return btn(m, 'presence.set', { mode: m }); })));
    }
    kids.push(el('h2', {}, 'Speech corpus'));
    var paused = (o.corpus || {}).paused;
    kids.push(el('p', { class: 'note' }, paused ? 'Paused: nothing is being kept.' : 'Collecting.'));
    kids.push(el('div', { class: 'row' }, paused ? btn('Resume collecting', 'corpus.resume') : btn('Pause collecting', 'corpus.pause')));
    kids.push(el('h2', {}, 'Restart from a shell'));
    kids.push(el('p', { class: 'note' }, 'These are not buttons on purpose: a restart cuts the voice loop. Run it yourself:'));
    (o.restart_hints || []).forEach(function (h) { kids.push(el('p', {}, el('code', {}, h.command))); });
    fill('controlbody'); kids.flat(2).forEach(function (k) { if (k) $('controlbody').appendChild(k); });
  }
  function loadControls() {
    return api('api/controls').then(function (d) { if (d._status === 200) { renderControls(d.options); renderActions(d.actions); } });
  }
  function renderActions(items) {
    fill('actions', el('ul', { class: 'log' }, (items || []).map(function (a) {
      return el('li', {}, el('time', {}, new Date(a.ts * 1000).toLocaleTimeString()), (a.ok ? '✓ ' : '✕ ') + a.action + ': ' + a.detail);
    })));
  }
  function loadActions() { return api('api/controls').then(function (d) { if (d._status === 200) renderActions(d.actions); }); }

  // ---- tabs
  function show(name) {
    if (tabs.indexOf(name) < 0) name = 'overview';
    tabs.forEach(function (t) {
      $('tab-' + t).setAttribute('aria-selected', t === name ? 'true' : 'false');
      $('view-' + t).hidden = t !== name;
    });
    Object.keys(timers).forEach(function (k) { clearInterval(timers[k]); delete timers[k]; });
    if (name === 'overview') { loadOverview(); timers.o = setInterval(function () { if (!document.hidden) loadOverview(); }, 10000); }
    if (name === 'stats') { loadStats(); timers.s = setInterval(function () { if (!document.hidden) loadStats(); }, 60000); }
    if (name === 'logs') loadLogs();
    if (name === 'controls') loadControls();
    if (location.hash !== '#' + name) history.replaceState(null, '', '#' + name);
  }
  tabs.forEach(function (t) { $('tab-' + t).addEventListener('click', function () { show(t); }); });
  $('window').addEventListener('change', loadStats);
  $('unit').addEventListener('change', loadLogs);
  $('filter').addEventListener('input', renderLogs);
  $('refresh-logs').addEventListener('click', loadLogs);
  show(location.hash.slice(1) || 'overview');
})();
"""

HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Iris dashboard</title>
<style>__CSS__</style>
</head>
<body>
<header>
<h1>Iris <small id="stamp"></small></h1>
<nav role="tablist" aria-label="Pages">
<button role="tab" id="tab-overview" aria-selected="true" type="button">Overview</button>
<button role="tab" id="tab-stats" aria-selected="false" type="button">Stats</button>
<button role="tab" id="tab-logs" aria-selected="false" type="button">Logs</button>
<button role="tab" id="tab-controls" aria-selected="false" type="button">Controls</button>
</nav>
</header>
<main>
<section id="view-overview">
<h2>Now</h2><div class="cards" id="cards"></div>
<h2>Units</h2><div id="units"><p class="note">loading…</p></div>
</section>
<section id="view-stats" hidden>
<div class="row"><label for="window">Window</label>
<select id="window"><option value="24h">Last 24 hours</option><option value="7d">Last 7 days</option></select>
<span class="note" id="statnote"></span></div>
<div class="tiles" id="tiles"></div>
<div id="charts"></div>
</section>
<section id="view-logs" hidden>
<div class="row"><select id="unit" aria-label="Unit">__UNITS__</select>
<input type="text" id="filter" placeholder="filter" aria-label="Filter lines" autocomplete="off">
<button class="act" id="refresh-logs" type="button">Refresh</button></div>
<p class="note" id="lognote"></p><div id="loglist"></div>
</section>
<section id="view-controls" hidden>
<div id="controlbody"></div>
<div id="result" class="result" role="status" aria-live="polite">Pick a control. Results show here.</div>
<h2>Recent actions</h2><div id="actions"></div>
</section>
</main>
<script nonce="__NONCE__">__SCRIPT__</script>
</body>
</html>
"""


def render_page(nonce, units):
    """The document, with the CSP nonce and the unit choices filled in."""
    options = "".join(f'<option value="{u}">{u}</option>' for u in units)
    return (
        HTML.replace("__CSS__", BASE_CSS + CHART_CSS)
        .replace("__SCRIPT__", SCRIPT)
        .replace("__UNITS__", options)
        .replace("__NONCE__", nonce)
    )


def _tiles(s):
    hermes, fast, lamp = s["hermes"], s["fast"], s["lamp"]
    return [
        ["Hermes runs", hermes["runs"]],
        ["Hermes run failures", hermes["failed"]],
        ["ASR retries", s["asr_retries"]],
        ["Fast tier keepalive failures", fast["keepalive_failures"]],
        ["Fast tier breaker trips", fast["breaker_trips"]],
        ["Mic silent episodes", s["mic_silent"]],
        ["Lamp commands (this dashboard)", lamp["commands_from_dashboard"]],
        ["Lamp reconnects", lamp["connects"]],
        ["Lamp connect failures", lamp["connect_failures"]],
        ["Corpus clips", s["corpus"]["total"]],
    ]


def _count_charts(s, xlabel):
    labels, titles = s["labels"], s["titles"]
    return [
        time_chart("Wakes", labels, titles, list(s["wakes"].items()), "wakes", xlabel),
        time_chart(
            "Sessions answered, by path",
            labels,
            titles,
            list(s["sessions_by_path"].items()),
            "sessions",
            xlabel,
        ),
        time_chart(
            "Sessions dropped",
            labels,
            titles,
            [
                ("background", s["dropped"]["background"]),
                ("heard", s["dropped"]["heard"]),
            ],
            "sessions",
            xlabel,
        ),
    ]


def _detail_charts(s, xlabel):
    labels, titles, lat = s["labels"], s["titles"], s["latency"]
    series = [("failures", s["fast"]["keepalive_failure_series"])]
    return [
        bars_chart(
            "First-audio latency by path (P50 and P95)",
            [(p, [lat[p]["p50"], lat[p]["p95"]]) for p in lat],
            ("p50", "p95"),
            "seconds to first audio",
            decimals=2,
            unit=" s",
        ),
        bars_chart(
            "Local intents",
            [(name, [count]) for name, count in s["local_intents"][:12]],
            ("count",),
            "times run locally",
        ),
        time_chart(
            "Fast tier keepalive failures",
            labels,
            titles,
            series,
            "failures",
            xlabel,
            kind="line",
        ),
        time_chart(
            "Speech corpus clips kept",
            labels,
            titles,
            [("clips", s["corpus"]["clips"])],
            "clips",
            xlabel,
        ),
    ]


def render_stats(s):
    """{"tiles": [[label, value]], "charts": [html]} from iris_dash_stats.compute output."""
    xlabel = "hour of day" if s["window"] == "24h" else "day"
    return {
        "window": s["window"],
        "tiles": _tiles(s),
        "charts": _count_charts(s, xlabel) + _detail_charts(s, xlabel),
    }
