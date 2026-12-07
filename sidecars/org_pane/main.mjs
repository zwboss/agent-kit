import { timingSafeEqual } from 'node:crypto';
import { readFile } from 'node:fs/promises';
import { createServer } from 'node:http';
import { resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { parseArgs } from 'node:util';
import { createConversationClient } from './conversations.mjs';
import { createBasicFixture } from './fixtures.mjs';
import { OrgPaneStore } from './store.mjs';

const LOOPBACK = '127.0.0.1';
const MAX_METADATA = 16 * 1024;
const CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors *";
const STATIC = new Map([
  ['/', ['index.html', 'text/html; charset=utf-8']],
  ['/styles.css', ['styles.css', 'text/css; charset=utf-8']],
  ['/app.js', ['app.js', 'text/javascript; charset=utf-8']],
]);
const BUSINESS = new Set(['GET /api/graph', 'GET /api/seat', 'POST /_sidecar/get-conversation-metadata']);
const MOCK_PRELOAD = String.raw`
(() => {
  const params = new URLSearchParams(window.location.search);
  const conversationId = params.get('conversationId');
  const token = params.get('token');
  function tokenFetch(input, init) {
    const request = input instanceof Request ? input : null;
    const target = new URL(request ? request.url : input, window.location.href);
    if (target.origin !== window.location.origin) return window.fetch(input, init);
    const headers = new Headers(init?.headers ?? request?.headers);
    headers.set('X-Sidecar-Token', token);
    return window.fetch(input, { ...init, headers });
  }
  window.sidecar = {
    conversationId,
    fetch: token ? tokenFetch : window.fetch.bind(window),
    ui: {
      toggleConversation(conversationId) {
        window.dispatchEvent(new CustomEvent('org-pane:mock-jump', { detail: { conversationId } }));
      }
    }
  };
})();
`;

function json(response, code, body, headers = {}) {
  response.writeHead(code, {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'private, no-cache',
    ...headers,
  });
  response.end(JSON.stringify(body));
}

function secureMatch(expected, presented) {
  if (!expected.length || typeof presented !== 'string') return false;
  const actual = Buffer.from(presented);
  return actual.length === expected.length && timingSafeEqual(expected, actual);
}

function receiveMetadata(request, response, projectId) {
  const reject = () => json(response, 413, { error: 'body_too_large' }, { Connection: 'close' });
  if (Number(request.headers['content-length']) > MAX_METADATA) {
    reject();
    return;
  }
  let bytes = 0;
  request.on('data', chunk => {
    bytes += chunk.length;
    if (bytes > MAX_METADATA && !response.writableEnded) reject();
  });
  request.on('end', () => {
    if (!response.writableEnded) json(response, 200, {
      response: { conversationMetadata: { metadata: { projectId } } },
    });
  });
}

function sameValidator(header, etag) {
  return typeof header === 'string' &&
    header.split(',').some(value => ['*', etag, 'W/' + etag].includes(value.trim()));
}

function hostPreload() {
  return readFile(new URL('./preload.js', import.meta.resolve('sidecar_sdk')));
}

export function createOrgPaneServer(options = {}) {
  const { standalone = false, synthetic = false, requireToken = true, env = process.env } = options;
  const explicitDataSource = options.store || (options.home && options.brainDir);
  const checkToken = !standalone || requireToken !== false || !explicitDataSource;
  const store = options.store ?? new OrgPaneStore(options);
  const token = Buffer.from(env.ANTIGRAVITY_SIDECAR_UI_TOKEN || '');
  const hostClient = synthetic ? null : createConversationClient({ env, fetch: options.fetch, now: options.now });
  const conversationClient = hostClient && (options.conversationClient ?? hostClient);

  async function route(request, response) {
    const [path, query = ''] = (request.url || '').split(/\?(.*)/s, 2);
    if (request.method === 'GET' && (STATIC.has(path) || path === '/preload.js')) {
      let body;
      let type;
      if (path === '/preload.js') {
        type = 'text/javascript; charset=utf-8';
        try {
          body = standalone ? MOCK_PRELOAD : await hostPreload();
        } catch {
          json(response, 503, { error: 'sidecar_sdk_preload_unavailable' });
          return;
        }
      } else {
        const [file, contentType] = STATIC.get(path);
        type = contentType;
        body = await readFile(new URL(file, import.meta.url));
      }
      response.writeHead(200, {
        'Content-Type': type,
        'Cache-Control': 'no-cache',
        'Content-Security-Policy': CSP,
        'Referrer-Policy': 'no-referrer',
        'X-Content-Type-Options': 'nosniff',
      });
      response.end(body);
      return;
    }
    if (!BUSINESS.has(request.method + ' ' + path)) {
      json(response, 404, { error: 'not_found' });
      return;
    }
    const params = new URLSearchParams(query);
    if (checkToken && !secureMatch(token, request.headers['x-sidecar-token']) &&
        !secureMatch(token, params.get('token'))) {
      json(response, 401, { error: 'unauthorized' });
      return;
    }
    if (path === '/_sidecar/get-conversation-metadata') {
      receiveMetadata(request, response, env.ANTIGRAVITY_PROJECT_ID || '');
      return;
    }
    const currentConversationId = params.get('conversationId') ?? '';
    let liveConversations;
    if (conversationClient) {
      try {
        liveConversations = await conversationClient.getConversations(store.boundConversationIds?.() ?? []);
      } catch {
        // Conversation metadata is optional. Keep serving data from disk.
      }
    }
    if (path === '/api/seat') {
      const result = store.seat(params.get('id'), { currentConversationId, liveConversations });
      if (result) json(response, 200, result);
      else json(response, 404, { error: 'not_found' });
      return;
    }
    const graph = store.graph({ window: params.get('window') ?? '24h', currentConversationId, liveConversations });
    if (!graph) {
      json(response, 400, { error: 'invalid_window' });
      return;
    }
    if (sameValidator(request.headers['if-none-match'], graph.etag)) {
      response.writeHead(304, { ETag: graph.etag, 'Cache-Control': 'private, no-cache' });
      response.end();
      return;
    }
    const body = params.get('etag') === graph.etag ? { unchanged: true, etag: graph.etag } : graph;
    json(response, 200, body, { ETag: graph.etag });
  }

  const server = createServer((request, response) => {
    request.on('error', () => response.destroy());
    route(request, response).catch(() => {
      if (!response.headersSent) json(response, 500, { error: 'internal_error' });
      else response.destroy();
    });
  });
  server.requestTimeout = 15_000;
  return server;
}

export { createOrgPaneServer as createSidecarServer };

function portNumber(value, source) {
  if (!/^\d+$/.test(value ?? '') || Number(value) > 65535) {
    throw new Error(source + ' must be an integer from 0 to 65535');
  }
  return Number(value);
}

async function main(args, env) {
  const { values } = parseArgs({
    args,
    options: {
      standalone: { type: 'boolean' },
      port: { type: 'string' },
      home: { type: 'string' },
      brain: { type: 'string' },
      fixture: { type: 'string' },
      live: { type: 'boolean' },
    },
  });
  const { standalone = false, fixture, live = false, home, brain } = values;
  if (!standalone && ['port', 'home', 'brain', 'fixture', 'live'].some(option => values[option] !== undefined)) {
    throw new Error('--port, --home, --brain, --fixture and --live require --standalone');
  }
  if (fixture !== undefined && fixture !== 'basic') throw new Error('--fixture must be basic');
  if (!standalone && !env.ANTIGRAVITY_SIDECAR_WEB_PORT) {
    throw new Error('ANTIGRAVITY_SIDECAR_WEB_PORT is required in host mode; use --standalone for local preview');
  }
  const usesLocalData = standalone && (live || home !== undefined || brain !== undefined);
  const requireToken = !standalone || usesLocalData;
  if (requireToken && !env.ANTIGRAVITY_SIDECAR_UI_TOKEN) {
    const mode = standalone ? 'standalone with --home, --brain or --live' : 'host mode';
    throw new Error('ANTIGRAVITY_SIDECAR_UI_TOKEN is required in ' + mode);
  }
  const port = standalone ? portNumber(values.port ?? '0', '--port') :
    portNumber(env.ANTIGRAVITY_SIDECAR_WEB_PORT, 'ANTIGRAVITY_SIDECAR_WEB_PORT');
  const sample = standalone && !live && (fixture || !usesLocalData) ? createBasicFixture() : null;
  if (sample) process.once('exit', sample.cleanup);
  const server = createOrgPaneServer({
    standalone, synthetic: Boolean(sample), requireToken, env,
    home: home || sample?.home, brainDir: brain || sample?.brainDir,
  });
  await new Promise((accept, reject) => {
    server.once('error', reject);
    server.listen(port, LOOPBACK, accept);
  });
  const stop = () => {
    server.close();
    server.closeAllConnections();
  };
  process.once('SIGINT', stop);
  process.once('SIGTERM', stop);
  console.log('[sidecar] listening on ' + LOOPBACK + ':' + server.address().port);
}

if (import.meta.main ?? (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href)) {
  main(process.argv.slice(2), process.env).catch(error => {
    console.error('[sidecar] ' + error.message);
    process.exitCode = 1;
  });
}
