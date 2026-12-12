/* Coordinator & App Broker - Host-AI panel SDK.
 *
 * Add one line to any web app:
 *   <script src="http://127.0.0.1:8700/sdk/broker-host-ai.js" data-app="my-app" defer></script>
 * (in the cloud: <script src="/svc/broker/sdk/broker-host-ai.js" ...>)
 *
 * It adds a collapsible panel on the right edge of the page with the live service map, the bus feed and a
 * command line, and connects the page to the broker's pub/sub bus. Apps can use it from code:
 *   BrokerHostAI.publish('my-app.saved', {id: 1})
 *   BrokerHostAI.subscribe('factory.*', (msg) => console.log(msg))
 *   BrokerHostAI.command('status').then((r) => console.log(r.text))
 * Optional attributes: data-app (name shown on the bus), data-token (broker token in the cloud),
 * data-collapsed="false" (start open), data-panel="false" (bus only, no panel).
 */
(function () {
  'use strict';
  if (window.BrokerHostAI) return;

  var script = document.currentScript || (function () {
    var all = document.getElementsByTagName('script');
    for (var i = all.length - 1; i >= 0; i--) if (/\/sdk\/(broker|nexus)-host-ai\.js/.test(all[i].src)) return all[i];
    return null;
  })();
  var src = script && script.src ? script.src : 'http://127.0.0.1:8700/sdk/broker-host-ai.js';
  var BASE = src.replace(/\/sdk\/[^/]+$/, '');
  var APP = (script && script.getAttribute('data-app')) || document.title || location.host;
  var TOKEN = (script && script.getAttribute('data-token')) || localStorage.getItem('broker_token') || '';
  var SHOW_PANEL = !script || script.getAttribute('data-panel') !== 'false';
  var STORE_KEY = 'broker_host_ai_open';
  var startOpen = localStorage.getItem(STORE_KEY) === '1' || (script && script.getAttribute('data-collapsed') === 'false');

  var handlers = []; // [pattern, fn]
  var outbox = [];
  var ws = null;
  var connected = false;
  var retry = 1000;
  var feed = [];

  function matches(p, t) {
    if (p === '*' || p === t) return true;
    if (p.slice(-2) === '.*') { var b = p.slice(0, -2); return t === b || t.indexOf(b + '.') === 0; }
    return false;
  }
  function headers() {
    var h = { 'Content-Type': 'application/json' };
    if (TOKEN) h.Authorization = 'Bearer ' + TOKEN;
    return h;
  }
  function wsUrl() {
    var u = BASE.replace(/^http/, 'ws') + '/bus';
    return TOKEN ? u + '?token=' + encodeURIComponent(TOKEN) : u;
  }
  function send(o) {
    if (connected && ws) ws.send(JSON.stringify(o)); else outbox.push(o);
  }

  function connect() {
    try { ws = new WebSocket(wsUrl()); } catch (e) { schedule(); return; }
    ws.onopen = function () {
      connected = true; retry = 1000;
      ws.send(JSON.stringify({ op: 'hello', role: 'ui', app: APP }));
      ws.send(JSON.stringify({ op: 'sub', topics: ['*'] }));
      while (outbox.length) ws.send(JSON.stringify(outbox.shift()));
      render();
    };
    ws.onmessage = function (ev) {
      var m; try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.op !== 'msg') return;
      feed.push(m); if (feed.length > 60) feed.shift();
      handlers.forEach(function (h) { if (matches(h[0], m.topic)) { try { h[1](m); } catch (e) { console.error(e); } } });
      if (/^broker\.service\./.test(m.topic)) refresh();
      renderFeed();
    };
    ws.onclose = function () { connected = false; render(); schedule(); };
    ws.onerror = function () { try { ws.close(); } catch (e) { /* closed */ } };
  }
  function schedule() { setTimeout(connect, retry); retry = Math.min(retry * 2, 30000); }

  var api = {
    base: BASE,
    app: APP,
    publish: function (topic, data) { send({ op: 'pub', topic: topic, data: data === undefined ? null : data, origin: APP }); },
    subscribe: function (pattern, fn) {
      var h = [pattern, fn]; handlers.push(h);
      return function () { handlers = handlers.filter(function (x) { return x !== h; }); };
    },
    command: function (text) {
      return fetch(BASE + '/api/v1/command', { method: 'POST', headers: headers(), body: JSON.stringify({ text: text }) })
        .then(function (r) { return r.json(); });
    },
    route: function (slug) { return fetch(BASE + '/api/v1/route/' + slug).then(function (r) { return r.json(); }); },
    topology: function () { return fetch(BASE + '/api/v1/topology').then(function (r) { return r.json(); }); },
    setToken: function (t) { TOKEN = t; localStorage.setItem('broker_token', t); if (ws) ws.close(); },
    get connected() { return connected; }
  };
  window.BrokerHostAI = api;
  window.NexusHostAI = api;

  // ── panel ────────────────────────────────────────────────────────────────
  var root, els = {}, services = [], open = startOpen;
  var CSS = [
    ':host{all:initial}',
    '.wrap{position:fixed;top:0;right:0;height:100vh;z-index:2147483000;display:flex;font:12px/1.4 ui-sans-serif,system-ui,"Segoe UI",sans-serif;color:#e7eaf0;pointer-events:none}',
    '.tab{pointer-events:auto;align-self:center;writing-mode:vertical-rl;transform:rotate(180deg);background:#151a24;border:1px solid #2a3242;border-right:0;border-radius:0 8px 8px 0;padding:12px 6px;cursor:pointer;letter-spacing:.08em;font-weight:600;display:flex;gap:6px;align-items:center;user-select:none}',
    '.dot{width:8px;height:8px;border-radius:50%;background:#6b7280;display:inline-block;flex:none}',
    '.on{background:#34d399}.off{background:#f87171}.idle{background:#3a4252}',
    '.panel{pointer-events:auto;width:320px;height:100%;background:#0f131b;border-left:1px solid #2a3242;display:flex;flex-direction:column;box-shadow:-8px 0 24px rgba(0,0,0,.35)}',
    '.hd{padding:10px 12px;border-bottom:1px solid #2a3242;display:flex;align-items:center;gap:8px}',
    '.hd b{font-size:13px;flex:1}',
    '.x{background:none;border:0;color:#9aa3b2;font-size:16px;cursor:pointer}',
    '.sec{padding:8px 12px;border-bottom:1px solid #1d2330}',
    '.sec h4{margin:0 0 6px;font-size:11px;text-transform:uppercase;letter-spacing:.08em;color:#9aa3b2}',
    '.svc{display:flex;align-items:center;gap:6px;padding:2px 0;white-space:nowrap;overflow:hidden}',
    '.svc a{color:#e7eaf0;text-decoration:none;overflow:hidden;text-overflow:ellipsis}.svc a:hover{text-decoration:underline}',
    '.svc .p{color:#6b7280;font-family:ui-monospace,Consolas,monospace;width:38px;flex:none}',
    '.list{max-height:34vh;overflow:auto}',
    '.feed{flex:1;overflow:auto;font-family:ui-monospace,Consolas,monospace;font-size:11px;padding:8px 12px}',
    '.feed div{padding:1px 0;border-bottom:1px dotted #1d2330;word-break:break-all}.feed .t{color:#7dd3fc}',
    '.cmd{display:flex;gap:6px;padding:8px 12px;border-top:1px solid #2a3242}',
    '.cmd input{flex:1;background:#151a24;border:1px solid #2a3242;border-radius:6px;color:#e7eaf0;padding:6px 8px;font:inherit}',
    '.cmd button{background:#2563eb;border:0;border-radius:6px;color:#fff;padding:6px 10px;cursor:pointer;font:inherit}',
    'pre{margin:0;white-space:pre-wrap;font-family:ui-monospace,Consolas,monospace;font-size:11px;color:#cbd5e1;max-height:22vh;overflow:auto}',
    '@media (max-width:520px){.panel{width:100vw}}'
  ].join('');

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }

  function build() {
    var host = document.createElement('div');
    host.id = 'broker-host-ai';
    document.body.appendChild(host);
    root = host.attachShadow({ mode: 'open' });
    var style = el('style'); style.textContent = CSS; root.appendChild(style);
    var wrap = el('div', 'wrap'); root.appendChild(wrap);
    els.tab = el('div', 'tab'); els.tabDot = el('span', 'dot'); els.tab.appendChild(els.tabDot); els.tab.appendChild(el('span', '', 'BROKER'));
    els.tab.title = 'Coordinator & App Broker';
    els.tab.onclick = function () { setOpen(true); };
    els.panel = el('div', 'panel');
    var hd = el('div', 'hd'); els.hdDot = el('span', 'dot'); hd.appendChild(els.hdDot); hd.appendChild(el('b', '', 'Coordinator & App Broker'));
    var x = el('button', 'x', '×'); x.title = 'Collapse'; x.onclick = function () { setOpen(false); }; hd.appendChild(x);
    els.panel.appendChild(hd);
    var s1 = el('div', 'sec'); s1.appendChild(el('h4', '', 'Services')); els.summary = el('div', '', 'loading…'); s1.appendChild(els.summary);
    els.list = el('div', 'list'); s1.appendChild(els.list); els.panel.appendChild(s1);
    var s2 = el('div', 'sec'); s2.appendChild(el('h4', '', 'Answer')); els.out = el('pre', '', 'Type "help" below.'); s2.appendChild(els.out); els.panel.appendChild(s2);
    var s3 = el('div', 'sec'); s3.style.borderBottom = '0'; s3.appendChild(el('h4', '', 'Bus')); els.panel.appendChild(s3);
    els.feed = el('div', 'feed'); els.panel.appendChild(els.feed);
    var cmd = el('form', 'cmd'); els.input = el('input'); els.input.placeholder = 'status · route factory · publish topic {…}';
    var go = el('button', '', 'Run'); go.type = 'submit'; cmd.appendChild(els.input); cmd.appendChild(go);
    cmd.onsubmit = function (e) {
      e.preventDefault(); var t = els.input.value.trim(); if (!t) return;
      if (/^token\s+/.test(t)) { api.setToken(t.replace(/^token\s+/, '')); els.out.textContent = 'token saved'; els.input.value = ''; return; }
      els.out.textContent = '…';
      api.command(t).then(function (r) { els.out.textContent = r.text || r.detail || JSON.stringify(r); })
        .catch(function (err) { els.out.textContent = 'broker not reachable: ' + err.message; });
      els.input.value = '';
    };
    els.panel.appendChild(cmd);
    wrap.appendChild(els.tab); wrap.appendChild(els.panel);
    setOpen(open);
  }

  function setOpen(v) {
    open = v; localStorage.setItem(STORE_KEY, v ? '1' : '0');
    if (!els.panel) return;
    els.panel.style.display = v ? 'flex' : 'none';
    els.tab.style.display = v ? 'none' : 'flex';
    if (v) refresh();
  }

  function render() {
    if (!els.tabDot) return;
    var c = 'dot ' + (connected ? 'on' : 'off');
    els.tabDot.className = c; els.hdDot.className = c;
  }

  function cloudMode() { return !/^https?:\/\/(127\.0\.0\.1|localhost)(:|\/|$)/.test(BASE); }

  function renderServices() {
    if (!els.list) return;
    var up = services.filter(function (s) { return s.status === 'up'; }).length;
    els.summary.textContent = up + ' of ' + services.length + ' running';
    els.list.textContent = '';
    services.forEach(function (s) {
      var row = el('div', 'svc');
      row.appendChild(el('span', 'dot ' + (s.status === 'up' ? 'on' : s.status === 'down' ? 'off' : 'idle')));
      row.appendChild(el('span', 'p', ':' + s.port));
      var a = el('a', '', s.name); a.href = (cloudMode() && s.cloud_url) ? s.cloud_url : s.local_url; a.target = '_blank'; a.rel = 'noopener';
      a.title = s.slug + ' · ' + s.cloud_path + (s.note ? ' · ' + s.note : '');
      row.appendChild(a);
      els.list.appendChild(row);
    });
  }

  function renderFeed() {
    if (!els.feed || !open) return;
    els.feed.textContent = '';
    feed.slice().reverse().forEach(function (m) {
      var d = el('div'); var t = el('span', 't', m.topic); d.appendChild(t);
      d.appendChild(document.createTextNode(' ' + (m.origin || '') + ' ' + JSON.stringify(m.data).slice(0, 120)));
      els.feed.appendChild(d);
    });
  }

  var lastRefresh = 0;
  function refresh() {
    if (!open || Date.now() - lastRefresh < 500) return;
    lastRefresh = Date.now();
    api.topology().then(function (t) { services = t.services || []; renderServices(); })
      .catch(function () { if (els.summary) els.summary.textContent = 'broker not reachable at ' + BASE; });
    renderFeed();
  }

  connect();
  if (SHOW_PANEL) {
    if (document.body) build(); else document.addEventListener('DOMContentLoaded', build);
    setInterval(refresh, 5000);
  }
})();
