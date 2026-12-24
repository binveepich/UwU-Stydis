// Run the production polling function with controlled fetch and stream state.
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const source = fs.readFileSync(path.join(__dirname, '../web/static/app.js'), 'utf8');
const start = source.indexOf('  function pollLogFallback() {');
const end = source.indexOf('\n  function setAutoScroll(', start);
assert(start >= 0 && end > start);
const pending = [];
const timeouts = new Map();
let nextTimeout = 0;
let warnings = 0;
const lines = Array.from({length: 200}, (_, i) => 'old ' + i);
const opened = [];
const state = {
  logFallbackPending: false, logFallbackController: null, logCursor: 'run:200', logStream: {}, logFallbackTimer: 1,
  FIRST_LINES: 100, MAX_ROWS: 2500, rowsBox: {children: lines},
  fetch: (url, options) => new Promise((resolve, reject) => {
    options.signal.addEventListener('abort', () => reject(Error('aborted')));
    pending.push(resolve);
  }),
  addLines: values => lines.push(...values),
  openStream: cursor => opened.push(cursor),
  loadLines: () => { throw Error('fallback must not replace history'); },
  encodeURIComponent, AbortController,
  setTimeout: callback => { const id = ++nextTimeout; timeouts.set(id, callback); return id; },
  clearTimeout: id => timeouts.delete(id),
  showLogGapWarning: () => warnings++,
};
vm.createContext(state);
vm.runInContext(source.slice(start, end), state);
const tick = () => new Promise(resolve => setImmediate(resolve));

(async () => {
  state.pollLogFallback();
  state.pollLogFallback();
  assert.equal(pending.length, 1, 'only one poll may be in flight');
  pending.shift()({ok: true, json: async () => ({cursor: 'run:350', reset: false, gap: false,
    lines: Array.from({length: 150}, (_, i) => 'new ' + i)})});
  await tick();
  assert.equal(lines.length, 350);
  assert.equal(lines[0], 'old 0');
  assert.equal(lines[349], 'new 149');
  assert.equal(state.logCursor, 'run:350');
  assert.deepEqual(opened, ['run:350']);

  state.pollLogFallback();
  pending.shift()({ok: true, json: async () => ({cursor: 'run:1400', reset: false, gap: true, lines: ['latest']})});
  await tick();
  assert.equal(warnings, 1);
  assert.equal(lines.at(-1), 'latest');

  state.pollLogFallback();
  state.logStream = {}; // a newer stream or history load superseded the request
  pending.shift()({ok: true, json: async () => ({cursor: 'run:1401', reset: false, gap: false, lines: ['stale']})});
  await tick();
  assert(!lines.includes('stale'));

  state.pollLogFallback();
  assert.equal(state.logFallbackPending, true);
  assert.equal(timeouts.size, 1);
  Array.from(timeouts.values())[0]();
  pending.shift();
  await tick();
  assert.equal(state.logFallbackPending, false, 'timed-out request must release the poll');
  state.pollLogFallback();
  pending.shift()({ok: true, json: async () => ({cursor: 'run:1401', reset: false, gap: false, lines: ['recovered']})});
  await tick();
  assert(lines.includes('recovered'));

  state.logCursor = '';
  let initialAborted = false;
  state.loadLines = (count, replace, signal) => new Promise((resolve, reject) => {
    signal.addEventListener('abort', () => { initialAborted = true; reject(Error('aborted')); });
  });
  state.pollLogFallback();
  Array.from(timeouts.values())[0]();
  await tick();
  assert(initialAborted, 'initial history load must also time out');
  assert.equal(state.logFallbackPending, false);

  const connections = [];
  const cleared = [];
  class FakeEventSource {
    constructor(url) { this.url = url; connections.push(this); }
    close() { this.closed = true; }
    addEventListener(name, callback) { this[name] = callback; }
  }
  const lifecycle = {
    EventSource: FakeEventSource, encodeURIComponent, logStream: null, logCursor: 'run:3',
    logFallbackTimer: null, logFallbackPending: false,
    setInterval: () => 42, clearInterval: id => cleared.push(id),
    logConnectionState() {},
    showLogGapWarning: () => warnings++,
  };
  vm.createContext(lifecycle);
  const streamStart = source.indexOf('  function openStream(cursor) {');
  assert(streamStart >= 0);
  vm.runInContext(source.slice(streamStart, end), lifecycle);
  lifecycle.openStream('run:3');
  connections[0].gap();
  assert.equal(warnings, 2);
  connections[0].onerror();
  assert(connections[0].closed);
  assert.equal(lifecycle.logFallbackTimer, 42);
  lifecycle.openStream('run:4');
  connections[1].onopen();
  assert.equal(lifecycle.logFallbackTimer, null);
  assert.deepEqual(cleared, [42]);

  const template = fs.readFileSync(path.join(__dirname, '../web/templates/dashboard.html'), 'utf8');
  assert(template.indexOf('id="log-gap-warning"') < template.indexOf('id="log-rows"'));
  const warning = {hidden: true};
  const warningState = {$: id => id === 'log-gap-warning' ? warning : null};
  const warningStart = source.indexOf('  function showLogGapWarning() {');
  const warningEnd = source.indexOf('\n  function startLogViewer()', warningStart);
  assert(warningStart >= 0 && warningEnd > warningStart);
  vm.createContext(warningState);
  vm.runInContext(source.slice(warningStart, warningEnd), warningState);
  warningState.showLogGapWarning();
  assert.equal(warning.hidden, false);
})().catch(error => { console.error(error); process.exitCode = 1; });
