/*
 * AIRSHIP Telemetry Dashboard
 *
 * Dependency-free browser client. The UI consumes a canonical telemetry schema over
 * REST and WebSocket, so it remains independent of ROS and MAVLink message layouts.
 */

'use strict';

const COLOURS = {
  navy: '#07509B',
  sky: '#43A9E0',
  amber: '#B86A00',
  red: '#B42318',
  green: '#127A5A',
  ink: '#10283F',
  muted: '#687D90',
  grid: '#DCE7EE',
  pale: '#EDF5FB',
};

const state = {
  session: null,
  config: null,
  route: [],
  incidents: [],
  topics: [],
  frame: null,
  history: [],
  playback: null,
  socket: null,
  localMode: false,
  localFrames: [],
  localTimer: null,
  incidentFilter: 'all',
  dismissedCriticalKey: null,
  renderQueued: false,
  mapProjection: new Map(),
  liveMode: false,
  live: null,
  health: null,
  backendReachable: false,
  streamStatus: 'connecting',
  lastTelemetryAt: null,
  lastStatusAt: null,
  liveRevision: 0,
  socketGeneration: 0,
  pingTimer: null,
  reconnectTimer: null,
  refreshTimer: null,
  startupTimer: null,
  watchdogTimer: null,
  refreshing: false,
  stopped: false,
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

function setText(id, value) {
  const element = document.getElementById(id);
  if (element) element.textContent = value;
}

function numeric(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function number(value, decimals = 1, fallback = state.liveMode ? 'N/A' : '--') {
  const valueNumber = numeric(value);
  return valueNumber !== null ? valueNumber.toFixed(decimals) : fallback;
}

function integer(value, fallback = state.liveMode ? 'N/A' : '--') {
  const valueNumber = numeric(value);
  return valueNumber !== null ? Math.round(valueNumber).toLocaleString('en-GB') : fallback;
}

function clamp(value, minimum, maximum) {
  return Math.max(minimum, Math.min(maximum, value));
}

function formatTime(seconds) {
  if (numeric(seconds) === null) return state.liveMode ? 'N/A' : '--';
  const safe = Math.max(0, Number(seconds) || 0);
  const minutes = Math.floor(safe / 60);
  const remainder = safe - minutes * 60;
  return `${String(minutes).padStart(2, '0')}:${remainder.toFixed(1).padStart(4, '0')}`;
}

function formatUtc(iso) {
  if (!iso) return '--:--:-- UTC';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return '--:--:-- UTC';
  return `${date.toISOString().slice(11, 19)} UTC`;
}

function escapeHtml(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

function statusState(value) {
  const text = String(value ?? '').toUpperCase();
  if (['CRITICAL', 'EMERGENCY', 'ALERT', 'FAILED', 'ERROR'].some(token => text.includes(token))) return 'critical';
  if (['WARNING', 'WARN', 'DEGRADED', 'LOW', 'UNAVAILABLE'].some(token => text.includes(token))) return 'warning';
  if (['NOMINAL', 'NORMAL', 'CLEAR', 'OK', 'ACTIVE', 'AVAILABLE', 'CONNECTED'].some(token => text.includes(token))) return 'normal';
  return 'unknown';
}

function updatePill(id, label, visualState) {
  const pill = document.getElementById(id);
  if (!pill) return;
  pill.dataset.state = visualState;
  const strong = pill.querySelector('strong');
  if (strong) strong.textContent = label;
}

function showToast(message, severity = 'normal', timeout = 3500) {
  const region = $('#toast-region');
  if (!region) return;
  const toast = document.createElement('div');
  toast.className = `toast ${severity}`;
  toast.textContent = message;
  region.appendChild(toast);
  window.setTimeout(() => toast.remove(), timeout);
}

async function api(path, options = {}) {
  const { allow404 = false, ...fetchOptions } = options;
  const response = await fetch(path, {
    signal: AbortSignal.timeout(5000),
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...fetchOptions,
  });
  if (allow404 && response.status === 404) return null;
  if (!response.ok) {
    const detail = await response.text();
    throw new Error(`${response.status} ${response.statusText}: ${detail}`);
  }
  return response.json();
}

function configureCapabilities(config) {
  state.config = config;
  state.liveMode = config.capabilities?.live === true;
  document.body.classList.toggle('live-mode', state.liveMode);
  $('#live-status-bar').hidden = !state.liveMode;
  $('#live-metrics-panel').hidden = !state.liveMode;
  const playbackDisabled = state.liveMode || config.capabilities?.playback === false;
  ['playback-button', 'playback-slider', 'speed-select', 'loop-playback-toggle'].forEach(id => {
    const control = document.getElementById(id);
    if (control) control.disabled = playbackDisabled;
  });
  $('#playback-button').hidden = playbackDisabled;
  $('.timeline-control').hidden = playbackDisabled;
  $('#loop-playback-toggle').closest('label').hidden = playbackDisabled;
  const capabilities = { '/api/export/csv': 'csv_export', '/api/export/json': 'json_export', '/api/report/pdf': 'pdf_report' };
  $$('.export-card').forEach(link => {
    if (!link.dataset.exportHref) link.dataset.exportHref = link.getAttribute('href');
    const enabled = !state.localMode && config.capabilities?.[capabilities[link.dataset.exportHref]] !== false;
    link.setAttribute('aria-disabled', String(!enabled));
    link.tabIndex = enabled ? 0 : -1;
    if (enabled) link.setAttribute('href', link.dataset.exportHref);
    else link.removeAttribute('href');
  });
  if (state.liveMode) {
    state.playback = null;
    setText('source-label', `${String(config.source || 'TELEMETRY').toUpperCase()} LIVE`);
    setText('data-disclaimer', 'Live monitoring. Unavailable measurements are N/A. Live exports are not available.');
  }
}

function emptyFrame() {
  return { elapsed_s: null, state: {}, navigation: {}, attitude: {}, power: {}, propulsion: {}, system: {}, supervisory: {} };
}

function retainedHistory(frames, live, current = null) {
  const count = numeric(live?.counters?.frames_retained);
  if (count !== null && count <= 0) return [];
  const limit = Math.min(240, count === null ? 240 : Math.max(0, count));
  const epoch = live?.session_id;
  const known = frames.filter(frame => frame && frame.session_id === epoch
    && Number.isInteger(frame.sequence) && frame.sequence >= 0 && numeric(frame.elapsed_s) !== null);
  const lastSequence = Math.max(-1, numeric(current?.sequence) ?? -1, ...known.map(frame => frame.sequence));
  const bySequence = new Map();
  known.forEach(frame => {
    if (frame.sequence > lastSequence - limit) bySequence.set(frame.sequence, frame);
  });
  return [...bySequence.values()].sort((a, b) => a.sequence - b.sequence).slice(-limit);
}

function mergeLiveRoute(points, metadata = state.live?.route) {
  const capacity = Number.isInteger(metadata?.limit) ? clamp(metadata.limit, 1, 10000) : 10000;
  const retained = Number.isInteger(metadata?.retained_count) ? clamp(metadata.retained_count, 0, capacity) : capacity;
  if (retained === 0) return [];
  const unique = new Map();
  points.forEach(point => {
    if (!validCoordinates(point) || numeric(point.altitude_m) === null || numeric(point.elapsed_s) === null) return;
    const key = `${point.segment}:${point.elapsed_s}:${point.latitude}:${point.longitude}:${point.altitude_m}`;
    unique.set(key, point);
  });
  return [...unique.values()].sort((a, b) => a.elapsed_s - b.elapsed_s).slice(-retained);
}

function applyLiveStatus(live, receiver) {
  if (!live || typeof live.session_id !== 'string') return;
  const previousRoute = state.live?.session_id === live.session_id ? state.live.route : undefined;
  if (state.live && state.live.session_id !== live.session_id) {
    state.history = []; state.route = []; state.frame = null;
    state.mapProjection.clear(); state.dismissedCriticalKey = null;
  }
  state.live = { ...live, route: live.route || previousRoute, receiver: receiver || live.receiver };
  setText('session-id', live.session_id);
  if (!state.session) setText('session-label', 'Live telemetry session');
  setText('sample-rate', `${number(state.config?.sample_hz, 2)} Hz`);
  state.lastStatusAt = performance.now();
  // The server already bounds this collection; retain active records first.
  state.incidents = Array.isArray(live.incidents) ? live.incidents.slice(0, 10000 + (state.config?.rules?.length || 0)) : [];
  if (state.session) {
    state.session.metrics = live.metrics;
    state.session.incident_counts = live.incident_counters?.active_by_severity || {};
  }
  renderIncidents();
}

function renderLiveIndicators() {
  if (!state.liveMode) return;
  const live = state.live;
  const service = state.health?.service;
  updatePill('live-backend-status', !state.backendReachable ? 'UNAVAILABLE'
    : !service ? 'CHECKING' : service.running && service.publishing ? 'RUNNING' : 'SERVICE ERROR',
  !state.backendReachable ? 'critical' : service?.running && service?.publishing ? 'normal' : 'unknown');
  const receiver = live?.receiver;
  const recent = state.lastStatusAt !== null && performance.now() - state.lastStatusAt < 6000;
  updatePill('live-udp-status', !recent ? 'UNKNOWN' : receiver?.error ? 'ERROR'
    : receiver?.running ? 'LISTENING' : 'STOPPED',
  !recent ? 'unknown' : receiver?.error ? 'critical' : receiver?.running ? 'normal' : 'warning');
  const labels = { waiting: 'WAITING FOR HEARTBEAT', connected: 'CONNECTED · HEARTBEAT OK',
    degraded: 'DEGRADED · HEARTBEAT OK', disconnected: 'HEARTBEAT EXPIRED', error: 'UNAVAILABLE' };
  const heartbeat = live?.validity?.HEARTBEAT;
  const heartbeatOutdated = heartbeat?.status === 'fresh' && numeric(heartbeat.timeout_s) !== null
    && (live.heartbeat_age_s + (performance.now() - state.lastStatusAt) / 1000 >= heartbeat.timeout_s);
  const confirmed = recent && !heartbeatOutdated;
  const label = confirmed ? labels[live?.state] || 'WAITING FOR TELEMETRY' : 'UNKNOWN · STATUS OUTDATED';
  const severity = !confirmed ? 'unknown' : live?.state === 'connected' ? 'normal'
    : ['error', 'disconnected'].includes(live?.state) ? 'critical' : 'warning';
  updatePill('live-aircraft-status', label, severity);
  updatePill('header-link-status', label, severity);
  updatePill('live-websocket-status', String(state.streamStatus).toUpperCase(), state.streamStatus === 'open' ? 'normal' : 'warning');
  setText('live-heartbeat-age', `${number(recent && !heartbeatOutdated ? live?.heartbeat_age_s : null, 1)} s`);
  const message = !state.backendReachable ? 'Backend unavailable. No substitute data is displayed.'
    : receiver?.error || live?.error || (state.streamStatus !== 'open' ? 'Telemetry stream unavailable; instruments are N/A.'
      : live?.state === 'waiting' ? 'Waiting for the first aircraft HEARTBEAT; measurements are N/A.'
        : live?.state === 'disconnected' ? 'HEARTBEAT expired. Measurements invalidated; historical data remains retained.'
          : live?.state === 'degraded' ? 'HEARTBEAT received; some measurements are unavailable or expired.' : 'Passive live monitoring.');
  setText('live-status-detail', message);
  setText('live-retained-count', integer(live?.counters?.frames_retained));
  setText('live-published-count', integer(live?.counters?.frames_published));
  setText('live-received-count', integer(live?.counters?.messages_received));
  const metrics = live?.metrics;
  const labelsByMetric = { altitude_msl_m: 'Altitude MSL (m)', groundspeed_mps: 'Groundspeed (m/s)',
    airspeed_mps: 'Airspeed (m/s)', battery_voltage_v: 'Battery voltage (V)', battery_current_a: 'Battery current (A)',
    battery_remaining_pct: 'Battery remaining (%)', esc_temperature_c: 'ESC temperature (°C)',
    max_vibration_mps2: 'Vibration (m/s²)', cross_track_error_m: '|Cross-track error| (m)', communication_drop_pct: 'Packet drop (%)' };
  const table = $('#live-metric-table');
  if (table) table.innerHTML = Object.entries(labelsByMetric).map(([key, labelText]) => {
    const values = metrics?.statistics?.[key];
    return `<tr><th scope="row">${labelText}</th><td>${number(values?.min)}</td><td>${number(values?.mean)}</td><td>${number(values?.max)}</td><td>${integer(metrics?.valid_counts?.[key])}</td></tr>`;
  }).join('');
  setText('live-window-range', `${formatTime(metrics?.start_elapsed_s)} – ${formatTime(metrics?.end_elapsed_s)}`);
}

function renderLiveFrame() {
  updateFrame(state.frame);
  renderLiveIndicators();
}

function acceptLiveEnvelope(payload) {
  if (!payload.live) return;
  state.liveRevision += 1;
  state.lastTelemetryAt = performance.now();
  state.streamStatus = 'open';
  applyLiveStatus(payload.live, payload.live.receiver);
  const frame = payload.frame;
  state.frame = frame && frame.session_id === state.live?.session_id && Number.isInteger(frame.sequence) ? frame : null;
  state.history = retainedHistory([...state.history, ...(state.frame ? [state.frame] : [])], state.live, state.frame);
  const route = payload.live.route;
  if (route) {
    const latest = route.latest ? [{ ...route.latest, clientRevision: state.liveRevision }] : [];
    state.route = mergeLiveRoute([...state.route, ...latest], route);
    state.mapProjection.clear();
  }
  renderLiveFrame();
}

async function refreshLive() {
  if (state.stopped || !state.liveMode || state.refreshing) return;
  window.clearTimeout(state.refreshTimer); state.refreshTimer = null;
  state.refreshing = true;
  const revision = state.liveRevision;
  const generation = state.socketGeneration;
  try {
    const [health, summary, history, route] = await Promise.all([
      api('/api/health'), api('/api/session'), api('/api/history?limit=240'), api('/api/route?limit=10000'),
    ]);
    if (state.stopped) return;
    state.backendReachable = true;
    state.health = health;
    // A response started before a WS update/reconnect must not roll it back.
    if (generation === state.socketGeneration && health.mavlink?.session_id === summary.session_id) {
      if (revision === state.liveRevision) {
        applySessionSummary(summary);
        applyLiveStatus(health.mavlink, health.receiver);
        if (['waiting', 'disconnected', 'error'].includes(state.live?.state)) state.frame = null;
      }
      // Heal missed WS publications without overwriting newer WS observations.
      if (summary.session_id === state.live?.session_id) {
        state.history = retainedHistory(revision === state.liveRevision ? [...state.history, ...history]
          : [...history, ...state.history], state.live, state.frame);
        if (revision === state.liveRevision) state.live.route = {
          limit: state.live.route?.limit || 10000, retained_count: route.length, latest: route.at(-1) || null,
        };
        state.route = mergeLiveRoute([...route, ...state.route.filter(point => point.clientRevision > revision)], state.live.route);
      }
      state.mapProjection.clear();
      renderLiveFrame();
    }
  } catch (error) {
    state.backendReachable = false;
    console.warn('Live status refresh failed', error);
  } finally {
    state.refreshing = false;
    renderLiveIndicators();
    if (!state.stopped) state.refreshTimer = window.setTimeout(refreshLive, 2000);
  }
}

function checkStreamFreshness() {
  if (!state.liveMode) return;
  const timeout = Math.max(2000, 3000 / (numeric(state.config?.sample_hz) || 4));
  if (state.lastTelemetryAt !== null && performance.now() - state.lastTelemetryAt >= timeout) {
    state.frame = null;
    if (state.streamStatus === 'open') state.streamStatus = 'stalled';
    renderLiveFrame();
  } else renderLiveIndicators();
}

function stopUpdates() {
  state.stopped = true;
  state.socketGeneration += 1;
  ['pingTimer', 'watchdogTimer', 'localTimer'].forEach(key => { window.clearInterval(state[key]); state[key] = null; });
  ['reconnectTimer', 'refreshTimer', 'startupTimer'].forEach(key => { window.clearTimeout(state[key]); state[key] = null; });
  state.socket?.close();
  state.socket = null;
}

function buildCompassTicks() {
  const group = $('#compass-ticks');
  if (!group || group.childElementCount) return;
  for (let angle = 0; angle < 360; angle += 10) {
    const radians = (angle - 90) * Math.PI / 180;
    const major = angle % 30 === 0;
    const r1 = major ? 66 : 70;
    const r2 = 75;
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    line.setAttribute('x1', 90 + Math.cos(radians) * r1);
    line.setAttribute('y1', 90 + Math.sin(radians) * r1);
    line.setAttribute('x2', 90 + Math.cos(radians) * r2);
    line.setAttribute('y2', 90 + Math.sin(radians) * r2);
    line.setAttribute('opacity', major ? '1' : '0.55');
    group.appendChild(line);
  }
}

function buildMapGrid(groupId, width, height) {
  const group = document.getElementById(groupId);
  if (!group || group.childElementCount) return;
  for (let index = 1; index < 10; index += 1) {
    const vertical = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    vertical.setAttribute('x1', width * index / 10);
    vertical.setAttribute('y1', 0);
    vertical.setAttribute('x2', width * index / 10);
    vertical.setAttribute('y2', height);
    if (index === 5) vertical.setAttribute('class', 'major');
    group.appendChild(vertical);

    const horizontal = document.createElementNS('http://www.w3.org/2000/svg', 'line');
    horizontal.setAttribute('x1', 0);
    horizontal.setAttribute('y1', height * index / 10);
    horizontal.setAttribute('x2', width);
    horizontal.setAttribute('y2', height * index / 10);
    if (index === 5) horizontal.setAttribute('class', 'major');
    group.appendChild(horizontal);
  }
}

function routeProjection(route, width, height, margin = 55) {
  route = route.filter(validCoordinates);
  if (!route.length) return { points: [], project: () => null };
  const lats = route.map(point => point.latitude);
  const lons = route.map(point => point.longitude);
  const minLat = Math.min(...lats);
  const maxLat = Math.max(...lats);
  const minLon = Math.min(...lons);
  const maxLon = Math.max(...lons);
  const latitudeCentre = (minLat + maxLat) / 2;
  const longitudeCentre = (minLon + maxLon) / 2;
  const cosLat = Math.max(1e-6, Math.cos(latitudeCentre * Math.PI / 180));
  // Local metric projection, using the same approximation as the 3D view.
  // A 20 m minimum FULL span in each axis keeps centimetre jitter small.
  // One common scale preserves metres equally on both horizontal axes.
  const metresPerLatitudeDegree = 111320;
  const metresPerLongitudeDegree = metresPerLatitudeDegree * cosLat;
  const rangeXM = Math.max(20, (maxLon - minLon) * metresPerLongitudeDegree);
  const rangeYM = Math.max(20, (maxLat - minLat) * metresPerLatitudeDegree);
  const pixelsPerMetre = Math.min((width - margin * 2) / rangeXM, (height - margin * 2) / rangeYM);
  const project = point => validCoordinates(point) ? ({
    x: width / 2 + (point.longitude - longitudeCentre) * metresPerLongitudeDegree * pixelsPerMetre,
    y: height / 2 - (point.latitude - latitudeCentre) * metresPerLatitudeDegree * pixelsPerMetre,
    altitude: numeric(point.altitude_m), elapsed: numeric(point.elapsed_s), segment: point.segment,
  }) : null;
  return { points: route.map(project), project, minLat, maxLat, minLon, maxLon,
    rangeXM, rangeYM, pixelsPerMetre };
}

function updateMapScale(prefix, projection, width) {
  const indicator = document.getElementById(`${prefix}-map-scale`);
  if (!indicator) return;
  const available = numeric(projection.pixelsPerMetre) !== null && projection.pixelsPerMetre > 0;
  indicator.style.visibility = available ? 'visible' : 'hidden';
  if (!available) { setText(`${prefix}-scale-label`, 'N/A'); return; }
  // Pick a readable 1/2/5 distance fitting at most 120 SVG units. The bar is
  // inside the map's viewBox, so it scales with the route when resized.
  const maximumMetres = 120 / projection.pixelsPerMetre;
  const magnitude = 10 ** Math.floor(Math.log10(maximumMetres));
  const metres = ([5, 2, 1].find(value => value * magnitude <= maximumMetres) ?? 1) * magnitude;
  const barWidth = metres * projection.pixelsPerMetre;
  indicator.setAttribute('transform', `translate(${width - 24} 48)`);
  indicator.setAttribute('aria-label', `Map scale: ${metres} metres`);
  document.getElementById(`${prefix}-scale-bar`)?.setAttribute('d', `M ${-barWidth} -4 V 4 M ${-barWidth} 0 H 0 M 0 -4 V 4`);
  setText(`${prefix}-scale-label`, `${number(metres, metres < 1 ? Math.ceil(-Math.log10(metres)) : 0)} m`);
}

function validCoordinates(point) {
  return point && numeric(point.latitude) !== null && numeric(point.longitude) !== null
    && Math.abs(point.latitude) <= 90 && Math.abs(point.longitude) <= 180;
}

function pathFromPoints(points) {
  let previous = null;
  return points.map(point => {
    if (!point) { previous = null; return ''; }
    const move = !previous || previous.segment !== point.segment;
    previous = point;
    return `${move ? 'M' : 'L'} ${point.x.toFixed(2)} ${point.y.toFixed(2)}`;
  }).join(' ');
}

function updateRouteMaps(frame) {
  const currentIndex = state.liveMode ? state.route.length - 1
    : clamp(Number(frame?.sequence) || 0, 0, state.route.length - 1);
  const configurations = [
    { prefix: 'overview', width: 900, height: 520 },
    { prefix: 'navigation', width: 1000, height: 620 },
  ];

  configurations.forEach(({ prefix, width, height }) => {
    let projection = state.mapProjection.get(prefix);
    if (!projection || projection.routeLength !== state.route.length) {
      projection = { ...routeProjection(state.route, width, height), routeLength: state.route.length };
      state.mapProjection.set(prefix, projection);
      const fullPath = document.getElementById(`${prefix}-route-path`);
      if (fullPath) fullPath.setAttribute('d', pathFromPoints(projection.points));
      const home = document.getElementById(`${prefix}-home-marker`);
      if (home) {
        home.style.visibility = !state.liveMode && projection.points.length ? '' : 'hidden';
        if (projection.points[0]) home.setAttribute('transform', `translate(${projection.points[0].x} ${projection.points[0].y})`);
      }
    }
    updateMapScale(prefix, projection, width);
    const completed = projection.points.slice(0, currentIndex + 1);
    const completedPath = document.getElementById(`${prefix}-route-complete`);
    if (completedPath) completedPath.setAttribute('d', pathFromPoints(completed));
    const vehicle = document.getElementById(`${prefix}-vehicle-marker`);
    const heading = numeric(frame?.navigation?.heading_deg);
    const vehiclePoint = state.liveMode ? projection.project(frame?.navigation)
      : projection.points[currentIndex] || projection.points.at(-1);
    if (vehicle) vehicle.style.visibility = vehiclePoint && heading !== null ? '' : 'hidden';
    if (vehicle && vehiclePoint && heading !== null) {
      vehicle.setAttribute('transform', `translate(${vehiclePoint.x} ${vehiclePoint.y}) rotate(${heading})`);
    }
    const target = document.getElementById(`${prefix}-target-marker`);
    if (target) target.style.visibility = !state.liveMode && projection.points.length ? '' : 'hidden';
    const targetPoint = projection.points[Math.min(projection.points.length - 1, currentIndex + Math.max(20, Math.floor(projection.points.length * 0.08)))];
    if (target && targetPoint) target.setAttribute('transform', `translate(${targetPoint.x} ${targetPoint.y})`);
  });
}

function resizeCanvas(canvas) {
  const ratio = Math.max(1, window.devicePixelRatio || 1);
  const rect = canvas.getBoundingClientRect();
  const width = Math.max(1, Math.round(rect.width * ratio));
  const height = Math.max(1, Math.round(rect.height * ratio));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const context = canvas.getContext('2d');
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  return { context, width: rect.width, height: rect.height, ratio };
}

function drawLineChart(canvasId, series, options = {}) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  const { context: ctx, width, height } = resizeCanvas(canvas);
  ctx.clearRect(0, 0, width, height);
  const padding = { left: 42, right: 18, top: 12, bottom: 27 };
  const plotWidth = Math.max(10, width - padding.left - padding.right);
  const plotHeight = Math.max(10, height - padding.top - padding.bottom);

  ctx.fillStyle = '#FBFDFE';
  ctx.fillRect(0, 0, width, height);
  ctx.strokeStyle = COLOURS.grid;
  ctx.lineWidth = 1;
  for (let index = 0; index <= 4; index += 1) {
    const y = padding.top + plotHeight * index / 4;
    ctx.beginPath(); ctx.moveTo(padding.left, y); ctx.lineTo(width - padding.right, y); ctx.stroke();
  }
  for (let index = 0; index <= 6; index += 1) {
    const x = padding.left + plotWidth * index / 6;
    ctx.beginPath(); ctx.moveTo(x, padding.top); ctx.lineTo(x, height - padding.bottom); ctx.stroke();
  }

  const activeSeries = series.map(item => ({
    ...item,
    values: item.values.map(numeric),
  })).filter(item => item.values.some(value => value !== null));
  if (!activeSeries.length) {
    ctx.fillStyle = COLOURS.muted; ctx.font = '11px Segoe UI'; ctx.textAlign = 'center';
    ctx.fillText('No telemetry history available', width / 2, height / 2);
    return;
  }

  activeSeries.forEach((item, seriesIndex) => {
    const known = item.values.filter(value => value !== null);
    const min = options.zeroBaseline ? Math.min(0, ...known) : Math.min(...known);
    const max = Math.max(...known);
    const span = Math.max(1e-6, max - min);
    ctx.strokeStyle = item.colour;
    ctx.lineWidth = seriesIndex === 0 ? 2.3 : 1.8;
    ctx.lineJoin = 'round'; ctx.lineCap = 'round';
    ctx.beginPath();
    let drawing = false;
    const firstTime = numeric(state.history[0]?.elapsed_s);
    const lastTime = numeric(state.history.at(-1)?.elapsed_s);
    item.values.forEach((value, index) => {
      if (value === null) { drawing = false; return; }
      const elapsed = numeric(state.history[index]?.elapsed_s);
      const fraction = firstTime !== null && lastTime !== null && elapsed !== null && lastTime > firstTime
        ? (elapsed - firstTime) / (lastTime - firstTime) : index / Math.max(1, item.values.length - 1);
      const x = padding.left + plotWidth * fraction;
      const y = padding.top + plotHeight - (value - min) / span * plotHeight;
      if (!drawing) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      drawing = true;
    });
    ctx.stroke();
    const last = item.values.at(-1);
    ctx.fillStyle = item.colour;
    ctx.font = '700 9px Segoe UI';
    ctx.textAlign = 'right';
    ctx.fillText(`${item.label} ${number(last, item.decimals ?? 1)}`, width - padding.right, 10 + seriesIndex * 12);
  });

  ctx.fillStyle = COLOURS.muted;
  ctx.font = '9px Segoe UI';
  ctx.textAlign = 'left';
  const start = state.history[0]?.elapsed_s ?? 0;
  const end = state.history.at(-1)?.elapsed_s ?? 0;
  ctx.fillText(`${formatTime(start)}`, padding.left, height - 8);
  ctx.textAlign = 'right';
  ctx.fillText(`${formatTime(end)}`, width - padding.right, height - 8);
}

function drawSparkline(svgId, values) {
  const svg = document.getElementById(svgId);
  if (!svg) return;
  svg.innerHTML = '';
  if (values.length < 2) return;
  const width = 460; const height = 80; const pad = 4;
  const known = values.map(numeric).filter(value => value !== null);
  if (known.length < 2) return;
  const min = Math.min(...known); const max = Math.max(...known); const span = Math.max(1e-6, max - min);
  const points = values.map((value, index) => numeric(value) === null ? null : ({
    x: pad + (width - pad * 2) * index / (values.length - 1),
    y: pad + (height - pad * 2) * (1 - (value - min) / span),
  }));
  const path = pathFromPoints(points);
  const fill = points.every(Boolean) ? `<path class="spark-fill" d="${path} L ${points.at(-1).x} ${height} L ${points[0].x} ${height} Z"></path>` : '';
  svg.innerHTML = `${fill}<path class="spark-line" d="${path}"></path>`;
}

function drawTrajectory3D(frame) {
  const canvas = $('#trajectory-3d');
  if (!canvas) return;
  const { context: ctx, width, height } = resizeCanvas(canvas);
  ctx.clearRect(0, 0, width, height);
  ctx.fillStyle = '#F8FBFD'; ctx.fillRect(0, 0, width, height);

  const route = state.route.filter(point => validCoordinates(point) && numeric(point.altitude_m) !== null);
  if (!route.length) {
    ctx.fillStyle = COLOURS.muted; ctx.textAlign = 'center';
    ctx.fillText('No valid position / altitude available', width / 2, height / 2);
    return;
  }
  const lat0 = Number(route[0].latitude);
  const lon0 = Number(route[0].longitude);
  const cosLat = Math.cos(lat0 * Math.PI / 180);
  const local = route.map(point => ({
    x: (Number(point.longitude) - lon0) * 111320 * cosLat,
    y: (Number(point.latitude) - lat0) * 111320,
    z: point.altitude_m, segment: point.segment,
  }));
  const maxX = Math.max(1, ...local.map(p => Math.abs(p.x)));
  const maxY = Math.max(1, ...local.map(p => Math.abs(p.y)));
  const maxZ = Math.max(1, ...local.map(p => p.z));
  const scale = Math.min(width / (maxX * 2.9), height / (maxY * 1.6 + maxZ * 2.2));
  const originX = width * 0.47;
  const originY = height * 0.82;
  const project = point => ({
    x: originX + (point.x - point.y * 0.72) * scale,
    y: originY - (point.y * 0.38 + point.x * 0.08 + point.z * 2.1) * scale,
  });

  ctx.strokeStyle = COLOURS.grid; ctx.lineWidth = 1;
  for (let index = -4; index <= 4; index += 1) {
    const a = project({ x: index * maxX / 4, y: -maxY, z: 0 });
    const b = project({ x: index * maxX / 4, y: maxY, z: 0 });
    ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke();
    const c = project({ x: -maxX, y: index * maxY / 4, z: 0 });
    const d = project({ x: maxX, y: index * maxY / 4, z: 0 });
    ctx.beginPath(); ctx.moveTo(c.x, c.y); ctx.lineTo(d.x, d.y); ctx.stroke();
  }

  const currentIndex = state.liveMode ? local.length - 1 : clamp(Number(frame?.sequence) || 0, 0, local.length - 1);
  const drawPath = (points, colour, widthValue, alpha = 1) => {
    if (points.length < 2) return;
    ctx.globalAlpha = alpha; ctx.strokeStyle = colour; ctx.lineWidth = widthValue; ctx.lineJoin = 'round'; ctx.lineCap = 'round';
    ctx.beginPath();
    points.forEach((point, index) => {
      const p = project(point);
      if (index === 0 || points[index - 1].segment !== point.segment) ctx.moveTo(p.x, p.y); else ctx.lineTo(p.x, p.y);
    });
    ctx.stroke(); ctx.globalAlpha = 1;
  };
  drawPath(local, '#A9BAC6', 2, 0.45);
  drawPath(local.slice(0, currentIndex + 1), COLOURS.navy, 3.2, 1);
  const nav = frame?.navigation;
  if (state.liveMode && (!validCoordinates(nav) || numeric(nav.altitude_msl_m) === null)) return;
  const point = project(state.liveMode ? {
    x: (nav.longitude - lon0) * 111320 * cosLat,
    y: (nav.latitude - lat0) * 111320, z: nav.altitude_msl_m,
  } : local[currentIndex]);
  ctx.fillStyle = COLOURS.sky; ctx.strokeStyle = '#fff'; ctx.lineWidth = 3;
  ctx.beginPath(); ctx.arc(point.x, point.y, 7, 0, Math.PI * 2); ctx.fill(); ctx.stroke();
}

function updateHorizon(worldId, roll, pitch) {
  const world = document.getElementById(worldId);
  if (!world) return;
  const known = numeric(roll) !== null && numeric(pitch) !== null;
  world.style.visibility = known ? '' : 'hidden';
  if (world.parentElement) world.parentElement.dataset.available = String(known);
  if (!known) return;
  const safeRoll = roll;
  const safePitch = clamp(pitch, -30, 30);
  world.style.transform = `rotate(${-safeRoll}deg) translateY(${safePitch * 1.15}px)`;
}

function activeIncidents(elapsed) {
  if (state.liveMode) return state.incidents.filter(incident => incident.ended_s === null);
  return state.incidents.filter(incident => {
    const start = Number(incident.started_s) || 0;
    const end = incident.ended_s == null ? Infinity : Number(incident.ended_s);
    return elapsed >= start && elapsed <= end;
  });
}

function updateHeader(frame) {
  const faults = frame.supervisory?.active_faults || [];
  const active = activeIncidents(frame.elapsed_s);
  const critical = active.find(item => item.severity === 'critical') || (frame.supervisory?.emergency_alert ? { title: frame.supervisory.emergency_alert } : null);
  const warning = active.find(item => item.severity === 'warning') || faults[0];

  if (!state.liveMode) updatePill('header-link-status', frame.state?.connected ? 'CONNECTED' : 'OFFLINE', frame.state?.connected ? 'normal' : 'critical');
  const safeReturn = frame.power?.safe_return_available;
  updatePill('header-safe-return', safeReturn === true ? 'AVAILABLE' : safeReturn === false ? 'UNAVAILABLE' : 'UNKNOWN', safeReturn === true ? 'normal' : safeReturn === false ? 'warning' : 'unknown');
  updatePill('header-alert-status', critical ? 'CRITICAL' : warning ? 'ATTENTION' : state.liveMode ? 'NO CONFIRMED ALARMS' : 'NOMINAL', critical ? 'critical' : warning ? 'warning' : state.liveMode ? 'unknown' : 'normal');

  const banner = $('#critical-banner');
  const criticalKey = critical ? (state.liveMode ? critical.id : `${critical.title}-${Math.floor(frame.elapsed_s)}`) : null;
  if (critical && state.dismissedCriticalKey !== criticalKey) {
    banner.hidden = false;
    setText('critical-banner-title', critical.title || 'Critical telemetry condition');
    setText('critical-banner-detail', critical.data_state === 'unknown'
      ? 'Telemetry unknown: this incident remains unresolved; recovery is not confirmed.'
      : 'Review the active incident, associated subsystem and recovery margin.');
    banner.dataset.key = criticalKey;
  } else if (!critical) {
    banner.hidden = true;
    state.dismissedCriticalKey = null;
  }
}

function updateOverview(frame) {
  const nav = frame.navigation || {};
  const attitude = frame.attitude || {};
  const power = frame.power || {};
  const supervisory = frame.supervisory || {};

  setText('strip-mode', frame.state?.mode || 'UNKNOWN');
  setText('strip-armed', frame.state?.armed === true ? 'ARMED' : frame.state?.armed === false ? 'DISARMED' : 'UNKNOWN');
  setText('strip-gps', nav.fix_label || 'UNKNOWN');
  setText('strip-satellites', integer(nav.satellites));
  setText('strip-mission', supervisory.mission_status || 'UNKNOWN');
  setText('strip-data-age', `${number(frame.system?.data_age_ms, 0)} ms`);

  setText('map-latitude', number(nav.latitude, 6));
  setText('map-longitude', number(nav.longitude, 6));
  setText('map-distance-home', `${number(nav.distance_home_m, 0)} m`);
  setText('heading-value', `${number(nav.heading_deg, 0)} deg`);
  setText('airspeed-value', number(nav.airspeed_mps, 1));
  setText('groundspeed-value', number(nav.groundspeed_mps, 1));
  setText('altitude-value', number(nav.relative_altitude_m, 1));
  setText('climb-value', number(nav.climb_rate_mps, 1));
  const compass = $('#compass-arrow');
  if (compass) {
    compass.style.visibility = numeric(nav.heading_deg) === null ? 'hidden' : '';
    if (numeric(nav.heading_deg) !== null) compass.style.transform = `rotate(${nav.heading_deg}deg)`;
  }

  const remaining = numeric(power.battery_remaining_pct) === null ? null : clamp(power.battery_remaining_pct, 0, 100);
  const gauge = $('#battery-gauge');
  if (gauge) {
    gauge.classList.toggle('unavailable', remaining === null);
    gauge.style.setProperty('--value', remaining === null ? 0 : remaining);
  }
  setText('battery-percent', `${number(remaining, 0)}%`);
  setText('battery-voltage', `${number(power.battery_voltage_v, 2)} V`);
  setText('battery-current', `${number(power.battery_current_a, 1)} A`);
  setText('battery-power', `${number(power.battery_power_w, 0)} W`);
  setText('battery-endurance', `${number(power.estimated_endurance_min, 0)} min`);

  setText('roll-value', `${number(attitude.roll_deg, 1)} deg`);
  setText('pitch-value', `${number(attitude.pitch_deg, 1)} deg`);
  setText('yaw-value', `${number(attitude.yaw_deg, 1)} deg`);
  setText('vibration-value', `${number(attitude.max_vibration_mps2, 1)} m/s2`);
  updateHorizon('overview-horizon-world', attitude.roll_deg, attitude.pitch_deg);

  drawSparkline('battery-sparkline', state.history.map(item => item.power?.battery_remaining_pct));
  renderActiveConditions(frame);
}

function updateNavigation(frame) {
  const nav = frame.navigation || {};
  setText('nav-waypoint-distance', `${number(nav.waypoint_distance_m, 0)} m`);
  setText('nav-cross-track', `${number(nav.cross_track_error_m, 1)} m`);
  setText('nav-altitude-error', `${number(nav.altitude_error_m, 1)} m`);
  setText('wind-speed', `${number(nav.wind_speed_mps, 1)} m/s`);
  setText('wind-direction', `${number(nav.wind_direction_deg, 0)} deg`);
  const windArrow = $('#wind-arrow');
  if (windArrow) {
    windArrow.style.visibility = numeric(nav.wind_direction_deg) === null ? 'hidden' : '';
    if (numeric(nav.wind_direction_deg) !== null) windArrow.style.transform = `rotate(${nav.wind_direction_deg}deg)`;
  }
  drawTrajectory3D(frame);
}

function renderEsc(frame) {
  const container = $('#esc-grid');
  if (!container) return;
  const esc = frame.propulsion?.esc || [];
  if (!esc.length) {
    container.innerHTML = '<div class="condition-empty">ESC telemetry not available</div>';
    return;
  }
  const maximumRpm = Math.max(1, ...esc.map(item => numeric(item.rpm)).filter(value => value !== null));
  container.innerHTML = esc.map(item => {
    const status = item.status || 'unknown';
    return `<div class="esc-card ${escapeHtml(status)}">
      <div class="esc-card-header"><strong>ESC ${integer(item.index)}</strong><span class="esc-status">${escapeHtml(status)}</span></div>
      <div class="esc-rpm"><span>Rotational speed</span><strong>${integer(item.rpm)} RPM</strong><div class="esc-rpm-bar"><i style="visibility:${numeric(item.rpm) === null ? 'hidden' : 'visible'};width:${numeric(item.rpm) === null ? 0 : clamp(item.rpm / maximumRpm * 100, 0, 100)}%"></i></div></div>
      <div class="esc-metrics">
        <div><span>Current</span><strong>${number(item.current_a, 1)} A</strong></div>
        <div><span>Voltage</span><strong>${number(item.voltage_v, 1)} V</strong></div>
        <div><span>Temp</span><strong>${number(item.temperature_c, 1)} C</strong></div>
      </div>
    </div>`;
  }).join('');
}

function updateEnergy(frame) {
  const power = frame.power || {};
  const propulsion = frame.propulsion || {};
  setText('energy-consumed', `${number(power.energy_consumed_wh, 1)} Wh`);
  setText('return-margin', `${number(power.return_energy_margin_pct, 0)}%`);
  setText('maximum-esc-temp', `${number(propulsion.maximum_temperature_c, 1)} deg C`);
  setText('estimate-endurance', number(power.estimated_endurance_min, 0));
  setText('estimate-range', `${number(power.estimated_range_km, 1)} km`);
  const distanceHome = numeric(frame.navigation?.distance_home_m);
  setText('estimate-home', `${number(distanceHome === null ? null : distanceHome / 1000, 2)} km`);
  setText('estimate-safe-return', power.safe_return_available === true ? 'AVAILABLE' : power.safe_return_available === false ? 'UNAVAILABLE' : 'UNKNOWN');
  setText('estimate-battery-temp', `${number(power.battery_temperature_c, 1)} deg C`);
  setText('rpm-spread-badge', `RPM spread ${number(propulsion.rpm_spread_pct, 1)}%`);
  renderEsc(frame);
}

function updateDynamics(frame) {
  const attitude = frame.attitude || {};
  setText('dynamics-roll', `${number(attitude.roll_deg, 1)} deg`);
  setText('dynamics-pitch', `${number(attitude.pitch_deg, 1)} deg`);
  setText('dynamics-yaw', `${number(attitude.yaw_deg, 1)} deg`);
  updateHorizon('dynamics-horizon-world', attitude.roll_deg, attitude.pitch_deg);
  const angular = attitude.angular_velocity_dps || [];
  const acceleration = attitude.linear_acceleration_mps2 || [];
  ['x', 'y', 'z'].forEach((axis, index) => {
    setText(`angular-${axis}`, `${number(angular[index], 2)} deg/s`);
    setText(`accel-${axis}`, `${number(acceleration[index], 2)} m/s2`);
  });
}

function renderSensorGrid(frame) {
  const container = $('#sensor-grid');
  if (!container) return;
  if (state.liveMode) {
    const system = frame.system || {};
    const masks = [system.sensors_present_mask, system.sensors_enabled_mask, system.sensors_health_mask];
    const sensors = [['Gyroscope', 1], ['Accelerometer', 2], ['Magnetometer', 4], ['Barometer', 8]].map(([name, mask]) => {
      const status = !masks.every(value => numeric(value) !== null) ? 'N/A'
        : !(masks[0] & mask) ? 'NOT REPORTED' : !(masks[1] & mask) ? 'DISABLED' : masks[2] & mask ? 'READY' : 'CHECK';
      return [name, status];
    });
    const fix = numeric(frame.navigation?.fix_type);
    sensors.unshift(['GNSS', fix === null ? 'N/A' : fix >= 3 ? 'READY' : 'CHECK']);
    sensors.push(['Autopilot', frame.state?.connected === true ? 'REPORTING' : 'N/A']);
    container.innerHTML = sensors.map(([name, status]) => `<div class="sensor-item ${status === 'READY' || status === 'REPORTING' ? '' : status === 'CHECK' ? 'warning' : 'unknown'}"><i></i><strong>${name}</strong><span>${status}</span></div>`).join('');
    return;
  }
  const fixOk = Number(frame.navigation?.fix_type) >= 3;
  const diagnostics = frame.system || {};
  const sensors = [
    ['GNSS', fixOk],
    ['Gyroscope', true],
    ['Accelerometer', true],
    ['Magnetometer', true],
    ['Barometer', true],
    ['Autopilot', Number(diagnostics.diagnostic_error || 0) === 0],
  ];
  container.innerHTML = sensors.map(([name, ok]) => `<div class="sensor-item ${ok ? '' : 'warning'}"><i></i><strong>${name}</strong><span>${ok ? 'READY' : 'CHECK'}</span></div>`).join('');
}

function renderFaultRegister(frame) {
  const container = $('#fault-register');
  if (!container) return;
  const faults = frame.supervisory?.active_faults || [];
  if (!faults.length) {
    container.innerHTML = state.liveMode ? '<div class="condition-unavailable">Supervisory fault telemetry is not provided by this MAVLink source.</div>'
      : '<div class="fault-clear">No active supervisory faults</div>';
    return;
  }
  const critical = Boolean(frame.supervisory?.emergency_alert);
  container.innerHTML = faults.map(fault => `<span class="fault-chip ${critical ? 'critical' : ''}">${escapeHtml(fault)}</span>`).join('');
}

function updateSafety(frame) {
  const supervisory = frame.supervisory || {};
  const system = frame.system || {};
  setText('critical-incident-count', integer(state.liveMode ? state.live?.incident_counters?.active_by_severity?.critical : state.session?.incident_counts?.critical || 0));
  setText('warning-incident-count', integer(state.liveMode ? state.live?.incident_counters?.active_by_severity?.warning : state.session?.incident_counts?.warning || 0));
  setText('active-fault-count', state.liveMode ? 'N/A' : integer((supervisory.active_faults || []).length));
  setText('safety-count', integer(state.liveMode ? state.live?.incident_counters?.active_total : (supervisory.active_faults || []).length));
  setText('supervisory-mission', supervisory.mission_status || 'UNKNOWN');
  setText('supervisory-power', supervisory.power_status || 'UNKNOWN');
  setText('supervisory-energy', supervisory.energy_status || 'UNKNOWN');
  setText('supervisory-fault', supervisory.fault_status || 'UNKNOWN');
  setText('supervisory-emergency', supervisory.emergency_status || 'UNKNOWN');
  setText('supervisory-safe-return', frame.power?.safe_return_available === true ? 'AVAILABLE' : frame.power?.safe_return_available === false ? 'UNAVAILABLE' : 'UNKNOWN');
  setText('communication-drop', `${number(system.communication_drop_pct, 2)}%`);
  setText('communication-errors', integer(system.communication_errors));
  setText('autopilot-load', `${number(system.autopilot_load_pct, 1)}%`);
  setText('diagnostic-warnings', integer(system.diagnostic_warning));
  setText('diagnostic-errors', integer(system.diagnostic_error));
  renderSensorGrid(frame);
  renderFaultRegister(frame);
}

function renderActiveConditions(frame) {
  const container = $('#active-condition-list');
  if (!container) return;
  const active = activeIncidents(frame.elapsed_s);
  if (!active.length && !(frame.supervisory?.active_faults || []).length) {
    container.innerHTML = state.liveMode ? '<div class="condition-unavailable">No confirmed active alarms. Missing measurements cannot confirm a normal condition.</div>'
      : '<div class="condition-empty">No active conditions</div>';
    return;
  }
  const source = active.length ? active : (frame.supervisory.active_faults || []).map((title, index) => ({
    severity: frame.supervisory?.emergency_alert ? 'critical' : 'warning',
    title,
    subsystem: 'Supervisory',
    started_s: Math.max(0, frame.elapsed_s - index),
  }));
  container.innerHTML = source.slice(0, 5).map(item => `<div class="condition-item ${item.severity === 'critical' ? 'critical' : ''}">
    <span class="condition-bar"></span><div><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.subsystem || 'System')}${item.data_state === 'unknown' ? ' · UNKNOWN DATA — UNRESOLVED' : ''}</small></div><time>${formatTime(item.started_s)}</time>
  </div>`).join('');
}

function renderIncidents() {
  const container = $('#incident-table');
  if (!container) return;
  const incidents = state.incidents.filter(item => state.incidentFilter === 'all' || item.severity === state.incidentFilter);
  const header = '<div class="incident-row header"><div>Start</div><div>Severity</div><div>Incident / subsystem</div><div>Peak</div><div>Review</div></div>';
  if (!incidents.length) {
    container.innerHTML = `${header}<div class="condition-empty">No incidents in this filter</div>`;
    return;
  }
  container.innerHTML = header + incidents.slice(0, state.liveMode ? 1000 : incidents.length).map(item => `<div class="incident-row ${escapeHtml(item.severity)}">
    <div><strong>${formatTime(item.started_s)}</strong><small>${number(item.duration_s, 1)} s duration</small></div>
    <div><span class="severity-label">${escapeHtml(item.severity)}</span></div>
    <div><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.subsystem)} - ${escapeHtml(item.recommendation)}</small>${state.liveMode ? `<small class="incident-availability">${item.ended_s === null ? item.data_state === 'unknown' ? 'ACTIVE · DATA UNKNOWN · RECOVERY UNCONFIRMED' : 'ACTIVE' : item.end_reason === 'session_reset' ? 'INTERRUPTED BY RESTART' : 'RECOVERED'} · ${escapeHtml(item.session_id)}</small>` : ''}</div>
    <div><strong>${escapeHtml(item.peak_value ?? '--')} ${escapeHtml(item.unit || '')}</strong><small>${escapeHtml(item.threshold_text)}</small></div>
    <div><button type="button" data-acknowledge="${escapeHtml(item.id)}" ${item.acknowledged ? 'disabled' : ''}>${item.acknowledged ? 'Acknowledged' : 'Acknowledge'}</button></div>
  </div>`).join('');
}

function updateCharts() {
  const h = state.history;
  drawLineChart('overview-trend-chart', [
    { label: 'Alt', colour: COLOURS.navy, values: h.map(f => f.navigation?.relative_altitude_m) },
    { label: 'G/S', colour: COLOURS.sky, values: h.map(f => f.navigation?.groundspeed_mps) },
    { label: 'XTE', colour: COLOURS.amber, values: h.map(f => numeric(f.navigation?.cross_track_error_m) === null ? null : Math.abs(f.navigation.cross_track_error_m)) },
  ]);
  drawLineChart('navigation-error-chart', [
    { label: 'XTE', colour: COLOURS.navy, values: h.map(f => f.navigation?.cross_track_error_m) },
    { label: 'Alt err', colour: COLOURS.sky, values: h.map(f => f.navigation?.altitude_error_m) },
    { label: 'A/S err', colour: COLOURS.amber, values: h.map(f => f.navigation?.airspeed_error_mps) },
  ]);
  drawLineChart('energy-history-chart', [
    { label: 'SOC', colour: COLOURS.navy, values: h.map(f => f.power?.battery_remaining_pct) },
    { label: 'V', colour: COLOURS.sky, values: h.map(f => f.power?.battery_voltage_v) },
    { label: 'Power', colour: COLOURS.amber, values: h.map(f => f.power?.battery_power_w) },
  ]);
  drawLineChart('attitude-history-chart', [
    { label: 'Roll', colour: COLOURS.navy, values: h.map(f => f.attitude?.roll_deg) },
    { label: 'Pitch', colour: COLOURS.sky, values: h.map(f => f.attitude?.pitch_deg) },
    { label: 'Yaw', colour: COLOURS.amber, values: h.map(f => f.attitude?.yaw_deg) },
  ]);
  drawLineChart('inertial-history-chart', [
    { label: 'Acc X', colour: COLOURS.navy, values: h.map(f => f.attitude?.linear_acceleration_mps2?.[0]) },
    { label: 'Acc Y', colour: COLOURS.sky, values: h.map(f => f.attitude?.linear_acceleration_mps2?.[1]) },
    { label: 'Vib', colour: COLOURS.amber, values: h.map(f => f.attitude?.max_vibration_mps2) },
  ]);
}

function updatePlayback(playback, frame) {
  if (state.liveMode || !playback) return;
  state.playback = playback;
  const duration = state.session?.duration_s || state.route.at(-1)?.elapsed_s || 0;
  setText('elapsed-display', formatTime(frame?.elapsed_s || playback.elapsed_s));
  setText('duration-display', formatTime(duration));
  const slider = $('#playback-slider');
  if (slider && !slider.matches(':active')) slider.value = Math.round((playback.progress_pct || 0) * 10);
  const playing = Boolean(playback.playing);
  setText('playback-icon', playing ? 'II' : '>');
  setText('playback-label', playing ? 'Pause' : 'Play');
  const button = $('#playback-button');
  if (button) button.setAttribute('aria-label', playing ? 'Pause playback' : 'Play recording');
}

function updateFrame(frame, playback = state.playback) {
  if (!frame && !state.liveMode) return;
  state.frame = frame;
  frame = frame || emptyFrame();
  const last = state.history.at(-1);
  if (!state.liveMode && (!last || last.sequence !== frame.sequence)) {
    state.history.push(frame);
    if (state.history.length > 240) state.history.shift();
  }
  setText('utc-clock', formatUtc(frame.timestamp_utc));
  updateHeader(frame);
  updateOverview(frame);
  updateNavigation(frame);
  updateEnergy(frame);
  updateDynamics(frame);
  updateSafety(frame);
  updateRouteMaps(frame);
  updatePlayback(playback, frame);

  if (!state.renderQueued) {
    state.renderQueued = true;
    requestAnimationFrame(() => {
      state.renderQueued = false;
      updateCharts();
    });
  }
}

function applySessionSummary(summary) {
  state.session = summary;
  setText('session-label', summary.label || 'Flight-test session');
  setText('session-id', summary.session_id || 'UNKNOWN');
  setText('source-label', `${String(summary.source || 'unknown').toUpperCase()} ${state.liveMode ? 'LIVE' : 'PLAYBACK'}`);
  setText('sample-rate', `${number(summary.nominal_rate_hz, 2)} Hz`);
  setText('duration-display', formatTime(summary.duration_s));
  setText('critical-incident-count', integer(summary.incident_counts?.critical || 0));
  setText('warning-incident-count', integer(summary.incident_counts?.warning || 0));
  setText('data-disclaimer', state.liveMode ? 'Live monitoring. Unknown or expired values are N/A; live exports are unavailable.'
    : summary.disclaimer || 'Verify telemetry provenance and configured engineering thresholds before use.');
  renderMetadata(summary.metadata || {});
}

function renderMetadata(metadata) {
  setText('metadata-topic-count', integer(metadata.topic_count));
  setText('metadata-active-count', integer(metadata.active_topic_count));
  setText('metadata-message-count', integer(metadata.message_count));
  setText('metadata-duration', metadata.duration_s != null ? `${number(metadata.duration_s, 2)} s` : 'Not available');
  setText('metadata-start', metadata.starting_time_utc ? String(metadata.starting_time_utc).replace('T', ' ').replace('+00:00', ' UTC') : 'Not available');
  setText('metadata-version', metadata.version ?? 'Not available');
  setText('metadata-inactive-count', integer(metadata.inactive_topic_count));
  setText('metadata-storage-badge', String(metadata.storage_identifier || 'UNKNOWN').toUpperCase());
  setText('metadata-warning', state.liveMode ? 'RosBag metadata and topic inventory do not apply to live MAVLink telemetry.'
    : metadata.warning || 'Metadata inventory loaded successfully.');
}

function renderTopics() {
  const container = $('#topic-table');
  if (!container) return;
  const query = ($('#topic-search')?.value || '').trim().toLowerCase();
  const showInactive = Boolean($('#show-inactive-topics')?.checked);
  const topics = state.topics.filter(topic => (showInactive || topic.active) && (!query || `${topic.name} ${topic.message_type}`.toLowerCase().includes(query)));
  container.innerHTML = topics.map(topic => `<div class="topic-row ${topic.active ? '' : 'inactive'}">
    <span class="topic-name" title="${escapeHtml(topic.name)}">${escapeHtml(topic.name)}</span>
    <span class="topic-type" title="${escapeHtml(topic.message_type)}">${escapeHtml(topic.message_type)}</span>
    <span>${integer(topic.message_count)}</span>
    <span>${number(topic.average_rate_hz, 2)} Hz</span>
    <span class="topic-status">${topic.active ? 'ACTIVE' : 'INACTIVE'}</span>
  </div>`).join('') || '<div class="condition-empty">No matching topics</div>';
}

function renderThresholds() {
  const container = $('#threshold-table');
  if (!container) return;
  const rules = state.config?.rules || [];
  container.innerHTML = rules.map(rule => {
    const unit = rule.unit ? ` ${rule.unit}` : '';
    let limit = '';
    if (['below', 'above', 'absolute_above'].includes(rule.comparison)) {
      const operator = rule.comparison === 'below' ? '<' : '>';
      const critical = rule.critical == null ? 'critical not configured' : `critical ${operator} ${rule.critical}${unit}`;
      limit = `Warning ${operator} ${rule.warning}${unit}; ${critical}`;
    }
    else if (rule.comparison === 'is_false') limit = 'Warning when false';
    return `<div class="threshold-row"><strong>${escapeHtml(rule.title)}</strong><span>${escapeHtml(rule.subsystem)}</span><span class="threshold-limit">${escapeHtml(limit)}</span><span>${escapeHtml(rule.recommendation)}</span></div>`;
  }).join('') || '<div class="condition-empty">No threshold rules loaded</div>';
}

function openSocket() {
  if (state.stopped || state.localMode) return;
  window.clearTimeout(state.reconnectTimer); state.reconnectTimer = null;
  window.clearInterval(state.pingTimer); state.pingTimer = null;
  const generation = ++state.socketGeneration;
  const previous = state.socket;
  if (previous) previous.close();
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  const url = `${protocol}//${window.location.host}/ws/telemetry`;
  const socket = new WebSocket(url);
  state.socket = socket;
  const current = () => !state.stopped && state.socket === socket && state.socketGeneration === generation;
  socket.addEventListener('open', () => {
    if (!current()) return;
    state.streamStatus = 'open';
    if (state.liveMode) renderLiveIndicators();
    else updatePill('header-link-status', 'CONNECTED', 'normal');
    state.pingTimer = window.setInterval(() => {
      if (current() && socket.readyState === WebSocket.OPEN) socket.send(JSON.stringify({ type: 'ping' }));
    }, 15000);
  });
  socket.addEventListener('message', event => {
    if (!current()) return;
    try {
      const payload = JSON.parse(event.data);
      if (payload.type === 'telemetry') {
        if (state.liveMode) acceptLiveEnvelope(payload);
        else updateFrame(payload.frame, payload.playback);
      }
    } catch (error) {
      console.error('Invalid telemetry payload', error);
    }
  });
  socket.addEventListener('close', () => {
    if (!current()) return;
    window.clearInterval(state.pingTimer); state.pingTimer = null;
    state.streamStatus = 'disconnected';
    if (state.liveMode) { state.frame = null; renderLiveFrame(); }
    else updatePill('header-link-status', 'RECONNECTING', 'warning');
    if (!state.localMode) state.reconnectTimer = window.setTimeout(openSocket, 1800);
  });
  socket.addEventListener('error', () => { if (current()) socket.close(); });
}

async function playbackCommand(action, value = null) {
  if (state.liveMode || state.config?.capabilities?.playback === false) return;
  if (state.localMode) {
    localPlaybackCommand(action, value);
    return;
  }
  try {
    const playback = await api('/api/playback', { method: 'POST', body: JSON.stringify({ action, value }) });
    updatePlayback(playback, state.frame);
  } catch (error) {
    showToast(`Playback control failed: ${error.message}`, 'warning');
  }
}

function localPlaybackCommand(action, value) {
  if (!state.playback) return;
  if (action === 'toggle') state.playback.playing = !state.playback.playing;
  else if (action === 'play') state.playback.playing = true;
  else if (action === 'pause') state.playback.playing = false;
  else if (action === 'reset') { state.playback.index = 0; state.playback.playing = false; }
  else if (action === 'speed') state.playback.speed = Number(value) || 1;
  else if (action === 'loop') state.playback.loop = Boolean(value);
  else if (action === 'seek') state.playback.index = Math.round(clamp(Number(value) || 0, 0, 1) * (state.localFrames.length - 1));
  const frame = state.localFrames[state.playback.index];
  state.playback.elapsed_s = frame?.elapsed_s || 0;
  state.playback.progress_pct = state.playback.index / Math.max(1, state.localFrames.length - 1) * 100;
  updateFrame(frame, state.playback);
}

function initialiseTabs() {
  $$('.tab-button').forEach(button => button.addEventListener('click', () => activateTab(button.dataset.tab)));
  $$('[data-open-tab]').forEach(button => button.addEventListener('click', () => activateTab(button.dataset.openTab)));
}

function activateTab(tab) {
  $$('.tab-button').forEach(button => button.classList.toggle('active', button.dataset.tab === tab));
  $$('[data-tab-panel]').forEach(panel => panel.classList.toggle('active', panel.dataset.tabPanel === tab));
  requestAnimationFrame(() => {
    if (state.frame) {
      updateCharts();
      if (tab === 'navigation') drawTrajectory3D(state.frame);
    }
  });
}

function initialiseControls() {
  $$('.export-card').forEach(link => link.addEventListener('click', event => {
    if (link.getAttribute('aria-disabled') === 'true') {
      event.preventDefault();
      showToast('This export is unavailable for the current source.', 'warning');
    }
  }));
  $('#playback-button')?.addEventListener('click', () => playbackCommand('toggle'));
  $('#speed-select')?.addEventListener('change', event => playbackCommand('speed', Number(event.target.value)));
  $('#playback-slider')?.addEventListener('change', event => playbackCommand('seek', Number(event.target.value) / 1000));
  $('#loop-playback-toggle')?.addEventListener('change', event => playbackCommand('loop', event.target.checked));
  $('#fullscreen-button')?.addEventListener('click', async () => {
    try {
      if (!document.fullscreenElement) await document.documentElement.requestFullscreen();
      else await document.exitFullscreen();
    } catch (error) {
      showToast(`Full-screen mode is unavailable: ${error.message}`, 'warning');
    }
  });
  $('#critical-banner-dismiss')?.addEventListener('click', () => {
    const banner = $('#critical-banner');
    state.dismissedCriticalKey = banner?.dataset.key || 'dismissed';
    if (banner) banner.hidden = true;
  });

  $$('.filter-button').forEach(button => button.addEventListener('click', () => {
    state.incidentFilter = button.dataset.incidentFilter;
    $$('.filter-button').forEach(item => item.classList.toggle('active', item === button));
    renderIncidents();
  }));

  $('#incident-table')?.addEventListener('click', async event => {
    const button = event.target.closest('[data-acknowledge]');
    if (!button) return;
    const id = button.dataset.acknowledge;
    if (state.localMode) {
      const incident = state.incidents.find(item => item.id === id);
      if (incident) incident.acknowledged = true;
      renderIncidents();
      return;
    }
    try {
      const updated = await api(`/api/incidents/${encodeURIComponent(id)}/acknowledge`, { method: 'POST', body: '{}' });
      const index = state.incidents.findIndex(item => item.id === id);
      if (index >= 0) state.incidents[index] = updated;
      renderIncidents();
    } catch (error) {
      showToast(`Unable to acknowledge incident: ${error.message}`, 'warning');
    }
  });

  $('#topic-search')?.addEventListener('input', renderTopics);
  $('#show-inactive-topics')?.addEventListener('change', renderTopics);
  window.addEventListener('resize', () => {
    state.mapProjection.clear();
    if (state.frame) {
      updateRouteMaps(state.frame);
      updateCharts();
      drawTrajectory3D(state.frame);
    }
  });
}

function layoutStorageKey() { return 'airship-dashboard-layout-v1'; }

function panelLabel(panel) {
  return panel.querySelector('h2')?.textContent?.trim() || panel.dataset.panelId;
}

function buildVisibilityList() {
  const container = $('#panel-visibility-list');
  if (!container) return;
  const panels = $$('[data-panel-id]');
  container.innerHTML = panels.map(panel => {
    const layout = panel.closest('[data-layout]')?.dataset.layout || 'data';
    return `<label class="visibility-item"><input type="checkbox" data-panel-toggle="${escapeHtml(panel.dataset.panelId)}" ${panel.hidden ? '' : 'checked'}><span>${escapeHtml(panelLabel(panel))}</span><small>${escapeHtml(layout)}</small></label>`;
  }).join('');
}

function saveLayout() {
  const data = {
    hidden: $$('[data-panel-id][hidden]').map(panel => panel.dataset.panelId),
    orders: {},
    dense: document.body.classList.contains('dense-layout'),
    contrast: document.body.classList.contains('high-contrast'),
  };
  $$('[data-layout]').forEach(container => {
    data.orders[container.dataset.layout] = $$(':scope > [data-panel-id]', container).map(panel => panel.dataset.panelId);
  });
  localStorage.setItem(layoutStorageKey(), JSON.stringify(data));
}

function loadLayout() {
  let data = null;
  try { data = JSON.parse(localStorage.getItem(layoutStorageKey()) || 'null'); } catch (_) { data = null; }
  if (!data) return;
  const hidden = new Set(data.hidden || []);
  $$('[data-panel-id]').forEach(panel => { panel.hidden = hidden.has(panel.dataset.panelId); });
  Object.entries(data.orders || {}).forEach(([layout, ids]) => {
    const container = document.querySelector(`[data-layout="${CSS.escape(layout)}"]`);
    if (!container) return;
    ids.forEach(id => {
      const panel = container.querySelector(`[data-panel-id="${CSS.escape(id)}"]`);
      if (panel) container.appendChild(panel);
    });
  });
  document.body.classList.toggle('dense-layout', Boolean(data.dense));
  document.body.classList.toggle('high-contrast', Boolean(data.contrast));
  const denseToggle = $('#dense-layout-toggle'); if (denseToggle) denseToggle.checked = Boolean(data.dense);
  const contrastToggle = $('#high-contrast-toggle'); if (contrastToggle) contrastToggle.checked = Boolean(data.contrast);
}

function resetLayout() {
  localStorage.removeItem(layoutStorageKey());
  window.location.reload();
}

function openSettings() {
  const drawer = $('#settings-drawer'); const backdrop = $('#drawer-backdrop');
  drawer?.classList.add('open'); drawer?.setAttribute('aria-hidden', 'false');
  if (backdrop) backdrop.hidden = false;
  $('#customise-button')?.setAttribute('aria-expanded', 'true');
  document.body.classList.add('layout-editing');
  buildVisibilityList();
}

function closeSettings(save = false) {
  if (save) saveLayout();
  const drawer = $('#settings-drawer'); const backdrop = $('#drawer-backdrop');
  drawer?.classList.remove('open'); drawer?.setAttribute('aria-hidden', 'true');
  if (backdrop) backdrop.hidden = true;
  $('#customise-button')?.setAttribute('aria-expanded', 'false');
  document.body.classList.remove('layout-editing');
}

function initialiseLayoutEditor() {
  loadLayout();
  $$('[data-panel-id]').forEach(panel => {
    panel.draggable = true;
    panel.addEventListener('dragstart', event => {
      if (!document.body.classList.contains('layout-editing')) { event.preventDefault(); return; }
      panel.classList.add('dragging');
      event.dataTransfer.setData('text/plain', panel.dataset.panelId);
      event.dataTransfer.effectAllowed = 'move';
    });
    panel.addEventListener('dragend', () => {
      panel.classList.remove('dragging');
      $$('[data-panel-id]').forEach(item => item.classList.remove('drag-over'));
    });
    panel.addEventListener('dragover', event => {
      if (!document.body.classList.contains('layout-editing')) return;
      const dragging = $('.panel.dragging');
      if (!dragging || dragging.parentElement !== panel.parentElement || dragging === panel) return;
      event.preventDefault();
      panel.classList.add('drag-over');
    });
    panel.addEventListener('dragleave', () => panel.classList.remove('drag-over'));
    panel.addEventListener('drop', event => {
      event.preventDefault(); panel.classList.remove('drag-over');
      const id = event.dataTransfer.getData('text/plain');
      const dragging = document.querySelector(`[data-panel-id="${CSS.escape(id)}"]`);
      if (!dragging || dragging.parentElement !== panel.parentElement || dragging === panel) return;
      const rect = panel.getBoundingClientRect();
      const before = event.clientY < rect.top + rect.height / 2 || event.clientX < rect.left + rect.width / 2;
      panel.parentElement.insertBefore(dragging, before ? panel : panel.nextSibling);
    });
  });
  $('#customise-button')?.addEventListener('click', openSettings);
  $('#settings-close')?.addEventListener('click', () => closeSettings(false));
  $('#drawer-backdrop')?.addEventListener('click', () => closeSettings(false));
  $('#save-layout-button')?.addEventListener('click', () => { closeSettings(true); showToast('Workspace layout saved.'); });
  $('#reset-layout-button')?.addEventListener('click', resetLayout);
  $('#panel-visibility-list')?.addEventListener('change', event => {
    const input = event.target.closest('[data-panel-toggle]');
    if (!input) return;
    const panel = document.querySelector(`[data-panel-id="${CSS.escape(input.dataset.panelToggle)}"]`);
    if (panel) panel.hidden = !input.checked;
  });
  $('#dense-layout-toggle')?.addEventListener('change', event => document.body.classList.toggle('dense-layout', event.target.checked));
  $('#high-contrast-toggle')?.addEventListener('change', event => document.body.classList.toggle('high-contrast', event.target.checked));
}

function createLocalFallback() {
  const count = 720;
  const start = new Date('2026-01-16T22:08:20.658Z');
  const frames = [];
  const route = [];
  let energy = 0;
  for (let index = 0; index < count; index += 1) {
    const t = index / 4;
    const q = clamp((t - 14) / 160, 0, 1);
    const x = 760 * Math.sin(Math.PI * q);
    const y = 390 * Math.sin(2 * Math.PI * q);
    const lat = 41.1455 + y / 111320;
    const lon = -8.6888 + x / (111320 * Math.cos(41.1455 * Math.PI / 180));
    const altitude = t < 14 ? 0 : t < 48 ? 58 * clamp((t - 14) / 34, 0, 1) : t < 139 ? 58 + 2 * Math.sin(t / 8) : t < 174 ? 58 * (1 - clamp((t - 139) / 35, 0, 1)) : 0;
    const heading = (247 + q * 200 + 20 * Math.sin(t / 18)) % 360;
    const gpsLoss = t >= 68 && t <= 77;
    const escSpike = Math.exp(-0.5 * ((t - 107) / 3.2) ** 2);
    const xte = 3.5 * Math.sin(t / 9) + 31 * Math.exp(-0.5 * ((t - 131) / 3.2) ** 2);
    const vibration = 4 + 18 * Math.exp(-0.5 * ((t - 149) / 1.8) ** 2);
    const throttle = t < 14 ? 9 : 48 + 13 * Math.sin(t / 10);
    const current = 4 + throttle * 0.24 + 4.2 * Math.exp(-0.5 * ((t - 106) / 4) ** 2);
    const voltage = 25.15 - 0.0105 * t - 0.024 * current - 1.25 * Math.exp(-0.5 * ((t - 157) / 2.5) ** 2);
    const power = voltage * current;
    energy += power / 4 / 3600;
    const remaining = 96 - 0.073 * t;
    const safe = !(t >= 156 && t <= 160);
    const esc = Array.from({ length: 4 }, (_, escIndex) => {
      const temp = 34 + 0.16 * t + 2.2 * escIndex + (escIndex === 1 ? 37 * escSpike : 0);
      return { index: escIndex + 1, rpm: (920 + throttle * 54) * (1 + (escIndex - 1.5) * 0.012) * (escIndex === 1 ? 1 - 0.17 * escSpike : 1), voltage_v: voltage, current_a: current / 4, temperature_c: temp, status: temp >= 85 ? 'critical' : temp >= 70 ? 'warning' : 'normal' };
    });
    const faults = [];
    if (gpsLoss) faults.push('GNSS solution degraded');
    if (esc[1].temperature_c >= 70) faults.push('ESC 2 thermal limit');
    if (Math.abs(xte) >= 20) faults.push('Guidance cross-track deviation');
    if (vibration >= 15) faults.push('Elevated propulsion vibration');
    if (!safe) faults.push('Safe return unavailable');
    const routePoint = { latitude: lat, longitude: lon, altitude_m: altitude + 12.4, elapsed_s: t };
    route.push(routePoint);
    frames.push({
      timestamp_utc: new Date(start.getTime() + t * 1000).toISOString(), elapsed_s: t, source: 'demo', session_id: 'AIRSHIP-STATIC-DEMO', sequence: index,
      state: { connected: true, armed: t >= 14 && t < 174, guided: true, manual_input: false, mode: t < 14 ? 'STABILISE' : t < 139 ? 'AUTO' : t < 174 ? 'RTL' : 'STABILISE', system_status: 'ACTIVE', throttle_pct: throttle },
      navigation: { latitude: lat, longitude: lon, altitude_msl_m: altitude + 12.4, relative_altitude_m: altitude, heading_deg: heading, groundspeed_mps: t < 14 || t > 174 ? 0 : 12 + 2 * Math.sin(t / 7), airspeed_mps: t < 14 || t > 174 ? 0 : 11 + 2 * Math.sin(t / 8), climb_rate_mps: t < 48 ? 1.3 : t > 139 ? -1.3 : 0, target_heading_deg: heading + 3, target_altitude_m: 70.4, waypoint_distance_m: 950 * (1 - q), cross_track_error_m: xte, altitude_error_m: 58 - altitude, airspeed_error_mps: 12 - (11 + 2 * Math.sin(t / 8)), satellites: gpsLoss ? 5 : 14, fix_type: gpsLoss ? 2 : 3, fix_label: gpsLoss ? '2D FIX' : '3D FIX', hdop: gpsLoss ? 4 : 0.9, wind_speed_mps: 5.2 + Math.sin(t / 30), wind_direction_deg: 258 + 8 * Math.sin(t / 44), distance_home_m: Math.hypot(x, y) },
      attitude: { roll_deg: 3 * Math.sin(t / 6), pitch_deg: 2 * Math.sin(t / 8), yaw_deg: heading, angular_velocity_dps: [1.8 * Math.sin(t / 4), 1.4 * Math.cos(t / 5), 4 * Math.sin(t / 7)], linear_acceleration_mps2: [0.35 * Math.sin(t / 1.6), 0.28 * Math.cos(t / 1.9), 9.81], vibration_mps2: [vibration * 0.8, vibration * 0.7, vibration], max_vibration_mps2: vibration },
      power: { battery_voltage_v: voltage, battery_current_a: current, battery_power_w: power, battery_remaining_pct: remaining, battery_temperature_c: 31 + 0.055 * t, energy_consumed_wh: energy, energy_remaining_wh: 480 * remaining / 100, estimated_endurance_min: 45 - t / 12, estimated_range_km: 20 - t / 20, return_energy_margin_pct: 78 - t / 4, safe_return_available: safe },
      propulsion: { esc, mean_rpm: esc.reduce((sum, item) => sum + item.rpm, 0) / 4, rpm_spread_pct: 5 + escSpike * 18, maximum_temperature_c: Math.max(...esc.map(item => item.temperature_c)), total_current_a: current, total_power_w: power },
      system: { autopilot_load_pct: 34 + 4 * Math.sin(t / 16), communication_drop_pct: 0.2 + 4.1 * Math.exp(-0.5 * ((t - 158) / 2) ** 2), communication_errors: Math.round(7 * Math.exp(-0.5 * ((t - 158) / 2.4) ** 2)), sensors_present_mask: 63, sensors_enabled_mask: 63, sensors_health_mask: gpsLoss ? 59 : 63, diagnostic_ok: 8, diagnostic_warning: faults.length, diagnostic_error: esc[1].temperature_c >= 85 ? 1 : 0, diagnostic_stale: 0, data_age_ms: 82, source_rate_hz: 4 },
      supervisory: { mission_status: t < 14 ? 'PRE-FLIGHT' : t < 48 ? 'CLIMB' : t < 139 ? 'MISSION EXECUTION' : t < 174 ? 'RETURN AND RECOVERY' : 'POST-FLIGHT', power_status: voltage >= 22.5 ? 'NOMINAL' : 'LOW VOLTAGE', energy_status: safe ? 'RETURN MARGIN AVAILABLE' : 'RETURN MARGIN UNAVAILABLE', fault_status: faults.length ? 'WARNING' : 'CLEAR', emergency_status: esc[1].temperature_c >= 85 ? 'ALERT' : 'NORMAL', active_faults: faults, emergency_alert: esc[1].temperature_c >= 85 ? 'ESC 2 over-temperature' : null },
      route_point: routePoint,
    });
  }
  state.localFrames = frames;
  state.route = route;
  state.incidents = [
    { id: 'gps-demo', rule_id: 'gps_satellites_low', subsystem: 'Navigation', title: 'Low GNSS satellite count', severity: 'warning', started_s: 68, ended_s: 77, duration_s: 9, peak_value: 5, threshold_text: 'below 8 satellites', unit: 'satellites', recommendation: 'Review antenna visibility and GNSS solution.', acknowledged: false },
    { id: 'esc-demo', rule_id: 'esc_temperature_high', subsystem: 'Propulsion', title: 'ESC temperature above limit', severity: 'critical', started_s: 103, ended_s: 112, duration_s: 9, peak_value: 88, threshold_text: 'above 85 deg C', unit: 'deg C', recommendation: 'Inspect cooling, load balance and ESC telemetry.', acknowledged: false },
    { id: 'xte-demo', rule_id: 'cross_track_error_high', subsystem: 'Guidance', title: 'Cross-track error above limit', severity: 'warning', started_s: 127, ended_s: 136, duration_s: 9, peak_value: 33, threshold_text: 'above 20 m', unit: 'm', recommendation: 'Review guidance demand and wind estimate.', acknowledged: false },
    { id: 'vib-demo', rule_id: 'vibration_high', subsystem: 'Vehicle health', title: 'Vibration above engineering limit', severity: 'warning', started_s: 147, ended_s: 151, duration_s: 4, peak_value: 22, threshold_text: 'above 15 m/s2', unit: 'm/s2', recommendation: 'Inspect propulsion balance and structural response.', acknowledged: false },
    { id: 'return-demo', rule_id: 'safe_return_unavailable', subsystem: 'Safety', title: 'Safe return unavailable', severity: 'warning', started_s: 156, ended_s: 160, duration_s: 4, peak_value: false, threshold_text: 'value is false', unit: '', recommendation: 'Review energy margin, wind and distance to home.', acknowledged: false },
  ];
  state.topics = [
    ['/uas1/mavlink_source', 'mavros_msgs/msg/Mavlink', 19908, 110.62], ['/mavros/vfr_hud', 'mavros_msgs/msg/VfrHud', 716, 3.98], ['/mavros/esc_telemetry/telemetry', 'mavros_msgs/msg/ESCTelemetry', 716, 3.98], ['/mavros/imu/data', 'sensor_msgs/msg/Imu', 716, 3.98], ['/mavros/sys_status', 'mavros_msgs/msg/SysStatus', 623, 3.46], ['/mavros/global_position/global', 'sensor_msgs/msg/NavSatFix', 613, 3.41], ['/mavros/battery', 'sensor_msgs/msg/BatteryState', 613, 3.41], ['/mavros/wind_estimation', 'geometry_msgs/msg/TwistWithCovarianceStamped', 613, 3.41], ['/supervisory/active_faults', 'std_msgs/msg/String', 180, 1.00], ['/supervisory/safe_return_available', 'std_msgs/msg/Bool', 36, 0.20], ['/mavros/radio_status', 'mavros_msgs/msg/RadioStatus', 0, 0],
  ].map(([name, message_type, message_count, average_rate_hz]) => ({ name, message_type, message_count, average_rate_hz, active: message_count > 0 }));
  state.config = { rules: [] };
  applySessionSummary({ session_id: 'AIRSHIP-STATIC-DEMO', source: 'demo', label: 'Static synthetic validation session', duration_s: 179.75, sample_count: frames.length, nominal_rate_hz: 4, started_utc: frames[0].timestamp_utc, ended_utc: frames.at(-1).timestamp_utc, metadata: { available: true, storage_identifier: 'sqlite3', version: 5, duration_s: 179.963, starting_time_utc: '2026-01-16T22:08:20.658Z', message_count: 41067, topic_count: 113, active_topic_count: 54, inactive_topic_count: 59 }, incident_counts: { critical: 1, warning: 4, advisory: 0 }, disclaimer: 'DEMO DATA: all displayed measurements and incidents are synthetic.' });
  state.playback = { playing: true, speed: 1, index: 0, frame_count: frames.length, elapsed_s: 0, progress_pct: 0, loop: true };
  renderIncidents(); renderTopics(); renderThresholds();
  state.localTimer = window.setInterval(() => {
    if (!state.playback.playing) return;
    const increment = Math.max(1, Math.round(state.playback.speed));
    state.playback.index += increment;
    if (state.playback.index >= frames.length) state.playback.index = state.playback.loop ? 0 : frames.length - 1;
    const frame = frames[state.playback.index];
    state.playback.elapsed_s = frame.elapsed_s;
    state.playback.progress_pct = state.playback.index / (frames.length - 1) * 100;
    updateFrame(frame, state.playback);
  }, 250);
  updateFrame(frames[0], state.playback);
}

async function initialiseData() {
  if (state.stopped) return;
  window.clearTimeout(state.startupTimer); state.startupTimer = null;
  try {
    const config = await api('/api/config');
    if (state.stopped) return;
    state.backendReachable = true;
    configureCapabilities(config);
    renderThresholds();
    if (state.liveMode) {
      renderLiveFrame();
      openSocket();
      window.clearInterval(state.watchdogTimer);
      state.watchdogTimer = window.setInterval(checkStreamFreshness, 1000);
      await refreshLive();
      return;
    }
    const [session, route, incidents, topics, history, latest, playback] = await Promise.all([
      api('/api/session'), api('/api/route'), api('/api/incidents'), api('/api/topics?active_only=false'), api('/api/history?limit=240'), api('/api/latest'), api('/api/playback'),
    ]);
    if (state.stopped) return;
    state.session = session;
    state.route = route;
    state.incidents = incidents;
    state.topics = topics;
    state.history = history;
    state.playback = playback;
    applySessionSummary(session);
    renderIncidents(); renderTopics(); renderThresholds();
    updateFrame(latest, playback);
    openSocket();
    if ((config.warnings || []).length) config.warnings.forEach(warning => showToast(warning, 'warning', 6500));
  } catch (error) {
    if (state.stopped) return;
    state.backendReachable = false;
    if (!state.liveMode && (state.config?.capabilities?.playback === true || window.location.protocol === 'file:')) {
      console.warn('Playback API unavailable; starting browser-only demo.', error);
      state.localMode = true;
      createLocalFallback();
      configureCapabilities(state.config);
      showToast('Server API unavailable. Running the browser-only synthetic demo; exports are disabled.', 'warning', 6500);
    } else {
      console.warn('Backend unavailable; no synthetic fallback.', error);
      setText('session-label', 'Backend unavailable — retrying');
      setText('source-label', state.liveMode ? 'LIVE · BACKEND UNAVAILABLE' : 'SOURCE UNAVAILABLE');
      updatePill('header-link-status', 'BACKEND UNAVAILABLE', 'critical');
      if (state.liveMode) { state.frame = null; renderLiveFrame(); }
      state.startupTimer = window.setTimeout(initialiseData, 2000);
    }
  }
}

async function initialise() {
  buildCompassTicks();
  buildMapGrid('overview-map-grid', 900, 520);
  buildMapGrid('navigation-map-grid', 1000, 620);
  initialiseTabs();
  initialiseControls();
  initialiseLayoutEditor();
  setText('footer-year', new Date().getFullYear());
  await initialiseData();
  window.setTimeout(() => $('#loading-screen')?.classList.add('hidden'), 350);
}

document.addEventListener('DOMContentLoaded', initialise);
window.addEventListener('pagehide', stopUpdates);
window.addEventListener('pageshow', event => { if (event.persisted) window.location.reload(); });
