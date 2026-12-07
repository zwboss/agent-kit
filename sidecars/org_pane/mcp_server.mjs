import { randomUUID } from 'node:crypto';
import { mkdir, open, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { parseArgs } from 'node:util';
import { createConversationClient } from './conversations.mjs';
import { OrgPaneStore } from './store.mjs';

const APP_INFO = { name: 'agent-kit-org-pane', version: '0.1.0' };
const TITLE = '窗口协作图';
const URI = 'ui://org-pane/app.html';
const MIME_TYPE = 'text/html;profile=mcp-app';
const RESOURCE = { uri: URI, name: TITLE, mimeType: MIME_TYPE, _meta: { ui: { prefersBorder: false } } };
const WINDOWS = ['24h', '7d', 'open'];
const MAX_PREFS_BYTES = 128 * 1024;
const MAX_OPEN_RESULT_BYTES = 1000 * 1024;

function inputSchema(properties = {}, required = []) {
  return { type: 'object', properties, ...(required.length ? { required } : {}), additionalProperties: false };
}

const APP_ONLY = { ui: { visibility: ['app'] } };
const TOOLS = [
  {
    name: 'open_org_pane',
    title: TITLE,
    description: 'Open the agent-kit organization chart and collaboration overview.',
    inputSchema: inputSchema(),
    _meta: {
      ui: { resourceUri: URI },
      'com.google.antigravity/ui': { entrypoints: [{ type: 'global', title: TITLE }] },
    },
  },
  {
    name: 'org_pane_graph',
    description: 'Read the organization chart and collaboration overview.',
    inputSchema: inputSchema({ window: { type: 'string', enum: WINDOWS }, etag: { type: 'string' } }),
    _meta: APP_ONLY,
  },
  {
    name: 'org_pane_seat',
    description: 'Read the details of an organization seat.',
    inputSchema: inputSchema({ id: { type: 'string' } }, ['id']),
    _meta: APP_ONLY,
  },
  {
    name: 'org_pane_prefs',
    description: 'Read or save the organization chart view preferences.',
    inputSchema: inputSchema({ action: { type: 'string', enum: ['get', 'set'] }, prefs: { type: 'object' } }, ['action']),
    _meta: APP_ONLY,
  },
];

const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);

function filterPrefs(raw) {
  if (!isObject(raw)) return {};
  const prefs = {};
  if (WINDOWS.includes(raw.window)) prefs.window = raw.window;
  if (['map', 'flows'].includes(raw.tab)) prefs.tab = raw.tab;
  if (Array.isArray(raw.collapsedDomains)) {
    prefs.collapsedDomains = raw.collapsedDomains.filter(value => typeof value === 'string');
  }
  for (const key of ['preferredSessions', 'seenReplyAt']) {
    if (isObject(raw[key])) {
      prefs[key] = Object.fromEntries(Object.entries(raw[key]).filter(([, value]) => typeof value === 'string'));
    }
  }
  if (raw.customLayout === null) prefs.customLayout = null;
  if (isObject(raw.customLayout)) {
    const fields = ['x', 'y', 'w', 'h'];
    // The existing renderer interpolates these coordinates into a style attribute.
    prefs.customLayout = Object.fromEntries(Object.entries(raw.customLayout)
      .filter(([, box]) => isObject(box) && fields.every(field => Number.isFinite(box[field])))
      .map(([id, { x, y, w, h }]) => [id, { x, y, w, h }]));
  }
  return prefs;
}

function createPrefsStore(dataDir) {
  const path = dataDir && join(dataDir, 'org-pane-prefs.json');
  let memory = {};
  return {
    async get() {
      if (!path) return memory;
      try {
        const file = await open(path, 'r');
        try {
          const stat = await file.stat();
          if (!stat.isFile() || stat.size > MAX_PREFS_BYTES) return {};
          const json = await file.readFile();
          return json.length <= MAX_PREFS_BYTES ? filterPrefs(JSON.parse(json)) : {};
        } finally {
          await file.close();
        }
      } catch (error) {
        if (error.code === 'ENOENT' || error instanceof SyntaxError) return {};
        throw error;
      }
    },
    async set(raw) {
      const prefs = filterPrefs(raw);
      const json = JSON.stringify(prefs);
      if (Buffer.byteLength(json) > MAX_PREFS_BYTES) return null;
      if (path) {
        await mkdir(dataDir, { recursive: true });
        const temp = path + '.' + randomUUID() + '.tmp';
        try {
          await writeFile(temp, json, { flag: 'wx', mode: 0o600 });
          await rename(temp, path);
        } finally {
          await rm(temp, { force: true });
        }
      } else {
        memory = prefs;
      }
      return prefs;
    },
  };
}

// Serialized into the HTML, so the bridge must use only browser built-ins and its arguments.
function connectApp(appInfo) {
  const host = window.parent;
  const send = message => host.postMessage({ jsonrpc: '2.0', ...message }, '*');
  const pending = new Map();
  const domReady = document.readyState === 'loading'
    ? new Promise(resolve => document.addEventListener('DOMContentLoaded', resolve, { once: true }))
    : Promise.resolve();
  const initializeTimeouts = [800, 1000, 1200, 1400, 1600, 1800];
  let nextId = 0;
  let connection;
  let connectionFailed = false;
  let initialGraph;
  let initialPrefs;
  let graphRequested = false;
  let prefsLoaded = false;
  let prefs = {};
  let queuedPrefs;
  let saving = false;

  function request(method, params, { signal, timeouts = [10_000], timeoutMessage = '宿主未响应数据请求。' } = {}) {
    signal?.throwIfAborted();
    return new Promise((resolve, reject) => {
      const ids = [];
      let timer;
      function finish(error, result) {
        clearTimeout(timer);
        signal?.removeEventListener('abort', abort);
        for (const id of ids) pending.delete(id);
        if (error) reject(error);
        else resolve(result);
      }
      function abort() {
        finish(signal.reason);
        send({ method: 'notifications/cancelled', params: { requestId: ids.at(-1) } });
      }
      function attempt() {
        const id = ++nextId;
        const timeout = timeouts[ids.length];
        ids.push(id);
        // Accept a late reply to any attempt until the handshake settles.
        pending.set(id, finish);
        timer = setTimeout(() => {
          if (ids.length < timeouts.length) attempt();
          else finish(new Error(timeoutMessage));
        }, timeout);
        send({ id, method, params });
      }
      signal?.addEventListener('abort', abort, { once: true });
      attempt();
    });
  }

  const themeVariables = {
    '--background': '--color-background-primary',
    '--card': '--color-background-secondary',
    '--muted': '--color-background-tertiary',
    '--foreground': '--color-text-primary',
    '--secondary-foreground': '--color-text-secondary',
    '--muted-foreground': '--color-text-tertiary',
    '--placeholder': '--color-text-disabled',
    '--border': '--color-border-primary',
    '--card-border': '--color-border-secondary',
    '--primary': '--color-text-info',
    '--primary-foreground': '--color-text-inverse',
    '--error': '--color-text-danger',
    '--font-family': '--font-sans',
    '--editor-font-family': '--font-mono',
  };

  function applyHostContext(context) {
    if (!context) return;
    const root = document.documentElement;
    if (context.theme === 'light' || context.theme === 'dark') root.dataset.theme = context.theme;
    if (!context.styles) return;
    const variables = context.styles.variables ?? {};
    for (const [target, standard] of Object.entries(themeVariables)) {
      const value = variables[standard] ?? variables[target];
      if (typeof value === 'string') root.style.setProperty(target, value);
      else root.style.removeProperty(target);
    }
  }

  window.addEventListener('message', event => {
    const message = event.data;
    if (event.source !== host || message?.jsonrpc !== '2.0') return;
    if (message.method === 'ui/notifications/host-context-changed') {
      applyHostContext(message.params);
    } else if (message.method === 'ui/notifications/tool-result') {
      const data = message.params?.structuredContent;
      if (!graphRequested && data?.graph) initialGraph = data.graph;
      if (!prefsLoaded && data?.prefs) initialPrefs = data.prefs;
    } else if (message.method && Object.hasOwn(message, 'id')) {
      const { id, method } = message;
      if (method === 'ping' || method === 'ui/resource-teardown') send({ id, result: {} });
      else send({ id, error: { code: -32601, message: 'Method not found' } });
    } else if (!message.method && (Object.hasOwn(message, 'result') || message.error)) {
      pending.get(message.id)?.(
        message.error && new Error(message.error.message || 'MCP host request failed'),
        message.result,
      );
    }
  });

  function connect() {
    connection ??= domReady.then(() => request('ui/initialize', {
      protocolVersion: '2026-01-26', appInfo, appCapabilities: {},
    }, { timeouts: initializeTimeouts, timeoutMessage: '宿主未响应面板初始化请求。' })).then(result => {
      applyHostContext(result?.hostContext);
      send({ method: 'ui/notifications/initialized', params: {} });
      const app = document.getElementById('app');
      send({ method: 'ui/notifications/size-changed', params: { width: app.offsetWidth, height: app.offsetHeight } });
    }).catch(error => {
      // Keep the failure for the first graph fetch and wait for a manual retry.
      connectionFailed = true;
      throw error;
    });
    return connection;
  }

  async function callTool(name, args, signal) {
    await connect();
    return request('tools/call', { name, arguments: args }, { signal });
  }

  function response(status, data) {
    const headers = new Headers();
    if (data?.etag) headers.set('ETag', data.etag);
    return { ok: status >= 200 && status < 300, status, headers, json: async () => data };
  }

  window.sidecar = {
    isGlobalView: true,
    retryConnection() {
      if (connectionFailed) {
        connection = undefined;
        connectionFailed = false;
      }
    },
    prefsReady: connect().then(async () => {
      if (!initialPrefs) {
        const result = await callTool('org_pane_prefs', { action: 'get' });
        prefs = result?.structuredContent?.prefs ?? initialPrefs ?? {};
      } else {
        prefs = initialPrefs;
      }
    }).catch(() => { prefs = initialPrefs ?? {}; }).finally(() => {
      prefsLoaded = true;
      initialPrefs = undefined;
    }),
    loadPrefs: () => structuredClone(prefs),
    async savePrefs(value) {
      prefs = structuredClone(value);
      queuedPrefs = prefs;
      if (saving) return;
      saving = true;
      try {
        while (queuedPrefs) {
          const snapshot = queuedPrefs;
          queuedPrefs = undefined;
          try {
            const result = await callTool('org_pane_prefs', { action: 'set', prefs: snapshot });
            if (result?.isError) throw new Error('Preferences were rejected');
          } catch {
            console.warn('Could not save organization chart preferences');
          }
        }
      } finally {
        saving = false;
      }
    },
    async fetch(url, init = {}) {
      const [path, query] = url.split('?', 2);
      const params = new URLSearchParams(query);
      const { signal } = init;
      signal?.throwIfAborted();
      if (path === '/api/seat') {
        const result = await callTool('org_pane_seat', { id: params.get('id') }, signal);
        return result.isError ? response(404, { error: 'not_found' }) : response(200, result.structuredContent);
      }
      if (path !== '/api/graph') return response(404, { error: 'not_found' });
      const graphWindow = params.get('window') ?? '24h';
      const validator = new Headers(init.headers).get('If-None-Match');
      const etag = validator || params.get('etag');
      const cached = initialGraph;
      graphRequested = true;
      initialGraph = undefined;
      if (!etag && cached?.window === graphWindow && Array.isArray(cached.seats)) return response(200, cached);
      const result = await callTool('org_pane_graph', { window: graphWindow, ...(etag ? { etag } : {}) }, signal);
      if (result.isError) {
        const message = result.content?.find(block => block.type === 'text')?.text;
        return response(400, { error: 'invalid_window', message });
      }
      const data = result.structuredContent;
      return response(validator && data.unchanged ? 304 : 200, data);
    },
  };
}

const DARK_FALLBACKS = ':root[data-theme="dark"] {' +
  '--background:#17191d;--card:#202329;--muted:#292d34;--foreground:#f0f2f5;' +
  '--secondary-foreground:#d9dde4;--muted-foreground:#a5adba;--placeholder:#818a99;' +
  '--border:#343a44;--card-border:#454d5a;--primary:#77b6ff;--primary-foreground:#10151c;--error:#f87171}';

const MCP_APP_LAYOUT = `
html, body { height: auto; min-height: 100vh; }
body { overflow: auto; }
.app { min-height: 320px; }
`;

function escapeEndTag(source, tag) {
  return source.replace(new RegExp('</' + tag, 'gi'), match => '<\\/' + match.slice(2));
}

async function readApp() {
  const [index, css, js] = await Promise.all(['index.html', 'styles.css', 'app.js']
    .map(file => readFile(new URL(file, import.meta.url), 'utf8')));
  const bridge = '(' + connectApp.toString() + ')(' + JSON.stringify(APP_INFO) + ');';
  return index
    .replace(/<script src="\/preload\.js"><\/script>/, () => '<script>\n' + escapeEndTag(bridge, 'script') + '\n</script>')
    .replace(/<link rel="stylesheet" href="\/styles\.css">/, () => '<style>\n' + escapeEndTag(css + '\n' + DARK_FALLBACKS + MCP_APP_LAYOUT, 'style') + '\n</style>')
    .replace(/<script src="\/app\.js"><\/script>/, () => '<script>\n' + escapeEndTag(js, 'script') + '\n</script>');
}

const toolResult = (structuredContent, text = 'ok') => ({ content: [{ type: 'text', text }], structuredContent });
const toolError = text => ({ content: [{ type: 'text', text }], isError: true });

class RpcError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

async function run(dataDir) {
  const store = new OrgPaneStore();
  const conversations = createConversationClient();
  const prefs = createPrefsStore(dataDir);
  const live = () => conversations?.getConversations(store.boundConversationIds());

  async function callTool(params) {
    const { name, arguments: args = {} } = params;
    const tool = TOOLS.find(tool => tool.name === name);
    if (!tool || !isObject(args)) throw new RpcError(-32602, 'Invalid tool or arguments');
    if (Object.keys(args).some(key => !Object.hasOwn(tool.inputSchema.properties, key))) {
      return toolError('Unknown tool argument');
    }
    switch (name) {
      case 'open_org_pane': {
        const graph = store.graph({ window: '24h', liveConversations: live() });
        const saved = await prefs.get();
        const text = '窗口协作图已打开。';
        const result = toolResult({ graph, prefs: saved }, text);
        if (Buffer.byteLength(JSON.stringify(result)) <= MAX_OPEN_RESULT_BYTES) return result;
        return toolResult({ graph: { window: graph.window, etag: graph.etag }, prefs: saved }, text);
      }
      case 'org_pane_graph': {
        const { window = '24h', etag } = args;
        if (!WINDOWS.includes(window) || (etag !== undefined && typeof etag !== 'string')) {
          return toolError('Invalid graph window or ETag');
        }
        const graph = store.graph({ window, liveConversations: live() });
        return toolResult(etag === graph.etag ? { unchanged: true, etag } : graph);
      }
      case 'org_pane_seat': {
        if (typeof args.id !== 'string') return toolError('A seat ID is required');
        const detail = store.seat(args.id, { liveConversations: live() });
        return detail ? toolResult(detail) : toolError('Seat not found');
      }
      case 'org_pane_prefs': {
        try {
          if (args.action === 'get') return toolResult({ prefs: await prefs.get() });
          if (args.action !== 'set' || !isObject(args.prefs)) return toolError('Invalid preferences request');
          const saved = await prefs.set(args.prefs);
          return saved === null ? toolError('Preferences exceed 128 KiB') : toolResult({ prefs: saved });
        } catch {
          return toolError('Could not access preferences');
        }
      }
    }
  }

  async function dispatch(method, params) {
    if (params !== undefined && !isObject(params)) throw new RpcError(-32602, 'Invalid params');
    switch (method) {
      case 'initialize':
        return {
          protocolVersion: typeof params?.protocolVersion === 'string' ? params.protocolVersion : '2025-03-26',
          capabilities: { tools: {}, resources: {} },
          serverInfo: APP_INFO,
        };
      case 'ping': return {};
      case 'tools/list': return { tools: TOOLS };
      case 'tools/call': return callTool(params ?? {});
      case 'resources/list': return { resources: [RESOURCE] };
      case 'resources/read':
        if (params?.uri !== URI) throw new RpcError(-32002, 'Resource not found');
        return { contents: [{ uri: URI, mimeType: MIME_TYPE, text: await readApp() }] };
      default: throw new RpcError(-32601, 'Method not found');
    }
  }

  const send = message => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n');
  for await (const line of createInterface({ input: process.stdin, crlfDelay: Infinity })) {
    if (!line.trim()) continue;
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      send({ id: null, error: { code: -32700, message: 'Parse error' } });
      continue;
    }
    const id = message?.id;
    const validId = id === undefined || typeof id === 'string' || typeof id === 'number';
    if (message?.jsonrpc !== '2.0' || typeof message.method !== 'string' || !validId) {
      send({ id: validId ? id ?? null : null, error: { code: -32600, message: 'Invalid request' } });
      continue;
    }
    if (id === undefined) continue; // Notifications never receive responses.
    try {
      send({ id, result: await dispatch(message.method, message.params) });
    } catch (error) {
      const detail = error instanceof RpcError ? { code: error.code, message: error.message } :
        { code: -32603, message: 'Internal error' };
      send({ id, error: detail });
    }
  }
}

try {
  const { values } = parseArgs({ options: { data_dir: { type: 'string' } } });
  await run(values.data_dir);
} catch {
  console.error('[org-pane] MCP server failed');
  process.exitCode = 1;
}
