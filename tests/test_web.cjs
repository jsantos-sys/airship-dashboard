/* No npm packages: exercise the real client with a small DOM/transport harness. */
'use strict';
const assert = require('node:assert/strict');
const { test } = require('node:test');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const root = path.resolve(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'web/index.html'), 'utf8');
const source = fs.readFileSync(path.join(root, 'web/app.js'), 'utf8');
const fixturePath = process.env.AIRSHIP_UI_CONTRACT_FIXTURE;
assert.ok(fixturePath, 'Generate fixtures with tests/web_contract_fixture.py and set AIRSHIP_UI_CONTRACT_FIXTURE');
const fixtures = JSON.parse(fs.readFileSync(fixturePath, 'utf8'));
const clone = value => JSON.parse(JSON.stringify(value));

class Element {
  constructor() {
    this.textContent = ''; this.innerHTML = ''; this.hidden = false; this.disabled = false;
    this.dataset = {}; this.attributes = new Map(); this.listeners = new Map(); this.children = [];
    const classes = new Set();
    this.classList = { add: key => classes.add(key), remove: key => classes.delete(key),
      contains: key => classes.has(key), toggle: (key, value) => value ? classes.add(key) : classes.delete(key) };
    this.style = { setProperty(name, value) { this[name] = String(value); } };
    this.strong = { textContent: '' };
    this.context = new Proxy({ calls: [], measureText: () => ({ width: 10 }) }, {
      get(target, key) { if (!(key in target)) target[key] = (...args) => target.calls.push([key, ...args]); return target[key]; },
    });
  }
  setAttribute(key, value) { this.attributes.set(key, String(value)); }
  getAttribute(key) { return this.attributes.get(key) ?? null; }
  removeAttribute(key) { this.attributes.delete(key); }
  querySelector(selector) { return selector === 'strong' ? this.strong : null; }
  querySelectorAll() { return []; }
  closest() { return this.parentElement; }
  addEventListener(key, handler) { this.listeners.set(key, handler); }
  getBoundingClientRect() { return { width: 460, height: 180 }; }
  getContext() { return this.context; }
  appendChild(child) { this.children.push(child); }
  matches() { return false; }
}

function harness(sample = fixtures.waiting) {
  const nodes = new Map([...html.matchAll(/id="([^"]+)"/g)].map(match => [match[1], new Element()]));
  for (const node of nodes.values()) node.parentElement = new Element();
  const timeline = new Element();
  const links = ['/api/export/csv', '/api/export/json', '/api/report/pdf'].map(href => {
    const node = new Element(); node.setAttribute('href', href); return node;
  });
  const document = { body: new Element(), documentElement: new Element(),
    getElementById: id => nodes.get(id) || null,
    querySelector: selector => selector.startsWith('#') ? nodes.get(selector.slice(1)) || null : selector === '.timeline-control' ? timeline : null,
    querySelectorAll: selector => selector === '.export-card' ? links : [],
    createElement: () => new Element(), createElementNS: () => new Element(), addEventListener() {} };
  const timers = new Map(); let timerID = 0; let now = 0;
  const setTimer = (callback, delay, interval = false) => { const id = ++timerID; timers.set(id, { callback, delay, interval }); return id; };
  const requests = []; const sockets = []; const frames = [];
  class WebSocket {
    static OPEN = 1;
    constructor(url) { this.url = url; this.readyState = 0; this.listeners = new Map(); this.sent = []; sockets.push(this); }
    addEventListener(key, callback) { this.listeners.set(key, callback); }
    emit(key, value) { if (key === 'open') this.readyState = 1; this.listeners.get(key)?.(value); }
    close() { this.readyState = 3; this.emit('close'); }
    send(data) { this.sent.push(data); }
  }
  let currentSample = sample;
  let fetchOverride = null;
  const fetch = async (url, options) => {
    requests.push(url);
    if (fetchOverride) return fetchOverride(url, options);
    const key = url.replace('/api/', '').split('?')[0];
    const value = currentSample[key];
    const status = currentSample[`${key}_status`] || (value === undefined ? 404 : 200);
    return { ok: status >= 200 && status < 300, status, statusText: String(status),
      json: async () => clone(value), text: async () => JSON.stringify(value) };
  };
  const window = { location: { protocol: 'http:', host: 'test', reload() {} }, devicePixelRatio: 1,
    setTimeout: (fn, ms) => setTimer(fn, ms), clearTimeout: id => timers.delete(id),
    setInterval: (fn, ms) => setTimer(fn, ms, true), clearInterval: id => timers.delete(id), addEventListener() {} };
  const context = vm.createContext({ document, window, WebSocket, fetch, AbortSignal,
    performance: { now: () => now }, requestAnimationFrame: fn => frames.push(fn),
    console: { warn() {}, error() {} }, localStorage: { getItem: () => null, setItem() {}, removeItem() {} }, CSS: { escape: x => x } });
  vm.runInContext(source, context);
  return { nodes, links, timeline, requests, timers, sockets, context,
    run: code => vm.runInContext(code, context),
    state: vm.runInContext('state', context),
    configure() { context.configFixture = clone(currentSample.config); vm.runInContext('configureCapabilities(configFixture)', context); },
    envelope(value) { context.envelopeFixture = clone(value); vm.runInContext('acceptLiveEnvelope(envelopeFixture)', context); },
    setSample(value) { currentSample = value; }, setFetch(value) { fetchOverride = value; },
    advance(value) { now += value; }, flush() { frames.splice(0).forEach(fn => fn()); },
  };
}

test('mode comes from capabilities; live controls and exports are unavailable', () => {
  const h = harness(); h.configure();
  assert.equal(h.state.liveMode, true);
  assert.equal(h.timeline.hidden, true);
  for (const id of ['playback-button', 'speed-select', 'playback-slider', 'loop-playback-toggle']) assert.equal(h.nodes.get(id).disabled, true);
  assert.ok(h.links.every(link => link.getAttribute('href') === null && link.getAttribute('aria-disabled') === 'true'));
  h.run('configureCapabilities({...configFixture, source: "another-source"})');
  assert.equal(h.state.liveMode, true);
  assert.match(h.nodes.get('source-label').textContent, /LIVE/);
});

test('waiting without any frame remains live and does not call playback/latest or invent history', async () => {
  const h = harness(); await h.run('initialiseData()'); h.flush();
  assert.equal(h.state.localMode, false); assert.equal(h.state.frame, null);
  assert.equal(h.state.history.length, 0);
  assert.equal(h.nodes.get('battery-percent').textContent, 'N/A%');
  assert.equal(h.nodes.get('strip-armed').textContent, 'UNKNOWN');
  assert.match(h.nodes.get('live-aircraft-status').strong.textContent, /WAITING/);
  assert.ok(!h.requests.includes('/api/playback') && !h.requests.includes('/api/latest'));
  await h.run('playbackCommand("play")');
  assert.ok(!h.requests.includes('/api/playback'));
});

test('unknown values stay N/A while real zeros remain zero', () => {
  const h = harness(); h.configure();
  for (const expression of ['null', 'undefined', 'NaN', 'Infinity', '""', 'false', '"invalid"']) assert.equal(h.run(`number(${expression})`), 'N/A');
  assert.equal(h.run('number(0)'), '0.0');
  h.envelope(fixtures.zero.envelope); h.flush();
  assert.equal(h.nodes.get('battery-percent').textContent, '0%');
  assert.equal(h.nodes.get('battery-current').textContent, '0.0 A');
  assert.equal(h.nodes.get('map-latitude').textContent, '0.000000');
  assert.equal(h.nodes.get('airspeed-value').textContent, 'N/A');
  assert.equal(h.nodes.get('estimate-home').textContent, 'N/A km');
  assert.equal(h.nodes.get('battery-gauge').classList.contains('unavailable'), false);
});

test('WebSocket open is independent of aircraft and backend/UDP status', async () => {
  const h = harness(); await h.run('initialiseData()');
  h.sockets[0].emit('open');
  assert.equal(h.nodes.get('live-websocket-status').strong.textContent, 'OPEN');
  assert.match(h.nodes.get('live-aircraft-status').strong.textContent, /WAITING/);
  assert.equal(h.nodes.get('live-backend-status').strong.textContent, 'RUNNING');
  assert.equal(h.nodes.get('live-udp-status').strong.textContent, 'LISTENING');
  h.envelope(fixtures.error.envelope);
  assert.equal(h.nodes.get('live-udp-status').strong.textContent, 'ERROR');
  assert.equal(h.nodes.get('live-aircraft-status').strong.textContent, 'UNAVAILABLE');
  assert.equal(h.nodes.get('live-websocket-status').strong.textContent, 'OPEN');
});

test('connection, degradation, heartbeat loss and unresolved alarms render explicitly', () => {
  const h = harness(); h.configure(); h.state.backendReachable = true;
  h.envelope(fixtures.connected.envelope);
  assert.match(h.nodes.get('live-aircraft-status').strong.textContent, /^CONNECTED/);
  h.envelope(fixtures.zero.envelope);
  const id = h.state.incidents[0].id;
  h.envelope(fixtures.disconnected.envelope); h.flush();
  assert.match(h.nodes.get('live-aircraft-status').strong.textContent, /HEARTBEAT EXPIRED/);
  assert.equal(h.nodes.get('battery-voltage').textContent, 'N/A V');
  assert.equal(h.nodes.get('overview-horizon-world').style.visibility, 'hidden');
  assert.equal(h.nodes.get('overview-vehicle-marker').style.visibility, 'hidden');
  assert.match(h.nodes.get('incident-table').innerHTML, /RECOVERY UNCONFIRMED/);
  assert.equal(h.state.incidents[0].id, id);
  h.envelope(fixtures.degraded.envelope);
  assert.match(h.nodes.get('live-aircraft-status').strong.textContent, /DEGRADED/);
});

test('acknowledgments and incident IDs survive subsequent live updates and loss', () => {
  const h = harness(); h.configure(); h.envelope(fixtures.zero.envelope);
  const id = h.state.incidents[0].id;
  assert.equal(h.state.incidents[0].acknowledged, false);
  h.envelope(fixtures.acknowledged.envelope);
  assert.equal(h.state.incidents[0].id, id);
  assert.equal(h.state.incidents[0].acknowledged, true);
  assert.match(h.nodes.get('incident-table').innerHTML, /disabled[^>]*>Acknowledged/);
  h.envelope(fixtures.disconnected.envelope);
  assert.equal(h.state.incidents[0].id, id);
  assert.equal(h.state.incidents[0].acknowledged, true);
  assert.equal(h.state.incidents[0].data_state, 'unknown');
});

test('duplicate updates and rolling retention keep history bounded by backend count', () => {
  const h = harness(); h.configure();
  const base = clone(fixtures.connected.envelope);
  for (let i = 0; i < 400; i++) {
    base.frame.sequence = i; base.frame.elapsed_s = i / 4;
    base.live.counters.frames_retained = 3;
    h.envelope(base); h.envelope(base);
  }
  assert.equal(h.state.history.length, 3);
  assert.deepEqual(Array.from(h.state.history, f => f.sequence), [397, 398, 399]);
  base.live.session_id = 'REBOOT'; base.frame.session_id = 'REBOOT'; base.frame.sequence = 0; base.live.counters.frames_retained = 1;
  base.live.route = { ...base.live.route, retained_count: 0, latest: null };
  h.envelope(base);
  assert.equal(h.state.history.length, 1); assert.equal(h.state.route.length, 0);
});

test('reconnection owns one ping/reconnect timer and ignores messages from obsolete sockets', () => {
  const h = harness(); h.configure(); h.run('openSocket()');
  const first = h.sockets[0]; first.emit('open');
  first.emit('message', { data: JSON.stringify(fixtures.connected.envelope) });
  first.close();
  assert.equal(h.state.frame, null);
  assert.equal([...h.timers.values()].filter(t => t.interval).length, 0);
  h.run('openSocket()'); h.sockets[1].emit('open');
  h.sockets[1].emit('message', { data: JSON.stringify(fixtures.connected.envelope) });
  first.emit('message', { data: JSON.stringify(fixtures.error.envelope) });
  assert.equal(h.state.live.state, 'connected'); assert.equal(h.state.history.length, 1);
  assert.equal([...h.timers.values()].filter(t => t.interval).length, 1);
  h.run('stopUpdates()'); assert.equal(h.timers.size, 0);
});

test('stream stall clears instruments without fabricating HEARTBEAT expiry', () => {
  const h = harness(); h.configure(); h.envelope(fixtures.connected.envelope);
  h.advance(4000); h.run('checkStreamFreshness()'); h.flush();
  assert.equal(h.state.frame, null); assert.equal(h.state.streamStatus, 'stalled');
  assert.equal(h.nodes.get('groundspeed-value').textContent, 'N/A');
  assert.match(h.nodes.get('live-aircraft-status').strong.textContent, /UNKNOWN/);
  assert.ok(h.state.history.length > 0);
});

test('API unavailable before source discovery never starts synthetic telemetry', async () => {
  const h = harness(); h.setFetch(async () => { throw new Error('offline'); });
  await h.run('initialiseData()');
  assert.equal(h.state.localMode, false); assert.equal(h.state.localFrames.length, 0);
  assert.equal(h.sockets.length, 0);
  assert.match(h.nodes.get('source-label').textContent, /UNAVAILABLE/);
  assert.equal(h.timers.size, 1);
});

test('an unavailable live refresh never falls back to demo', async () => {
  const h = harness(); await h.run('initialiseData()');
  h.setFetch(async () => { throw new Error('offline'); }); await h.run('refreshLive()');
  assert.equal(h.state.localMode, false); assert.equal(h.state.localFrames.length, 0);
  assert.equal(h.state.backendReachable, false);
  assert.equal([...h.timers.values()].filter(t => t.delay === 2000).length, 1);
});

test('delayed HTTP refresh cannot overwrite a newer WS frame or restore an old epoch', async () => {
  const h = harness(fixtures.connected); await h.run('initialiseData()');
  h.envelope(fixtures.connected.envelope);
  const pending = [];
  h.setFetch(url => new Promise(resolve => pending.push(() => {
    const key = url.replace('/api/', '').split('?')[0];
    resolve({ ok: true, status: 200, json: async () => clone(fixtures.connected[key]) });
  })));
  const refresh = h.run('refreshLive()');
  const newer = clone(fixtures.connected.envelope);
  newer.frame.sequence = 1; newer.frame.elapsed_s = 0.5; newer.live.counters.frames_retained = 2;
  h.envelope(newer);
  pending.splice(0).forEach(resolve => resolve()); await refresh;
  assert.equal(h.state.frame.sequence, 1);
  assert.deepEqual(Array.from(h.state.history, frame => frame.sequence), [0, 1]);
  const olderEpochRefresh = h.run('refreshLive()');
  newer.live.session_id = newer.frame.session_id = 'NEW-EPOCH'; newer.frame.sequence = 0;
  newer.live.route = { ...newer.live.route, retained_count: 0, latest: null };
  h.envelope(newer);
  pending.splice(0).forEach(resolve => resolve()); await olderEpochRefresh;
  assert.equal(h.state.live.session_id, 'NEW-EPOCH');
  assert.ok(h.state.history.every(frame => frame.session_id === 'NEW-EPOCH'));
  assert.equal(h.state.route.length, 0);
});

test('route keeps coordinate pairs, breaks segments, and refreshes projections at a fixed buffer length', async () => {
  const h = harness(fixtures.connected); await h.run('initialiseData()');
  h.envelope(fixtures.connected.envelope);
  assert.equal(h.run('routeProjection([{latitude:0,longitude:null}],900,520).points.length'), 0);
  assert.equal(h.run('routeProjection([{latitude:0,longitude:0}],900,520).points.length'), 1);
  assert.equal((h.run('pathFromPoints([{x:0,y:0,segment:1},{x:1,y:1,segment:2}])').match(/M /g) || []).length, 2);
  const sample = clone(fixtures.connected);
  sample.route = [{ latitude: 1, longitude: 1, altitude_m: 0, elapsed_s: 0, segment: 2 }, { latitude: 2, longitude: 2, altitude_m: 0, elapsed_s: 1, segment: 2 }];
  h.setSample(sample); await h.run('refreshLive()');
  assert.equal(h.state.route.length, 2);
  assert.equal(h.state.mapProjection.get('overview').minLat, 1);
  sample.route = [{ latitude: 3, longitude: 3, altitude_m: 0, elapsed_s: 2, segment: 2 }, { latitude: 4, longitude: 4, altitude_m: 0, elapsed_s: 3, segment: 2 }];
  await h.run('refreshLive()');
  assert.equal(h.state.mapProjection.get('overview').minLat, 3);
});

test('every WS publication can extend the route within the advertised retained window', () => {
  const h = harness(); h.configure();
  const payload = clone(fixtures.connected.envelope);
  for (let i = 0; i < 10; i++) {
    payload.frame.sequence = i;
    payload.live.route.retained_count = Math.min(i + 1, 2);
    payload.live.route.limit = 2;
    payload.live.route.latest = { latitude: i, longitude: 0, altitude_m: 0, elapsed_s: i, segment: i < 5 ? 0 : 1 };
    h.envelope(payload); h.envelope(payload);
    assert.equal(h.state.route.length, Math.min(i + 1, 2));
    assert.equal(h.state.route.at(-1).latitude, i);
  }
  assert.deepEqual(Array.from(h.state.route, point => point.elapsed_s), [8, 9]);
});

test('charts preserve gaps and clear obsolete graphics rather than drawing null as zero', () => {
  const h = harness(); h.configure();
  h.run('drawLineChart("overview-trend-chart", [{label:"Test",colour:"red",values:[1,null,0]}])');
  const calls = h.nodes.get('overview-trend-chart').context.calls;
  // Two separate data moveTo calls follow the grid; there is no connecting line.
  const lastBegin = calls.findLastIndex(call => call[0] === 'beginPath');
  assert.equal(calls.slice(lastBegin).filter(call => call[0] === 'moveTo').length, 2);
  assert.equal(calls.slice(lastBegin).filter(call => call[0] === 'lineTo').length, 0);
  h.run('drawSparkline("battery-sparkline", [1,null,0])');
  assert.equal((h.nodes.get('battery-sparkline').innerHTML.match(/M /g) || []).length, 2);
  h.run('drawSparkline("battery-sparkline", [null,null])');
  assert.equal(h.nodes.get('battery-sparkline').innerHTML, '');
});

for (const mode of ['demo', 'rosbag']) test(`${mode} keeps playback presentation, controls and export links`, async () => {
  const h = harness(fixtures[mode]); await h.run('initialiseData()'); h.flush();
  assert.equal(h.state.liveMode, false); assert.equal(h.state.localMode, false);
  assert.equal(h.timeline.hidden, false); assert.equal(h.nodes.get('playback-button').disabled, false);
  assert.ok(h.links.every(link => link.getAttribute('href') && link.getAttribute('aria-disabled') === 'false'));
  assert.match(h.nodes.get('source-label').textContent, /PLAYBACK/);
  assert.ok(h.state.playback); assert.equal(h.state.frame.source, mode);
  assert.ok(h.requests.includes('/api/playback'));
  assert.equal(h.nodes.get('live-status-bar').hidden, true);
});
