import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { copyFile, mkdir, readFile, readdir, stat, writeFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import test from 'node:test';
import { setImmediate, setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { Script } from 'node:vm';
import { BASIC_SEATS, createBasicFixture } from '../fixtures.mjs';

const URI = 'ui://org-pane/app.html';
const MIME_TYPE = 'text/html;profile=mcp-app';
const APP_INFO = { name: 'agent-kit-org-pane', version: '0.1.0' };
const LIMIT = 128 * 1024;
const SERVER = fileURLToPath(new URL('../mcp_server.mjs', import.meta.url));

function sample(t) {
  const fixture = createBasicFixture();
  t.after(fixture.cleanup);
  const root = dirname(fixture.home);
  return { ...fixture, root, dataDir: join(root, 'plugin-data') };
}

function start(t, fixture, { dataDir = fixture.dataDir, env = {}, server = SERVER } = {}) {
  const args = [server];
  if (dataDir) args.push('--data_dir=' + dataDir);
  const child = spawn(process.execPath, args, {
    env: {
      PATH: process.env.PATH,
      HOME: fixture.root,
      USERPROFILE: fixture.root,
      AGENT_KIT_HOME: fixture.home,
      ANTIGRAVITY_EXECUTABLE_DATA_DIR: join(fixture.root, 'sidecar_data', 'org-pane'),
      ...env,
    },
    stdio: ['pipe', 'pipe', 'pipe'],
  });
  const exited = once(child, 'close');
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  let stderr = '';
  child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk; });
  let id = 0;
  let stopped;
  function stop() {
    stopped ??= (async () => {
      child.stdin.end();
      assert.deepEqual(await exited, [0, null], stderr);
      assert.equal((await lines.next()).done, true, 'Unexpected trailing stdout');
      assert.equal(stderr, '');
    })();
    return stopped;
  }
  t.after(stop);
  t.signal.addEventListener('abort', () => child.kill(), { once: true });

  const send = message => child.stdin.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');
  async function receive() {
    const line = await lines.next();
    assert.equal(line.done, false, stderr);
    const message = JSON.parse(line.value);
    assert.equal(message.jsonrpc, '2.0');
    return message;
  }
  async function request(method, params) {
    const requestId = ++id;
    send({ id: requestId, method, params });
    const reply = await receive();
    assert.equal(reply.id, requestId);
    return reply;
  }
  async function result(method, params) {
    const reply = await request(method, params);
    assert.equal(reply.error, undefined, JSON.stringify(reply.error));
    return reply.result;
  }
  return {
    send, receive, request, result, stop,
    raw: line => child.stdin.write(line + '\n'),
    call: (name, args = {}) => result('tools/call', { name, arguments: args }),
    async html() {
      const { contents } = await result('resources/read', { uri: URI });
      assert.equal(contents.length, 1);
      const [{ text, ...resource }] = contents;
      assert.deepEqual(resource, { uri: URI, mimeType: MIME_TYPE });
      return text;
    },
  };
}

const scriptSources = html => [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(match => match[1]);

test('stdio discovery exposes only a global entrypoint and accepts the MCP handshake', { timeout: 5000 }, async t => {
  const manifest = JSON.parse(await readFile(new URL('../../../mcp_config.json', import.meta.url), 'utf8'));
  assert.deepEqual(manifest, {
    mcpServers: { org_pane: {
      command: 'node',
      args: ['${PLUGIN_ROOT}/sidecars/org_pane/mcp_server.mjs', '--data_dir=${PLUGIN_DATA}'],
    } },
  });
  const client = start(t, sample(t));
  assert.deepEqual(await client.result('initialize', { protocolVersion: '2025-11-25' }), {
    protocolVersion: '2025-11-25', capabilities: { tools: {}, resources: {} }, serverInfo: APP_INFO,
  });
  client.send({ method: 'notifications/initialized' });
  client.send({ method: 'notifications/unknown' });
  assert.deepEqual(await client.result('ping'), {});
  assert.equal((await client.result('initialize')).protocolVersion, '2025-03-26');
  const { tools } = await client.result('tools/list');
  assert.equal(tools.length, 4);
  const [entry, graph, seat, prefs] = tools;
  assert.deepEqual(entry, {
    name: 'open_org_pane',
    title: '窗口协作图',
    description: 'Open the agent-kit organization chart and collaboration overview.',
    inputSchema: { type: 'object', properties: {}, additionalProperties: false },
    _meta: {
      ui: { resourceUri: URI },
      'com.google.antigravity/ui': { entrypoints: [{ type: 'global', title: '窗口协作图' }] },
    },
  });
  assert.deepEqual([graph.name, seat.name, prefs.name], ['org_pane_graph', 'org_pane_seat', 'org_pane_prefs']);
  for (const tool of [graph, seat, prefs]) assert.deepEqual(tool._meta, { ui: { visibility: ['app'] } });
  assert.deepEqual(graph.inputSchema.properties, {
    window: { type: 'string', enum: ['24h', '7d', 'open'] }, etag: { type: 'string' },
  });
  assert.deepEqual(seat.inputSchema.required, ['id']);
  assert.deepEqual(prefs.inputSchema.required, ['action']);
  assert.deepEqual(await client.result('resources/list'), {
    resources: [{ uri: URI, name: '窗口协作图', mimeType: MIME_TYPE, _meta: { ui: { prefersBorder: false } } }],
  });
});

test('stdio validates requests and remains usable after JSON-RPC errors', { timeout: 5000 }, async t => {
  const client = start(t, sample(t));
  client.raw('{');
  assert.deepEqual((await client.receive()).error, { code: -32700, message: 'Parse error' });
  client.raw('null');
  assert.equal((await client.receive()).error.code, -32600);
  client.send({ id: 'string-id', method: 'ping' });
  assert.deepEqual(await client.receive(), { jsonrpc: '2.0', id: 'string-id', result: {} });
  assert.equal((await client.request('unknown')).error.code, -32601);
  assert.equal((await client.request('ping', [])).error.code, -32602);
  assert.equal((await client.request('tools/call', { name: 'unknown' })).error.code, -32602);
  assert.equal((await client.request('resources/read', { uri: 'ui://unknown/app.html' })).error.code, -32002);
  assert.deepEqual(await client.result('ping'), {});
});

test('reads self-contained HTML with the bridge before the existing renderer', { timeout: 5000 }, async t => {
  const client = start(t, sample(t));
  const html = await client.html();
  assert.match(html, /^<!doctype html>[\s\S]*<\/html>\s*$/i);
  assert.match(html, /<main class="main" id="main-scroll">/);
  assert.match(html, /<style>\s*:root\s*{/);
  assert.doesNotMatch(html, /<(?:link\b|script\b[^>]*\bsrc\s*=)/i);
  assert.doesNotMatch(html, /@import\b|(?:href|src)\s*=\s*["'](?:https?:)?\/\//i);
  const scripts = scriptSources(html);
  assert.equal(scripts.length, 2);
  assert.match(scripts[0], /ui\/initialize/);
  assert.match(scripts[1], /function renderMap\b/);
  for (const source of scripts) assert.doesNotThrow(() => new Script(source));
});

test('bundles assets at read time and escapes case-insensitive closing tags', { timeout: 5000 }, async t => {
  const fixture = sample(t);
  const serverDir = join(fixture.root, 'assets');
  await mkdir(serverDir);
  await Promise.all(['mcp_server.mjs', 'conversations.mjs', 'store.mjs', 'index.html', 'styles.css', 'app.js']
    .map(name => copyFile(new URL('../' + name, import.meta.url), join(serverDir, name))));
  const client = start(t, fixture, { server: join(serverDir, 'mcp_server.mjs') });
  const before = await client.html();
  await writeFile(join(serverDir, 'app.js'), 'window.example = "</ScRiPt>";');
  await writeFile(join(serverDir, 'styles.css'), '/* </StYlE> */');
  const after = await client.html();
  assert.notEqual(after, before);
  assert.equal([...after.matchAll(/<\/style>/gi)].length, 1);
  assert.equal([...after.matchAll(/<\/script>/gi)].length, 2);
  assert.ok(after.includes('<\\/StYlE>'));
  assert.ok(scriptSources(after)[1].includes('<\\/ScRiPt>'));
  assert.doesNotThrow(() => new Script(scriptSources(after)[1]));
});

test('opens the chart and reads graph windows, ETags and seat details without writing the registry', { timeout: 5000 }, async t => {
  const fixture = sample(t);
  const registry = join(fixture.home, 'seats.json');
  const before = await readFile(registry);
  const client = start(t, fixture);
  const opened = await client.call('open_org_pane');
  assert.deepEqual(opened.content, [{ type: 'text', text: '窗口协作图已打开。' }]);
  assert.deepEqual(opened.structuredContent.prefs, {});
  assert.equal(opened.structuredContent.graph.window, '24h');
  assert.ok(opened.structuredContent.graph.seats.some(seat => seat.id === BASIC_SEATS.backend));
  for (const window of ['24h', '7d', 'open']) {
    const result = await client.call('org_pane_graph', { window });
    assert.deepEqual(result.content, [{ type: 'text', text: 'ok' }]);
    const graph = result.structuredContent;
    assert.equal(graph.window, window);
    assert.match(graph.etag, /^"[0-9a-f]{64}"$/);
    let etag = graph.etag;
    let cached = await client.call('org_pane_graph', { window, etag });
    // The store includes a five-minute time bucket in its ETag.
    if (!cached.structuredContent.unchanged) {
      etag = cached.structuredContent.etag;
      cached = await client.call('org_pane_graph', { window, etag });
    }
    assert.deepEqual(cached.structuredContent, { unchanged: true, etag });
  }
  assert.equal((await client.call('org_pane_graph')).structuredContent.window, '24h');
  assert.equal((await client.call('org_pane_graph', { window: '30d' })).isError, true);
  assert.equal((await client.call('org_pane_graph', { etag: 4 })).isError, true);
  const detail = await client.call('org_pane_seat', { id: BASIC_SEATS.backend });
  assert.equal(detail.structuredContent.seat.id, BASIC_SEATS.backend);
  assert.ok(detail.structuredContent.seat.sessions.some(session => session.sid === 'backend-main'));
  assert.equal((await client.call('org_pane_seat', { id: 'name:missing' })).isError, true);
  assert.equal((await client.call('org_pane_seat')).isError, true);
  assert.equal((await client.call('open_org_pane', { unexpected: true })).isError, true);
  assert.deepEqual(await readFile(registry), before);
});

test('keeps the open result below the host limit and serves the full graph separately', { timeout: 10000 }, async t => {
  const fixture = sample(t);
  const pending = Object.fromEntries(Array.from({ length: 4500 }, (_, index) => [
    'name:sample-' + index, { name: '测'.repeat(60), duty: '试'.repeat(80) },
  ]));
  await writeFile(join(fixture.home, 'seats.json'), JSON.stringify({ pending, seats: {} }));
  const client = start(t, fixture);
  const opened = await client.call('open_org_pane');
  assert.ok(Buffer.byteLength(JSON.stringify(opened)) < 1024 * 1024);
  assert.equal(opened.structuredContent.graph.window, '24h');
  assert.equal(opened.structuredContent.graph.seats, undefined);
  const graph = (await client.call('org_pane_graph')).structuredContent;
  assert.equal(graph.pendingSeats.length, 4500);
  assert.ok(Buffer.byteLength(JSON.stringify(graph)) > 1024 * 1024);
});

test('saves only supported preference data atomically and reloads it across server restarts', { timeout: 5000 }, async t => {
  const fixture = sample(t);
  const { dataDir } = fixture;
  const file = join(dataDir, 'org-pane-prefs.json');
  const client = start(t, fixture);
  const prefs = {
    window: '7d', tab: 'flows', collapsedDomains: ['d-eng'],
    preferredSessions: { [BASIC_SEATS.backend]: 'backend-main' },
    customLayout: { [BASIC_SEATS.backend]: { x: 16, y: 32, w: 230, h: 56 } },
    seenReplyAt: { [BASIC_SEATS.backend]: '2026-01-26T00:00:00Z' },
  };
  const input = {
    ...prefs, extra: 'ignored',
    collapsedDomains: [...prefs.collapsedDomains, 3],
    preferredSessions: { ...prefs.preferredSessions, malformed: {} },
    customLayout: { ...prefs.customLayout, malformed: { x: '"><script>', y: 4, w: 6, h: 8 } },
  };
  assert.deepEqual((await client.call('org_pane_prefs', { action: 'set', prefs: input })).structuredContent, { prefs });
  assert.deepEqual(JSON.parse(await readFile(file, 'utf8')), prefs);
  const inode = (await stat(file)).ino;
  assert.equal((await client.call('org_pane_prefs', { action: 'set', prefs: {
    collapsedDomains: ['界'.repeat(44_000)],
  } })).isError, true);
  assert.equal((await stat(file)).ino, inode);
  assert.equal((await client.call('org_pane_prefs', { action: 'set', prefs: [] })).isError, true);
  assert.equal((await client.call('org_pane_prefs', { action: 'unknown' })).isError, true);
  assert.deepEqual((await client.call('org_pane_prefs', { action: 'get' })).structuredContent, { prefs });
  assert.deepEqual((await client.call('open_org_pane')).structuredContent.prefs, prefs);
  const updated = { ...prefs, customLayout: null };
  assert.equal((await client.call('org_pane_prefs', { action: 'set', prefs: updated })).isError, undefined);
  assert.notEqual((await stat(file)).ino, inode);
  assert.deepEqual(await readdir(dataDir), ['org-pane-prefs.json']);
  await client.stop();
  const restarted = start(t, fixture);
  assert.deepEqual((await restarted.call('org_pane_prefs', { action: 'get' })).structuredContent, { prefs: updated });
});

test('handles missing data_dir and ignores corrupt or oversized persisted preferences', { timeout: 5000 }, async t => {
  const fixture = sample(t);
  const memory = start(t, fixture, { dataDir: null });
  const prefs = { window: 'open', customLayout: null };
  assert.deepEqual((await memory.call('org_pane_prefs', { action: 'set', prefs })).structuredContent, { prefs });
  assert.deepEqual((await memory.call('open_org_pane')).structuredContent.prefs, prefs);
  await memory.stop();
  await assert.rejects(stat(fixture.dataDir), { code: 'ENOENT' });
  const client = start(t, fixture);
  const file = join(fixture.dataDir, 'org-pane-prefs.json');
  await mkdir(fixture.dataDir);
  for (const invalid of ['{', ' '.repeat(LIMIT + 1)]) {
    await writeFile(file, invalid);
    assert.deepEqual((await client.call('org_pane_prefs', { action: 'get' })).structuredContent, { prefs: {} });
  }
  const blocked = start(t, fixture, { dataDir: file });
  assert.equal((await blocked.call('org_pane_prefs', { action: 'set', prefs })).isError, true);
});

test('uses the existing read-only live conversation client', { timeout: 5000 }, async t => {
  const fixture = sample(t);
  const sid = '00000000-0000-4000-8000-000000000001';
  const registry = join(fixture.home, 'seats.json');
  const data = JSON.parse(await readFile(registry, 'utf8'));
  data.seats[BASIC_SEATS.backend].bound_sessions.push(sid);
  await writeFile(registry, JSON.stringify(data));
  const methods = [];
  const mock = createServer((req, res) => {
    req.resume();
    const method = req.url.split('/').at(-1);
    methods.push(method);
    const conversation = { id: sid, annotations: { title: 'Fixture conversation' } };
    const reply = method === 'ListConversations' ? { conversations: [] } : conversation;
    res.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify(reply));
  });
  mock.listen(0, '127.0.0.1');
  await once(mock, 'listening');
  t.after(() => {
    mock.close();
    mock.closeAllConnections();
  });
  const client = start(t, fixture, { env: {
    ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:' + mock.address().port,
    ANTIGRAVITY_CSRF_TOKEN: 'test-fixture',
  } });
  await client.call('open_org_pane');
  let session;
  for (let attempt = 0; attempt < 100; attempt++) {
    const seat = (await client.call('org_pane_seat', { id: BASIC_SEATS.backend })).structuredContent.seat;
    session = seat.sessions.find(session => session.sid === sid);
    if (session?.conversationTitle) break;
    await delay(20);
  }
  assert.equal(session?.conversationTitle, 'Fixture conversation');
  assert.deepEqual(methods, ['ListConversations', 'GetConversation']);
  assert.equal(await readFile(registry, 'utf8'), JSON.stringify(data));
});

function mountBridge(html, onSend, { readyState = 'complete' } = {}) {
  const posted = [];
  let onMessage;
  let onReady;
  const parent = { postMessage(message, origin) {
    assert.equal(origin, '*');
    const copy = structuredClone(message);
    posted.push(copy);
    queueMicrotask(() => onSend(copy, deliver));
  } };
  function deliver(message, source = parent) {
    onMessage({ source, data: { jsonrpc: '2.0', ...message } });
  }
  const window = { parent, addEventListener(type, listener) {
    assert.equal(type, 'message');
    onMessage = listener;
  } };
  const variables = new Map();
  const root = {
    dataset: {},
    style: { setProperty: (key, value) => variables.set(key, value), removeProperty: key => variables.delete(key) },
  };
  const document = {
    readyState,
    documentElement: root,
    addEventListener(type, listener, options) {
      assert.equal(type, 'DOMContentLoaded');
      assert.equal(options.once, true);
      onReady = listener;
    },
    getElementById(id) {
      assert.equal(id, 'app');
      return { offsetWidth: 960, offsetHeight: 640 };
    },
  };
  new Script(scriptSources(html)[0]).runInNewContext({
    window, document, Headers, URLSearchParams, setTimeout, clearTimeout, structuredClone, console,
  });
  return { sidecar: window.sidecar, deliver, posted, root, variables, domReady() {
    document.readyState = 'interactive';
    onReady();
  } };
}

test('iframe bridge handshakes, applies theme, uses initial data and proxies read-only calls', { timeout: 5000 }, async t => {
  const client = start(t, sample(t));
  const { structuredContent: initial } = await client.call('open_org_pane');
  initial.prefs = { window: '24h', tab: 'map' };
  const host = mountBridge(await client.html(), (message, send) => {
    if (message.method === 'ui/initialize') {
      send({ id: message.id, result: { hostContext: { theme: 'dark', styles: { variables: {
        '--color-background-primary': '#111111', '--color-text-primary': '#eeeeee',
      } } } } });
      send({ method: 'ui/notifications/tool-result', params: { structuredContent: initial } });
    } else if (message.method === 'tools/call') {
      const { name, arguments: args } = message.params;
      void client.call(name, args).then(result => send({ id: message.id, result }));
    }
  });
  const { sidecar, deliver, posted, root, variables } = host;
  await sidecar.prefsReady;
  assert.deepEqual(posted[0], {
    jsonrpc: '2.0', id: 1, method: 'ui/initialize',
    params: { protocolVersion: '2026-01-26', appInfo: APP_INFO, appCapabilities: {} },
  });
  assert.deepEqual(posted.slice(1), [
    { jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {} },
    { jsonrpc: '2.0', method: 'ui/notifications/size-changed', params: { width: 960, height: 640 } },
  ]);
  assert.equal(sidecar.isGlobalView, true);
  assert.deepEqual(sidecar.loadPrefs(), initial.prefs);
  assert.equal(root.dataset.theme, 'dark');
  assert.equal(variables.get('--background'), '#111111');
  assert.equal(variables.get('--foreground'), '#eeeeee');
  deliver({ method: 'ui/notifications/host-context-changed', params: { theme: 'light' } }, {});
  assert.equal(root.dataset.theme, 'dark');
  deliver({ method: 'ui/notifications/host-context-changed', params: { theme: 'light', styles: { variables: {
    '--background': '#ffffff',
  } } } });
  assert.equal(root.dataset.theme, 'light');
  assert.equal(variables.get('--background'), '#ffffff');
  assert.equal(variables.has('--foreground'), false);
  deliver({ id: 'host-ping', method: 'ping' });
  assert.deepEqual(posted.at(-1), { jsonrpc: '2.0', id: 'host-ping', result: {} });
  const initialResponse = await sidecar.fetch('/api/graph?window=24h');
  assert.equal(initialResponse.ok, true);
  assert.equal(initialResponse.headers.get('etag'), initial.graph.etag);
  assert.deepEqual(await initialResponse.json(), initial.graph);
  assert.equal(posted.filter(message => message.method === 'tools/call').length, 0);
  const recent = await sidecar.fetch('/api/graph?window=7d');
  assert.equal((await recent.json()).window, '7d');
  let etag = recent.headers.get('etag');
  let cached = await sidecar.fetch('/api/graph?window=7d', { headers: { 'If-None-Match': etag } });
  if (cached.status === 200) {
    etag = cached.headers.get('ETag');
    cached = await sidecar.fetch('/api/graph?window=7d', { headers: { 'If-None-Match': etag } });
  }
  assert.equal(cached.status, 304);
  assert.equal(cached.ok, false);
  assert.equal(cached.headers.get('ETag'), etag);
  const seat = await sidecar.fetch('/api/seat?id=' + encodeURIComponent(BASIC_SEATS.backend));
  assert.equal((await seat.json()).seat.id, BASIC_SEATS.backend);
  assert.equal((await sidecar.fetch('/api/seat?id=name:missing')).status, 404);
  assert.equal((await sidecar.fetch('/api/graph?window=unknown')).status, 400);
  assert.equal((await sidecar.fetch('/other')).status, 404);
  const firstSave = sidecar.savePrefs({ window: '24h', tab: 'map' });
  void sidecar.savePrefs({ window: 'open', tab: 'map' });
  void sidecar.savePrefs({ window: '7d', tab: 'flows' });
  await firstSave;
  const saves = posted.filter(message => message.params?.name === 'org_pane_prefs');
  assert.deepEqual(saves.map(message => message.params.arguments.prefs), [
    { window: '24h', tab: 'map' }, { window: '7d', tab: 'flows' },
  ]);
  assert.deepEqual((await client.call('org_pane_prefs', { action: 'get' })).structuredContent,
    { prefs: { window: '7d', tab: 'flows' } });
});

test('iframe bridge loads preferences, fetches past a summary and cancels superseded graph requests', { timeout: 5000 }, async t => {
  const client = start(t, sample(t));
  const host = mountBridge(await client.html(), (message, send) => {
    if (message.method === 'ui/initialize') {
      send({ id: message.id, result: {} });
    } else if (message.params?.name === 'org_pane_prefs') {
      send({ id: message.id, result: { structuredContent: { prefs: { window: 'open' } } } });
    }
  });
  const { sidecar, deliver, posted } = host;
  await sidecar.prefsReady;
  assert.deepEqual(sidecar.loadPrefs(), { window: 'open' });
  assert.deepEqual(posted.at(-1).params, { name: 'org_pane_prefs', arguments: { action: 'get' } });
  deliver({ method: 'ui/notifications/tool-result', params: { structuredContent: {
    graph: { window: '24h', etag: '"summary"' }, prefs: { window: '24h' },
  } } });
  assert.deepEqual(sidecar.loadPrefs(), { window: 'open' });
  const controller = new AbortController();
  const request = sidecar.fetch('/api/graph?window=24h', { signal: controller.signal });
  await setImmediate();
  const message = posted.at(-1);
  assert.deepEqual(message.params, { name: 'org_pane_graph', arguments: { window: '24h' } });
  const rejected = assert.rejects(request, { name: 'AbortError' });
  controller.abort();
  await rejected;
  assert.deepEqual(posted.at(-1), {
    jsonrpc: '2.0', method: 'notifications/cancelled', params: { requestId: message.id },
  });
  const next = sidecar.fetch('/api/graph?window=open&etag=old');
  await setImmediate();
  const current = posted.at(-1);
  deliver({ id: message.id, result: { structuredContent: { window: '24h' } } });
  deliver({ id: current.id, result: { structuredContent: { unchanged: true, etag: 'old' } } });
  const response = await next;
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { unchanged: true, etag: 'old' });
});

test('iframe bridge waits for DOM readiness and accepts late replies during initialization retries', { timeout: 5000 }, async t => {
  const html = await start(t, sample(t)).html();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const { sidecar, deliver, posted, domReady } = mountBridge(html, (message, send) => {
    if (message.method === 'tools/call') send({ id: message.id, result: { structuredContent: { prefs: {} } } });
  }, { readyState: 'loading' });
  const tick = ms => t.mock.timers.tick(ms);
  await setImmediate();
  tick(500);
  assert.deepEqual(posted, []);
  domReady();
  await setImmediate();
  assert.deepEqual(posted.map(message => message.method), ['ui/initialize']);
  tick(799);
  assert.equal(posted.length, 1);
  tick(1);
  assert.equal(posted.length, 2);
  assert.notEqual(posted[0].id, posted[1].id);
  assert.deepEqual(posted[0].params, posted[1].params);

  deliver({ id: posted[0].id, result: { protocolVersion: '2025-11-21' } });
  await sidecar.prefsReady;
  deliver({ id: posted[1].id, result: { protocolVersion: '2026-01-26' } });
  tick(10_000);
  assert.deepEqual(posted.map(message => message.method), [
    'ui/initialize', 'ui/initialize', 'ui/notifications/initialized', 'ui/notifications/size-changed', 'tools/call',
  ]);
});

test('iframe bridge stops after five retries and can reconnect on manual retry', { timeout: 5000 }, async t => {
  const html = await start(t, sample(t)).html();
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const { sidecar, deliver, posted } = mountBridge(html, (message, send) => {
    if (message.method === 'tools/call') send({ id: message.id, result: { structuredContent: { seats: [] } } });
  });
  await setImmediate();
  const tick = ms => t.mock.timers.tick(ms);
  for (const [attempt, wait] of [800, 1000, 1200, 1400, 1600, 1800].entries()) {
    tick(wait - 1);
    assert.equal(posted.length, attempt + 1);
    tick(1);
  }
  await sidecar.prefsReady;
  assert.equal(posted.length, 6);
  assert.ok(posted.every(message => message.method === 'ui/initialize'));
  assert.equal(new Set(posted.map(message => message.id)).size, 6);
  const path = '/api/graph?window=24h';
  await assert.rejects(sidecar.fetch(path), { message: '宿主未响应面板初始化请求。' });
  tick(10_000);
  assert.equal(posted.length, 6);

  sidecar.retryConnection();
  const graph = sidecar.fetch(path);
  await setImmediate();
  assert.equal(posted.length, 7);
  assert.equal(posted[6].method, 'ui/initialize');
  deliver({ id: posted[6].id, result: { protocolVersion: '2026-01-26' } });
  assert.deepEqual(await (await graph).json(), { seats: [] });
});
