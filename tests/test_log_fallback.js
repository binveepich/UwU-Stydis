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
const lines = Array.from({length: 200}, (_, i) => 'old ' + i);
const opened = [];
const state = {
  logFallbackPending: false, logCursor: 'run:200', logStream: {}, logFallbackTimer: 1,
  FIRST_LINES: 100, MAX_ROWS: 2500, rowsBox: {children: lines},
  fetch: () => new Promise(resolve => pending.push(resolve)),
  addLines: values => lines.push(...values),
  openStream: cursor => opened.push(cursor),
  loadLines: () => { throw Error('fallback must not replace history'); },
  encodeURIComponent,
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
  assert(lines.some(line => line.includes('Some log lines were missed')));
  assert.equal(lines.at(-1), 'latest');

  state.pollLogFallback();
  state.logStream = {}; // a newer stream or history load superseded the request
  pending.shift()({ok: true, json: async () => ({cursor: 'run:1401', reset: false, gap: false, lines: ['stale']})});
  await tick();
  assert(!lines.includes('stale'));

  const connections = [];
  const cleared = [];
  class FakeEventSource {
    constructor(url) { this.url = url; connections.push(this); }
    close() { this.closed = true; }
    addEventListener() {}
  }
  const lifecycle = {
    EventSource: FakeEventSource, encodeURIComponent, logStream: null, logCursor: 'run:3',
    logFallbackTimer: null, logFallbackPending: false,
    setInterval: () => 42, clearInterval: id => cleared.push(id),
    logConnectionState() {},
  };
  vm.createContext(lifecycle);
  const streamStart = source.indexOf('  function openStream(cursor) {');
  assert(streamStart >= 0);
  vm.runInContext(source.slice(streamStart, end), lifecycle);
  lifecycle.openStream('run:3');
  connections[0].onerror();
  assert(connections[0].closed);
  assert.equal(lifecycle.logFallbackTimer, 42);
  lifecycle.openStream('run:4');
  connections[1].onopen();
  assert.equal(lifecycle.logFallbackTimer, null);
  assert.deepEqual(cleared, [42]);
})().catch(error => { console.error(error); process.exitCode = 1; });
