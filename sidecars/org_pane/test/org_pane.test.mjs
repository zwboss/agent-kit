import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { once } from 'node:events';
import {
  existsSync, lstatSync, mkdirSync, readFileSync, readdirSync, readlinkSync, renameSync,
  symlinkSync, utimesSync, writeFileSync,
} from 'node:fs';
import { Agent, createServer, request } from 'node:http';
import { join } from 'node:path';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { runInNewContext } from 'node:vm';
import { BASIC_SEATS as ids, createBasicFixture, sessionFile } from '../fixtures.mjs';
import { createConversationClient } from '../conversations.mjs';
import { createOrgPaneServer, createSidecarServer } from '../main.mjs';
import { OrgPaneStore, brainDirectory, parseTodos, seatKey } from '../store.mjs';

const SIDE_CAR = fileURLToPath(new URL('../main.mjs', import.meta.url));
const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;
const now = Date.parse('2026-12-04T00:02:00Z');
const iso = time => new Date(time).toISOString();
const fixtureSid = n => '00000000-0000-0000-0000-' + String(n).padStart(12, '0');
const conversationService = '/product.v1.ConversationService/';
const cleanEnv = Object.fromEntries(Object.entries(process.env).filter(([name]) =>
  !name.startsWith('ANTIGRAVITY_') && !['AGENT_KIT_HOME', 'NODE_OPTIONS'].includes(name)));

function sample(t) {
  const f = createBasicFixture({ now });
  t.after(f.cleanup);
  return f;
}

function store(f, clock = () => now) {
  return new OrgPaneStore({ home: f.home, brainDir: f.brainDir, now: clock });
}

function findSeat(graph, id) {
  const seat = graph.seats.find(candidate => candidate.id === id);
  assert.ok(seat, id);
  return seat;
}

function persisted(f, name) {
  return JSON.parse(readFileSync(join(f.home, name), 'utf8'));
}

function imageOfTree(root) {
  return readdirSync(root).sort().map(name => {
    const path = join(root, name);
    const stat = lstatSync(path);
    const content = stat.isDirectory() ? imageOfTree(path) :
      stat.isSymbolicLink() ? readlinkSync(path) : createHash('sha256').update(readFileSync(path)).digest('hex');
    return [name, stat.mode, stat.ino, stat.size, stat.mtimeMs, content];
  });
}

async function listen(t, server) {
  t.after(() => new Promise(resolve => {
    server.close(resolve);
    server.closeAllConnections();
  }));
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  return 'http://127.0.0.1:' + server.address().port;
}

function serve(t, options) {
  return listen(t, createSidecarServer({ env: {}, ...options }));
}

async function eventually(read, matches) {
  const deadline = performance.now() + 3000;
  do {
    const result = await read();
    if (matches(result)) return result;
    await delay(15);
  } while (performance.now() < deadline);
  assert.fail('Expected live conversation data did not arrive');
}

async function runCli(t, args, env = cleanEnv) {
  const child = spawn(process.execPath, args, { env, stdio: ['ignore', 'pipe', 'pipe'] });
  const exited = once(child, 'exit');
  t.after(async () => {
    if (child.exitCode === null && child.signalCode === null) child.kill('SIGTERM');
    await exited;
  });
  let stdout = '';
  let stderr = '';
  child.stderr.setEncoding('utf8').on('data', chunk => { stderr += chunk; });
  const startup = new Promise(resolve => {
    child.stdout.setEncoding('utf8').on('data', chunk => {
      stdout += chunk;
      const port = /\[sidecar\] listening on 127\.0\.0\.1:(\d+)/.exec(stdout)?.[1];
      if (port) resolve('http://127.0.0.1:' + port);
    });
  });
  const url = await Promise.race([startup, exited.then(([code]) => {
    throw new Error('Sidecar exited before listening (' + code + '): ' + stderr);
  })]);
  return { url, child, exited };
}

test('manifest and package declare a read-only host pane with no npm dependencies', () => {
  const read = name => JSON.parse(readFileSync(new URL('../' + name, import.meta.url), 'utf8'));
  assert.deepEqual(read('sidecar.json'), {
    command: 'node', args: ['main.mjs'], restart_policy: 'always',
    display_name: '窗口协作图', description: '查看 agent-kit 席位架构、协作关系并一键跳转 Antigravity 对话窗口',
    has_web_ui: true, agent_permissions: { allows_user_interactions: false },
    ui_config: {
      display_name: '窗口协作图',
      views: [{ path: '/', entrypoint: 'SIDECAR_UI_ENTRYPOINT_AUX_PANE', title: '窗口协作图' }],
    },
  });
  assert.deepEqual(read('package.json'), {
    name: 'agent-kit-org-pane', version: '1.0.0', type: 'module', private: true,
  });
});

test('registry yields all roles, two domains and independent pending seats', t => {
  const graph = store(sample(t)).graph();
  assert.equal(graph.seats.length, 9);
  assert.equal(graph.governanceSeatId, ids.governance);
  assert.equal(graph.journalSeatId, ids.journal);
  assert.equal(findSeat(graph, ids.orphan).role, 'orphan');
  assert.equal(findSeat(graph, ids.direct).role, 'direct');
  assert.equal(findSeat(graph, ids.backend).role, 'work');
  assert.equal(findSeat(graph, ids.engineering).role, 'lead');
  assert.equal(findSeat(graph, ids.journal).role, 'journal');
  assert.equal(findSeat(graph, ids.governance).role, 'governance');
  assert.deepEqual(graph.pendingSeats.map(seat => seat.id), ['name:数据']);
  assert.deepEqual(graph.domains, [
    { id: 'd-eng', leadSeatId: ids.engineering, childSeatIds: [ids.frontend, ids.backend] },
    { id: 'd-product', leadSeatId: ids.product, childSeatIds: [ids.research] },
  ]);
  assert.equal(graph.structuralEdges.length, 7);
  assert.deepEqual(new Set(graph.structuralEdges.map(e => e.kind)), new Set(['govern', 'domain', 'direct', 'review']));
  assert.ok(graph.structuralEdges.every(edge => edge.from !== ids.orphan && edge.to !== ids.orphan));
});

test('policy override, deterministic reviewer, import warning and cyclic renames', t => {
  const f = sample(t);
  const raw = persisted(f, 'seats.json');
  raw.seats['name:a-journal'] = { tags: ['journal'] };
  raw.seats['name:b-journal'] = { tags: ['journal'] };
  raw.renamed['name:cycle-a'] = 'name:cycle-b';
  raw.renamed['name:cycle-b'] = 'name:cycle-a';
  f.writeHome('seats.json', raw);
  f.writeHome('policy.json', { governance_seat: '值班', seat_registry_import: { source: '/unavailable' } });
  const graph = store(f).graph();
  assert.equal(graph.governanceSeatId, ids.direct);
  assert.equal(graph.journalSeatId, 'name:a-journal');
  assert.equal(findSeat(graph, 'name:b-journal').role, 'direct');
  assert.deepEqual(graph.warnings.sort(), ['cyclic_seat_rename', 'imported_registry_not_merged']);
});

test('a policy-only governance seat can route work while details require registration', t => {
  const f = sample(t);
  f.writeHome('policy.json', { governance_seat: '虚拟总控' });
  const instance = store(f);
  const graph = instance.graph();
  const seat = findSeat(graph, 'name:虚拟总控');
  assert.equal(seat.role, 'governance');
  assert.equal(seat.registered, false);
  assert.equal(graph.journalSeatId, ids.journal);
  assert.ok(graph.structuralEdges.some(edge => edge.from === seat.id && edge.kind === 'review'));
  assert.equal(instance.seat(seat.id), null);
});

test('missing or corrupt registry yields an empty graph and warning', t => {
  const f = sample(t);
  const instance = new OrgPaneStore({ home: join(f.root, 'missing'), brainDir: f.brainDir });
  assert.deepEqual(instance.graph().warnings, ['seats_json_missing']);
  assert.equal(existsSync(join(f.root, 'missing')), false);
  f.writeHome('seats.json', '{ this is not JSON');
  const graph = store(f).graph();
  assert.deepEqual(graph.warnings, ['seats_json_invalid']);
  assert.deepEqual(graph.seats, []);
});

test('seat keys, todo grammar, and brain directory option follow existing layouts', t => {
  const f = sample(t);
  const name = '模块 2.0/日报_β';
  const digest = key => createHash('sha1').update(key).digest('hex');
  assert.equal(seatKey('name:' + name), '模块-2-0-日报_β-' + digest(name).slice(0, 4));
  assert.equal(seatKey('name:!!!'), 'seat-' + digest('!!!').slice(0, 4));
  const alias = join(f.root, 'alias');
  symlinkSync(f.home, alias);
  assert.equal(seatKey('dir:' + alias), seatKey('dir:' + f.home));
  const branch = join(f.root, 'sidecar_data', 'plugin', 'pane');
  assert.equal(brainDirectory({ env: { ANTIGRAVITY_EXECUTABLE_DATA_DIR: branch } }), f.brainDir);
  const missingBranch = join(f.root, 'missing', 'sidecar_data', 'plugin');
  assert.equal(brainDirectory({ env: { ANTIGRAVITY_EXECUTABLE_DATA_DIR: missingBranch } }), join(f.root, 'missing', 'brain'));
  assert.equal(brainDirectory({ brainDir: 'override', env: { ANTIGRAVITY_EXECUTABLE_DATA_DIR: branch } }), 'override');
  const text = [
    '- [ ] first ', '  verify: node --test', '  open-if: changes', '  due: 2026-12-04', '  waiting: result',
    '  after: eventual', '', '- [x] completed', '  verify: ignored', '- [ ] second', 'line', '  due: ignored',
  ].join('\r\n');
  assert.deepEqual(parseTodos('todo.md', text), [
    { title: 'first', line: 1, file: 'todo.md', verify: 'node --test', open_if: 'changes',
      due: '2026-12-04', waiting: 'result', after: 'eventual' },
    { title: 'second', line: 10, file: 'todo.md' },
  ]);
  assert.equal(store(f).seat(ids.backend).todos[0].file, 'seats/legacy-backend-folder/todo.md');
});

test('session ownership, skip filters, jumpability, current preference and stable sorting', t => {
  const f = sample(t);
  const raw = persisted(f, 'seats.json');
  raw.seats[ids.backend].sessions.push('gov-main', 'eng-main', 'ephemeral', 'no-record',
    'recent-z', 'recent-a', 'unknown-bound', 'with-logs', '../escape', 'own-native');
  raw.seats[ids.backend].bound_sessions.push('unknown-bound', 'ephemeral');
  f.writeHome('seats.json', raw);
  f.writeSession('gov-main', ids.backend, { touched: (now - MINUTE) / 1000 });
  f.writeSession('ephemeral', ids.backend, { ephemeral: true });
  f.writeSession('recent-z', ids.backend, { harness: 'codex', touched: now / 1000 });
  f.writeSession('recent-a', ids.backend, { harness: 'codex', touched: now / 1000 });
  f.writeSession('with-logs', ids.backend);
  f.writeSession('backend-history', ids.backend, { harness: 'codex', touched: (now - MINUTE) / 1000 });
  f.writeTranscript('backend-history', [{ type: 'USER_INPUT' }], now);
  f.writeTranscript('own-native', [{ type: 'PLANNER_RESPONSE' }], now);
  mkdirSync(join(f.brainDir, 'with-logs', '.system_generated', 'logs'), { recursive: true });
  f.writeHome('state/sessions/' + sessionFile('forged-name'), { sid: 'forged-sid', seat: ids.backend });
  f.writeHome('state/sessions/agents/' + sessionFile('nested'), { sid: 'nested', seat: ids.backend });
  const instance = store(f);
  const graph = instance.graph({ currentConversationId: 'backend-history' });
  const backend = findSeat(graph, ids.backend);
  assert.equal(backend.isCurrent, true);
  assert.equal(backend.sessions[0].sid, 'backend-history');
  assert.equal(backend.sessions[0].canJump, false);
  assert.equal(backend.primarySession.sid, 'backend-main');
  assert.equal(backend.sessions.find(session => session.sid === 'unknown-bound').canJump, false);
  assert.equal(backend.sessions.find(session => session.sid === 'no-record').harness, 'unknown');
  assert.equal(backend.sessions.find(session => session.sid === 'with-logs').canJump, true);
  assert.equal(backend.sessions.find(session => session.sid === 'own-native').harness, 'antigravity');
  assert.deepEqual(backend.sessions.filter(s => s.sid.startsWith('recent-')).map(s => s.sid), ['recent-a', 'recent-z']);
  for (const sid of ['gov-main', 'eng-main', 'ephemeral', 'forged-sid', 'nested', '../escape']) {
    assert.ok(!backend.sessions.some(session => session.sid === sid), sid);
  }
  assert.equal(findSeat(graph, ids.governance).primarySession.sid, 'gov-main');
  assert.equal(findSeat(graph, ids.engineering).primarySession.sid, 'eng-main');
  assert.equal(findSeat(graph, ids.engineering).primarySession.canJump, true);
  assert.equal(findSeat(instance.graph({ currentConversationId: 'backend' }), ids.backend).isCurrent, false);
});

test('an empty bound UUID can jump and an explicitly reported Codex UUID cannot', t => {
  const f = sample(t);
  const nativeSid = fixtureSid(1);
  const codexSid = fixtureSid(2);
  const unboundSid = fixtureSid(3);
  const seatId = 'name:sample';
  f.writeHome('seats.json', { seats: {
    [seatId]: { name: 'Sample seat', bound_sessions: [nativeSid, codexSid], sessions: [unboundSid] },
  } });
  f.writeSession(codexSid, seatId, { harness: 'codex' });
  assert.equal(existsSync(join(f.home, 'state', 'sessions', sessionFile(nativeSid))), false);
  assert.equal(existsSync(join(f.brainDir, nativeSid)), false);
  const instance = store(f);
  const seat = findSeat(instance.graph({ currentConversationId: codexSid }), seatId);
  const bySid = new Map(seat.sessions.map(session => [session.sid, session]));
  assert.equal(bySid.get(nativeSid).harness, 'antigravity');
  assert.equal(bySid.get(nativeSid).canJump, true);
  assert.equal(bySid.get(codexSid).harness, 'codex');
  assert.equal(bySid.get(codexSid).canJump, false);
  assert.equal(bySid.get(unboundSid).harness, 'unknown');
  assert.equal(bySid.get(unboundSid).canJump, false);
  assert.equal(seat.primarySession.sid, nativeSid);
});

test('only a single jumpable conversation title replaces the seat name', t => {
  const f = sample(t);
  const seatId = 'name:sample';
  const first = fixtureSid(1);
  const second = fixtureSid(2);
  const entry = { name: 'Sample seat', bound_sessions: [first], sessions: ['legacy-session'] };
  f.writeHome('seats.json', { seats: { [seatId]: entry } });
  f.writeSession('legacy-session', seatId, { harness: 'codex' });
  const instance = store(f);
  const liveConversations = new Map([
    [first, { title: 'Renamed conversation', summary: 'Automatic summary' }],
    [second, { title: 'Other conversation' }],
  ]);
  const renamed = findSeat(instance.graph({ liveConversations }), seatId);
  assert.equal(renamed.name, 'Renamed conversation');
  assert.equal(renamed.registryName, 'Sample seat');
  assert.equal(renamed.conversationTitle, 'Renamed conversation');
  assert.equal(renamed.primarySession.conversationTitle, 'Renamed conversation');
  assert.deepEqual(instance.seat(seatId, { liveConversations }).seat, renamed);

  entry.bound_sessions.push(second);
  f.writeHome('seats.json', { seats: { [seatId]: entry } }, now + 1);
  const multi = findSeat(instance.graph({ liveConversations, currentConversationId: second }), seatId);
  assert.equal(multi.name, 'Sample seat');
  assert.equal(multi.registryName, 'Sample seat');
  assert.equal(multi.conversationTitle, 'Other conversation');
  assert.equal(multi.sessions.find(session => session.sid === first).conversationTitle, 'Renamed conversation');
  assert.equal(instance.seat(seatId).seat.conversationTitle, '');
});

test('live running overrides a previous error, idle keeps errors and pause always takes priority', t => {
  const f = sample(t);
  const seatId = 'name:sample';
  const sid = 'live-session';
  f.writeHome('seats.json', { seats: { [seatId]: { name: 'Sample seat', sessions: [sid] } } });
  const instance = store(f);
  const live = { title: '', summary: 'Automatic summary', runState: 'RUN_STATE_RUNNING', updateTime: now };
  const options = { liveConversations: new Map([[sid, live]]) };
  const seat = () => instance.seat(seatId, options).seat;
  const running = seat();
  assert.equal(running.name, 'Sample seat');
  assert.equal(running.primarySession.harness, 'antigravity');
  assert.equal(running.primarySession.canJump, true);
  assert.equal(running.status, 'working');
  assert.equal(running.lastActiveAt, iso(now));

  f.writeSession(sid, seatId, { harness: '' });
  f.writeTranscript(sid, [{ type: 'PLANNER_RESPONSE' }], now - MINUTE);
  assert.equal(seat().status, 'working');
  live.runState = 'RUN_STATE_IDLE';
  assert.equal(seat().status, 'waiting');
  live.updateTime = 'invalid timestamp';
  assert.equal(seat().lastActiveAt, iso(now - MINUTE));
  f.writeTranscript(sid, [{ type: 'ERROR_MESSAGE' }], now);
  assert.equal(seat().status, 'error');
  live.runState = 'RUN_STATE_RUNNING';
  live.updateTime = now + 1;
  assert.equal(seat().status, 'working');
  f.writeHome('state/paused.json', { sessions: [sid] }, now + 1);
  assert.equal(seat().status, 'paused');
});

test('idle overrides unfinished transcript and journal activity without inventing a reply', t => {
  const f = sample(t);
  const instance = store(f);
  const live = { runState: 'RUN_STATE_IDLE', updateTime: now };
  const liveConversations = new Map([['backend-main', live], ['frontend-main', live]]);
  const graph = instance.graph({ liveConversations });
  for (const id of [ids.backend, ids.frontend]) {
    assert.equal(instance.seat(id).seat.status, 'working');
    const seat = findSeat(graph, id);
    assert.equal(seat.status, 'waiting');
    assert.equal(seat.lastReplyAt, null);
    assert.equal(seat.turnEnded, false);
  }
  live.runState = 'RUN_STATE_CANCELLING';
  assert.equal(instance.seat(ids.backend, { liveConversations }).seat.status, 'working');
});

test('forced refresh shares requests, falls back to observation time and preserves replies across cancellation', async t => {
  const f = sample(t);
  const sid = fixtureSid(1);
  const id = 'name:sample';
  f.writeHome('seats.json', { seats: { [id]: { name: 'Sample', bound_sessions: [sid] } } });
  let clock = now;
  let updateTime;
  let runState = 'RUN_STATE_RUNNING';
  let calls = 0;
  const client = createConversationClient({
    env: { ANTIGRAVITY_LS_ADDRESS: 'localhost:1234', ANTIGRAVITY_CSRF_TOKEN: 'test' },
    now: () => clock,
    fetch: async () => {
      calls++;
      return Response.json({ conversations: [{ id: sid, state: { runState, updateTime } }] });
    },
  });
  const instance = store(f, () => clock);
  const check = async (status, stamp) => {
    const pending = client.refreshNow([sid]);
    assert.equal(client.refreshNow([sid]), pending);
    assert.equal(client.refreshIfStale([sid]), pending);
    await pending;
    const liveConversations = client.getConversations([sid]);
    assert.equal(liveConversations.get(sid).completedAt, stamp);
    const graph = findSeat(instance.graph({ liveConversations }), id);
    assert.deepEqual(instance.seat(id, { liveConversations }).seat, graph);
    for (const view of [graph, graph.primarySession]) {
      assert.equal(view.status, status);
      assert.equal(view.turnEnded, status === 'waiting');
      assert.equal(view.lastReplyAt, stamp ? iso(stamp) : null);
    }
  };
  await check('working', 0);
  assert.equal(calls, 1);
  runState = 'RUN_STATE_IDLE';
  await check('waiting', now);
  clock += 100;
  await check('waiting', now);
  f.writeTranscript(sid, [{ type: 'USER_INPUT' }], clock);
  runState = 'RUN_STATE_RUNNING';
  await check('working', now);
  runState = 'RUN_STATE_CANCELLING';
  await check('working', now);
  runState = 'RUN_STATE_IDLE';
  updateTime = iso(clock + 50);
  await check('waiting', now);
  assert.equal(calls, 6);
});

test('late idle observations cannot move a read transcript reply forward or relight its dot', async t => {
  const f = sample(t);
  const sid = 'gov-main';
  const replyAt = now - 2000;
  f.writeTranscript(sid, [{ type: 'PLANNER_RESPONSE', completed_at: iso(replyAt) }], replyAt);
  const instance = store(f);
  let runState = 'RUN_STATE_RUNNING';
  const client = createConversationClient({
    env: { ANTIGRAVITY_LS_ADDRESS: 'localhost:1234', ANTIGRAVITY_CSRF_TOKEN: 'test' },
    now: () => now,
    fetch: async () => Response.json({ conversations: [{
      id: sid, state: { runState, updateTime: iso(replyAt + 200) },
    }] }),
  });
  const storage = new Map();
  const viewer = await paneWindow(t, { storage, conversationId: sid });
  viewer.document.focused = true;
  const running = await client.refreshNow();
  await viewer.push(instance.seat(ids.governance, { currentConversationId: sid, liveConversations: running }).seat);
  const observer = await paneWindow(t, { storage });
  runState = 'RUN_STATE_IDLE';
  const liveConversations = await client.refreshNow();
  assert.equal(liveConversations.get(sid).completedAt, replyAt + 200);
  const seat = findSeat(instance.graph({ liveConversations }), ids.governance);
  assert.equal(seat.lastReplyAt, iso(replyAt));
  assert.equal(seat.primarySession.lastReplyAt, iso(replyAt));
  await observer.push({ ...seat, role: 'direct' });
  assert.match(observer.html(), /seat-card/);
  assert.doesNotMatch(observer.html(), /unread-reply-dot|已回复/);
  f.writeTranscript(sid, [{ type: 'PLANNER_RESPONSE', completed_at: iso(now) }], now);
  await observer.push({ ...instance.seat(ids.governance, { liveConversations }).seat, role: 'direct' });
  assert.match(observer.html(), /unread-reply-dot/);
});

test('cancelling an unfinished first turn does not produce a reply', async t => {
  const instance = store(sample(t));
  const sid = 'backend-main';
  let runState;
  const client = createConversationClient({
    env: { ANTIGRAVITY_LS_ADDRESS: 'localhost:1234', ANTIGRAVITY_CSRF_TOKEN: 'test' },
    now: () => now,
    fetch: async () => Response.json({ conversations: [{ id: sid, state: { runState, updateTime: iso(now) } }] }),
  });
  for (runState of ['RUN_STATE_RUNNING', 'RUN_STATE_CANCELLING', 'RUN_STATE_IDLE']) {
    const liveConversations = await client.refreshNow();
    assert.equal(liveConversations.get(sid).completedAt, 0);
    const seat = instance.seat(ids.backend, { liveConversations }).seat;
    assert.equal(seat.lastReplyAt, null);
    assert.equal(seat.turnEnded, false);
    assert.equal(seat.status, runState === 'RUN_STATE_IDLE' ? 'waiting' : 'working');
  }
});

test('failed refreshes keep live state for 30 seconds, then fall back to disk until recovery', async t => {
  const instance = store(sample(t));
  let clock = now;
  let offline = false;
  const client = createConversationClient({
    env: { ANTIGRAVITY_LS_ADDRESS: 'localhost:1234', ANTIGRAVITY_CSRF_TOKEN: 'test' },
    now: () => clock,
    fetch: async () => {
      if (offline) throw new Error('offline');
      return Response.json({ conversations: [
        { id: 'backend-main', state: { runState: 'RUN_STATE_IDLE' } },
        { id: 'gov-main', state: { runState: 'RUN_STATE_RUNNING' } },
      ] });
    },
  });
  const statuses = liveConversations => {
    const graph = instance.graph({ liveConversations });
    return [ids.backend, ids.governance].map(id => findSeat(graph, id).status);
  };
  const live = ['waiting', 'working'];
  assert.deepEqual(statuses(await client.refreshNow()), live);
  offline = true;
  clock += 15_000;
  assert.deepEqual(statuses(await client.refreshNow()), live);
  clock += 15_000;
  assert.deepEqual(statuses(await client.refreshNow()), live);
  clock++;
  assert.equal(client.getConversations().size, 0);
  assert.deepEqual(statuses(await client.refreshNow()), ['working', 'waiting']);
  offline = false;
  assert.deepEqual(statuses(await client.refreshNow()), live);
});

test('a successful list cannot extend a failing supplemental conversation indefinitely', async () => {
  const sid = fixtureSid(1);
  let clock = now;
  const client = createConversationClient({
    env: { ANTIGRAVITY_LS_ADDRESS: 'localhost:1234', ANTIGRAVITY_CSRF_TOKEN: 'test' },
    now: () => clock,
    fetch: async url => {
      if (url.endsWith('ListConversations')) return Response.json({ conversations: [{ id: 'listed' }] });
      if (clock > now) throw new Error('lookup unavailable');
      return Response.json({ id: sid, state: { runState: 'RUN_STATE_RUNNING' } });
    },
  });
  assert.equal((await client.refreshNow([sid])).size, 2);
  clock += 30_000;
  assert.equal((await client.refreshNow([sid])).size, 2);
  clock++;
  assert.deepEqual([...(await client.refreshNow([sid])).keys()], ['listed']);
});

test('joint status gives pause scope, explicit errors and no false working journal dot', t => {
  const f = sample(t);
  const instance = store(f);
  const graph = instance.graph();
  assert.equal(findSeat(graph, ids.backend).status, 'working');
  assert.equal(findSeat(graph, ids.backend).statusDetail.pausedScope, 'partial');
  assert.equal(findSeat(graph, ids.frontend).status, 'working');
  assert.equal(findSeat(graph, ids.journal).status, 'waiting');
  assert.equal(findSeat(graph, ids.research).status, 'error');
  assert.equal(findSeat(graph, ids.product).status, 'paused');
  assert.equal(findSeat(graph, ids.product).statusDetail.pausedScope, 'project');
  assert.equal(findSeat(graph, ids.direct).status, 'waiting');
  assert.equal(findSeat(graph, ids.orphan).status, 'unbound');
  f.writeHome('state/paused.json', { all: true }, now + 10);
  assert.equal(findSeat(instance.graph(), ids.backend).statusDetail.pausedScope, 'all');
  assert.equal(findSeat(instance.graph(), ids.backend).status, 'paused');
});

test('bound sessions alone determine seat status despite unbound errors or work', t => {
  const f = sample(t);
  const id = 'name:sample';
  f.writeHome('seats.json', { seats: { [id]: { bound_sessions: ['main'] } } });
  f.writeSession('child', id);
  const instance = store(f);
  const seat = () => instance.seat(id).seat;
  f.writeTranscript('main', [{ type: 'PLANNER_RESPONSE' }], now - MINUTE);
  for (const at of [now - DAY, now]) {
    f.writeTranscript('child', [{ type: 'ERROR_MESSAGE' }], at);
    const view = seat();
    assert.deepEqual(view.sessions.map(s => [s.bound, s.status]), [[true, 'waiting'], [false, 'error']]);
    assert.equal(view.status, 'waiting');
  }
  const childActiveAt = now + 1000;
  f.writeTranscript('child', [{ type: 'USER_INPUT' }], childActiveAt);
  assert.equal(seat().sessions[1].status, 'working');
  assert.equal(seat().status, 'waiting');
  assert.equal(seat().lastActiveAt, iso(childActiveAt));

  f.writeTranscript('main', [{ type: 'ERROR_MESSAGE' }], now);
  assert.equal(seat().status, 'error');
  f.writeHome('state/paused.json', { sessions: ['main'] }, now + 2000);
  assert.equal(seat().status, 'paused');
});

test('without bindings only the latest activity reports errors and working takes priority', t => {
  const f = sample(t);
  const id = 'name:sample';
  f.writeHome('seats.json', { seats: { [id]: { sessions: ['first', 'second'] } } });
  const instance = store(f);
  const seat = () => instance.seat(id, { currentConversationId: 'first' }).seat;
  f.writeTranscript('first', [{ type: 'ERROR_MESSAGE' }], now - DAY);
  f.writeTranscript('second', [{ type: 'PLANNER_RESPONSE' }], now - MINUTE);
  assert.equal(seat().status, 'waiting');

  f.writeTranscript('first', [{ type: 'ERROR_MESSAGE' }], now);
  assert.equal(seat().status, 'error');
  f.writeTranscript('second', [{ type: 'USER_INPUT' }], now - 1000);
  assert.equal(seat().status, 'working');
});

test('transcript tail expands to find boundaries, stays bounded and matches the wait result', t => {
  const f = sample(t);
  const instance = store(f);
  const backend = () => findSeat(instance.graph(), ids.backend);
  const state = () => backend().status;
  const call = { type: 'PLANNER_RESPONSE', tool_calls: [
    { name: 'swarm_wait', id: 'wait' }, { name: 'unrelated', id: 'other' },
  ] };
  const unrelated = { type: 'GENERIC', tool_call_id: 'other', status: 'DONE' };
  const result = { type: 'GENERIC', tool_call_id: 'wait', status: 'DONE',
    updated_at: iso(now - 1000), created_at: iso(now - 2000) };
  const system = { type: 'SYSTEM_MESSAGE', content: 'x'.repeat(700) };
  const padding = n => Array.from({ length: n }, () => system);
  f.writeTranscript('backend-main', [call, unrelated, ...padding(110)], now);
  assert.equal(state(), 'working');
  f.writeTranscript('backend-main', [call, unrelated, ...padding(110), result], now + 1);
  assert.equal(state(), 'waiting');
  assert.equal(backend().primarySession.lastReplyAt, result.updated_at);
  assert.equal(backend().lastReplyAt, result.updated_at);
  f.writeTranscript('backend-main', [call, ...padding(400), result], now + 2);
  assert.equal(state(), 'working');
  f.writeTranscript('backend-main', [call, result, { type: 'USER_INPUT' }], now + 3);
  assert.equal(state(), 'working');
  f.writeTranscript('backend-main', [call, result, { type: 'PLANNER_RESPONSE', tool_calls: '[]' }], now + 4);
  assert.equal(state(), 'waiting');
  f.writeTranscript('backend-main', [
    { type: 'PLANNER_RESPONSE', tool_calls: [{ name: 'mcp__swarm__swarm_wait' }] },
    { type: 'GENERIC', status: 'DONE' },
  ], now + 5);
  assert.equal(state(), 'waiting');
  assert.equal(backend().primarySession.turnEnded, true);
  assert.equal(backend().lastReplyAt, iso(now + 5));
});

test('graph and seat API expose reply completion and keep its timestamp during the next turn', async t => {
  const f = sample(t);
  const url = await serve(t, { standalone: true, requireToken: false, store: store(f) });
  const reply = { type: 'PLANNER_RESPONSE', completed_at: iso(now - 1000),
    updated_at: iso(now - 500), created_at: iso(now - 2000), timestamp: now };
  const steps = [{ type: 'USER_INPUT' }, reply];
  const assertReplyState = async (status, turnEnded) => {
    const graphResponse = await fetch(url + '/api/graph');
    assert.equal(graphResponse.status, 200);
    const detailResponse = await fetch(url + '/api/seat?id=' + encodeURIComponent(ids.backend));
    assert.equal(detailResponse.status, 200);
    const graphSeat = findSeat(await graphResponse.json(), ids.backend);
    const { seat: detailSeat } = await detailResponse.json();
    for (const seat of [graphSeat, detailSeat]) {
      const session = seat.sessions.find(item => item.sid === 'backend-main');
      for (const view of [seat, session]) {
        assert.equal(view.status, status);
        assert.equal(view.turnEnded, turnEnded);
        assert.equal(view.lastReplyAt, reply.completed_at);
      }
    }
  };

  f.writeTranscript('backend-main', steps, now - 500);
  await assertReplyState('waiting', true);

  const system = { type: 'SYSTEM_MESSAGE', content: 'x'.repeat(70 * 1024) };
  f.writeTranscript('backend-main', [...steps, system, { type: 'USER_INPUT' }], now);
  await assertReplyState('working', false);
});

test('seat uses the latest reply across sessions and checks the most recently active session', t => {
  const f = sample(t);
  const instance = store(f);
  const latestReplyAt = iso(now - 2000);
  f.writeSession('backend-extra', ids.backend);
  f.writeTranscript('backend-extra', [{ type: 'PLANNER_RESPONSE', timestamp: latestReplyAt }], now);
  f.writeTranscript('backend-main', [{ type: 'PLANNER_RESPONSE', created_at: iso(now - 3000) }], now - 1000);

  let seat = findSeat(instance.graph(), ids.backend);
  assert.equal(seat.primarySession.sid, 'backend-main');
  assert.equal(seat.primarySession.lastReplyAt, iso(now - 3000));
  assert.equal(seat.lastReplyAt, latestReplyAt);

  f.writeTranscript('backend-main', [{ type: 'USER_INPUT' }], now - 5 * MINUTE);
  seat = findSeat(instance.graph(), ids.backend);
  assert.equal(seat.primarySession.turnEnded, false);
  assert.equal(seat.primarySession.lastReplyAt, null);
  assert.equal(seat.status, 'waiting');
  assert.equal(seat.turnEnded, true);
  assert.equal(seat.lastReplyAt, latestReplyAt);
});

test('third-party and native freshness expire at five minutes, tool error after 30 seconds', t => {
  const f = sample(t);
  let clock = now;
  const instance = store(f, () => clock);
  f.writeTranscript('backend-main', [{ type: 'GENERIC', status: 'ERROR', created_at: iso(now - 29_999) }], now);
  const before = instance.graph();
  assert.equal(findSeat(before, ids.backend).status, 'working');
  assert.equal(before.etag, instance.graph().etag);
  clock += 1;
  const after = instance.graph();
  assert.equal(findSeat(after, ids.backend).status, 'error');
  assert.notEqual(after.etag, before.etag);
  f.writeTranscript('backend-main', [{ type: 'USER_INPUT' }], now);
  assert.equal(findSeat(instance.graph(), ids.backend).status, 'working');
  clock = now + 4 * MINUTE;
  assert.equal(findSeat(instance.graph(), ids.frontend).status, 'waiting');
  assert.equal(findSeat(instance.graph(), ids.backend).status, 'working');
  clock = now + 5 * MINUTE;
  assert.equal(findSeat(instance.graph(), ids.backend).status, 'waiting');
});

test('fresh session touches do not revive a stale or invalid journal turn', t => {
  const f = sample(t);
  const touched = now - MINUTE;
  const twoHours = 120 * MINUTE;
  for (const [start, status] of [
    [now - DAY, 'waiting'],
    [now - twoHours - 1, 'waiting'],
    [undefined, 'waiting'],
    ['invalid timestamp', 'waiting'],
    [now + MINUTE, 'waiting'],
    [now - twoHours, 'working'],
    [now - 2 * MINUTE, 'working'],
  ]) {
    f.writeSession('frontend-main', ids.frontend, {
      harness: 'claude', touched: touched / 1000,
      j: { start: typeof start === 'number' ? start / 1000 : start },
    });
    const seat = findSeat(store(f).graph(), ids.frontend);
    assert.equal(seat.status, status, String(start));
    assert.equal(seat.lastActiveAt, iso(touched));
  }
});

test('only recorded collaboration is drawn, with matching escalation history and receipts', t => {
  const f = sample(t);
  const raw = persisted(f, 'governance/inbox.json');
  raw.items[4].history.unshift({ handler: 'd-product', by: ids.product, at: iso(now - 2 * MINUTE) });
  raw.items.push({ id: 'I-0010', kind: 'crossseat', status: 'open', seat: ids.direct,
    handler: 'review', ref: 'name:未知', created: iso(now - MINUTE), text: '通知' });
  raw.items.push({ id: 'I-0011', kind: 'proposal', status: 'open', seat: '../../secret', created: iso(now) });
  f.writeHome('governance/inbox.json', raw);
  const instance = store(f);
  const graph = instance.graph();
  const edge = (from, to, kind) => graph.collabEdges.find(e => e.from === from && e.to === to && e.kind === kind);
  const proposal = edge(ids.backend, ids.engineering, 'propose');
  assert.equal(proposal.totalCount, 2);
  assert.equal(proposal.openCount, 2);
  assert.equal(proposal.latestAt, iso(now - MINUTE));
  assert.equal(edge(ids.frontend, ids.engineering, 'propose').blockingCount, 1);
  assert.equal(edge(ids.backend, ids.frontend, 'crossseat').items[0].handlerSeatId, ids.engineering);
  assert.equal(edge(ids.direct, ids.journal, 'propose').openCount, 1);
  assert.equal(edge(ids.frontend, ids.product, 'error').items[0].errorStatus, 'open');
  assert.equal(edge(ids.product, ids.engineering, 'escalate').items[0].hop, 1);
  assert.equal(edge(ids.engineering, ids.governance, 'escalate').items[0].hop, 2);
  assert.equal(edge('system:daily', ids.journal, 'daily-review').openCount, 1);
  assert.deepEqual(graph.systemNodes, [{ id: 'system:daily', name: '定时巡检' }]);
  assert.equal(edge(ids.engineering, ids.frontend, 'receipt').totalCount, 1);
  assert.equal(graph.flows.filter(item => item.kind === 'receipt').length, 1);
  assert.ok(!graph.flows.some(item => item.id === 'I-0011'));
  assert.equal(graph.olderOpenCount, 1);
  assert.equal(instance.graph({ window: '7d' }).flows.some(item => item.id === 'I-0009'), true);
  const open = instance.graph({ window: 'open' });
  assert.equal(open.olderOpenCount, 0);
  assert.ok(open.flows.some(item => item.id === 'I-0006'));
  assert.ok(open.flows.every(item => item.status === 'open'));
});

test('notices require current membership, and a closed ref does not prove a receipt for another seat', t => {
  const f = sample(t);
  const path = 'seats/legacy-backend-folder/inbox.json';
  const inbox = persisted(f, path);
  inbox.items.push({ id: 'N-0003', global_notice: true, delivered: true, text: 'delivered' });
  inbox.items.push({ id: 'N-0004', global_notice: true, ref: 'I-0007', text: 'not the initiating seat' });
  inbox.items.push({ id: 'N-0005', text: 'pre-hierarchy notice' });
  f.writeHome(path, inbox);
  const instance = store(f);
  const detail = instance.seat(ids.backend);
  assert.equal(detail.seat.counts.pendingNotices, 2);
  assert.equal(detail.seat.counts.inboxInitiated, 4);
  assert.deepEqual(detail.pendingNotices.map(item => item.id), ['N-0001', 'N-0004']);
  for (const item of detail.pendingNotices) {
    assert.equal(item.label, '待投递通知（发送方未记录）');
    assert.equal(item.senderSeatId, null);
  }
  assert.ok(!instance.graph().flows.some(item => item.kind === 'receipt' && item.to === ids.backend));
  assert.equal(instance.seat(ids.frontend).openErrors[0].id, 'E-0001');
  assert.equal(instance.seat(ids.frontend).seat.counts.blockingInbox, 1);
  assert.equal(instance.seat(ids.engineering).inboxHandling.find(item => item.id === 'I-0003').blocking, true);
});

test('seat details retain the ten latest turns from seven local dates and redact content', t => {
  const f = sample(t);
  const token = 'this-is-a-private-secret';
  const makeLines = (time, items) => items.map(i => JSON.stringify({
    id: 'turn-' + i, seat: i === 99 ? ids.frontend : 'name:旧后端', w: time / 1000 + i,
    start: iso(time), end: iso(time + 2000), status: 'done', prompt: 'token=' + token + ' ' + '汉'.repeat(300),
    reply: '⛳️'.repeat(200), nwrites: 2, ncmds: 3, commits: 1, tests: { ok: 2 }, blocks: { verify: 1 },
    transcript: '/private/full-transcript', writes: ['never returned'],
  })).join('\n') + '\n';
  function journalFile(time) {
    const d = new Date(time);
    return 'state/journal/' + [d.getFullYear(), d.getMonth() + 1, d.getDate()]
      .map(n => String(n).padStart(2, '0')).join('-') + '.jsonl';
  }
  const time = now - 6 * DAY;
  f.writeHome(journalFile(now), makeLines(now, [20, 99]) + '{truncated\n');
  f.writeHome(journalFile(time), makeLines(time, [1, 3, 5, 2, 4, 6, 7, 8, 9, 10]));
  f.writeHome(journalFile(now - 7 * DAY), makeLines(now, [30]));
  const instance = store(f);
  const detail = instance.seat(ids.backend);
  assert.deepEqual(Object.keys(detail), ['seat', 'todos', 'pendingNotices', 'inboxHandling',
    'inboxInitiated', 'openErrors', 'recentTurns']);
  assert.deepEqual(detail.recentTurns.map(row => row.id), [20, 10, 9, 8, 7, 6, 5, 4, 3, 2].map(i => 'turn-' + i));
  const turn = detail.recentTurns[0];
  assert.deepEqual(turn.tests, { ok: 2 });
  assert.deepEqual(turn.blocks, { verify: 1 });
  assert.equal(turn.nwrites, 2);
  assert.equal(turn.ncmds, 3);
  assert.equal(turn.commits, 1);
  assert.ok(Array.from(turn.prompt).length <= 240);
  assert.ok(Array.from(turn.reply).length <= 240);
  assert.ok(turn.prompt.includes('[redacted]'));
  for (const hidden of [token, '/private/full-transcript', 'never returned']) {
    assert.ok(!JSON.stringify(detail).includes(hidden));
  }
  assert.equal(instance.seat('name:unknown'), null);
  assert.equal(instance.seat('name:旧后端'), null);
});

test('content changes and atomic replacements invalidate cache, time windows expire without a write', t => {
  const f = sample(t);
  let clock = now;
  const instance = store(f, () => clock);
  const raw = persisted(f, 'governance/inbox.json');
  raw.items.push({ id: 'I-0010', kind: 'confirm', seat: ids.backend, handler: 'governance',
    status: 'open', created_unix: (now - DAY + 2) / 1000, text: '甲'.repeat(210) });
  f.writeHome('governance/inbox.json', raw);
  const first = instance.graph();
  assert.equal(first.flows.find(item => item.id === 'I-0010').text.length, 200);
  const transcript = join('backend-main', '.system_generated', 'logs', 'transcript.jsonl');
  const nativeCache = instance.brain.cache.get(transcript);
  const inboxCache = instance.home.cache.get(join('governance', 'inbox.json'));
  assert.equal(first.etag, instance.graph().etag);
  assert.equal(instance.brain.cache.get(transcript), nativeCache);
  assert.equal(instance.home.cache.get(join('governance', 'inbox.json')), inboxCache);
  assert.notEqual(first.etag, instance.graph({ window: '7d' }).etag);
  assert.notEqual(first.etag, instance.graph({ currentConversationId: 'backend-main' }).etag);
  clock += 4;
  const later = instance.graph();
  assert.ok(!later.flows.some(item => item.id === 'I-0010'));
  assert.equal(later.olderOpenCount, first.olderOpenCount + 1);
  assert.notEqual(later.etag, first.etag);
  const name = 'seats/legacy-backend-folder/todo.md';
  const path = join(f.home, name);
  const original = readFileSync(path, 'utf8');
  const before = lstatSync(path);
  writeFileSync(join(f.home, name + '.next'), original.replace('核对接口', '修改接口'));
  utimesSync(join(f.home, name + '.next'), before.mtime, before.mtime);
  renameSync(join(f.home, name + '.next'), path);
  assert.equal(instance.seat(ids.backend).todos[0].title, '修改接口');
});

test('state transcript paths and symlinks cannot read outside either managed root', t => {
  const f = sample(t);
  const outside = join(f.root, 'outside');
  const outsideLogs = join(outside, '.system_generated', 'logs');
  mkdirSync(outsideLogs, { recursive: true });
  const secret = join(outsideLogs, 'transcript.jsonl');
  writeFileSync(secret, JSON.stringify({ type: 'ERROR_MESSAGE', content: 'must remain private' }) + '\n');
  const raw = persisted(f, 'seats.json');
  raw.seats[ids.backend].sessions.push('escape-dir', 'escape-file', '../outside');
  f.writeHome('seats.json', raw);
  f.writeSession('backend-main', ids.backend, { transcript: secret });
  symlinkSync(outside, join(f.brainDir, 'escape-dir'));
  const logs = join(f.brainDir, 'escape-file', '.system_generated', 'logs');
  mkdirSync(logs, { recursive: true });
  symlinkSync(secret, join(logs, 'transcript.jsonl'));
  const inbox = join(f.home, 'seats', seatKey(ids.direct));
  mkdirSync(inbox);
  symlinkSync(secret, join(inbox, 'todo.md'));
  const instance = store(f);
  const backend = instance.seat(ids.backend);
  assert.equal(backend.seat.status, 'working');
  assert.equal(backend.seat.sessions.find(item => item.sid === 'escape-dir').canJump, false);
  const localLogs = backend.seat.sessions.find(item => item.sid === 'escape-file');
  assert.equal(localLogs.canJump, true);
  assert.equal(localLogs.status, 'waiting');
  assert.equal(localLogs.lastActiveAt, null);
  assert.ok(!backend.seat.sessions.some(item => item.sid === '../outside'));
  assert.equal(instance.seat(ids.direct).todos.length, 0);
  assert.ok(!JSON.stringify(backend).includes(secret));
  const registryFile = join(f.home, 'seats.json');
  renameSync(registryFile, join(outside, 'seats.json'));
  symlinkSync(join(outside, 'seats.json'), registryFile);
  assert.equal(instance.graph().seats.length, 0);
});

test('host authorization gates all business routes and permits both exact token sources', async t => {
  const f = sample(t);
  const token = 'case-sensitive-host-token';
  const url = await serve(t, { store: store(f), env: { ANTIGRAVITY_SIDECAR_UI_TOKEN: token } });
  const cases = [
    ['/api/graph', 'GET'],
    ['/api/seat?id=' + encodeURIComponent(ids.backend), 'GET'],
    ['/_sidecar/get-conversation-metadata', 'POST'],
  ];
  for (const [path, method] of cases) {
    for (const headers of [{}, { 'X-Sidecar-Token': token.toUpperCase() }]) {
      const response = await fetch(url + path, { method, headers });
      assert.equal(response.status, 401);
      assert.deepEqual(await response.json(), { error: 'unauthorized' });
    }
    const header = await fetch(url + path, { method, headers: { 'X-Sidecar-Token': token } });
    assert.equal(header.status, 200);
    assert.ok(!(await header.text()).includes(token));
    const separator = path.includes('?') ? '&' : '?';
    const query = await fetch(url + path + separator + 'token=' + encodeURIComponent(token), { method });
    assert.equal(query.status, 200);
    await query.text();
  }
  const empty = await serve(t, { store: store(f), env: {} });
  const response = await fetch(empty + '/api/graph?token=');
  assert.equal(response.status, 401);
  await response.text();
});

async function graphStream(url, headers = {}) {
  const response = await fetch(url, { headers });
  assert.equal(response.status, 200);
  assert.match(response.headers.get('content-type'), /^text\/event-stream/);
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = '';
  async function frame() {
    while (!buffer.includes('\n\n')) {
      const { done, value } = await reader.read();
      if (done) return null;
      buffer += value;
    }
    const end = buffer.indexOf('\n\n');
    const result = buffer.slice(0, end);
    buffer = buffer.slice(end + 2);
    return result;
  }
  return {
    frame,
    cancel: () => reader.cancel(),
    async graph() {
      const event = await frame();
      assert.match(event, /^event: graph\ndata: [^\n]+$/);
      return JSON.parse(event.slice('event: graph\ndata: '.length));
    },
  };
}

test('events authenticate, share one ticker, skip unchanged graphs and stop on last disconnect',
    { timeout: 9000 }, async t => {
  const f = sample(t);
  const sid = fixtureSid(1);
  const id = 'name:sample';
  f.writeHome('seats.json', { seats: { [id]: { name: 'Sample', bound_sessions: [sid] } } });
  let refreshes = 0;
  const live = new Map([[sid, { runState: 'RUN_STATE_RUNNING', updateTime: now }]]);
  const env = {
    ANTIGRAVITY_SIDECAR_UI_TOKEN: 'test-token', ANTIGRAVITY_LS_ADDRESS: 'localhost:1234',
    ANTIGRAVITY_CSRF_TOKEN: 'test',
  };
  const received = [];
  const server = createOrgPaneServer({ store: store(f), env, conversationClient: {
    getConversations: () => live,
    async refreshNow(bound) {
      received.push(bound);
      if (++refreshes === 1) throw new Error('temporary failure');
      live.set(sid, { runState: 'RUN_STATE_IDLE', updateTime: now, completedAt: now });
    },
  } });
  const url = await listen(t, server) + '/api/events';
  const start = t.mock.method(globalThis, 'setInterval');
  const stop = t.mock.method(globalThis, 'clearInterval');
  const tickers = () => start.mock.calls.filter(call => call.arguments[1] === 1500);
  const stopped = () => stop.mock.calls.some(call => call.arguments[0] === tickers()[0].result);
  for (const [path, status] of [['', 401], ['?token=wrong', 401], ['?token=test-token&window=bad', 400]]) {
    const response = await fetch(url + path);
    assert.equal(response.status, status);
    await response.text();
  }
  assert.equal(tickers().length, 0);
  const a = await graphStream(url + '?conversationId=' + sid, { 'X-Sidecar-Token': 'test-token' });
  const b = await graphStream(url + '?token=test-token&window=7d');
  const initial = await Promise.all([a.graph(), b.graph()]);
  assert.equal(refreshes, 0);
  assert.equal(tickers().length, 1);
  assert.deepEqual(initial.map(g => g.window), ['24h', '7d']);
  assert.deepEqual(initial.map(g => findSeat(g, id).isCurrent), [true, false]);
  assert.ok(initial.every(g => findSeat(g, id).status === 'working'));
  const changed = await Promise.all([a.graph(), b.graph()]);
  assert.deepEqual(received, [[sid], [sid]]);
  for (const [i, graph] of changed.entries()) {
    assert.notEqual(graph.etag, initial[i].etag);
    assert.equal(graph.window, initial[i].window);
    assert.equal(findSeat(graph, id).isCurrent, i === 0);
    assert.equal(findSeat(graph, id).status, 'waiting');
    assert.equal(findSeat(graph, id).lastReplyAt, iso(now));
  }
  await a.cancel();
  assert.equal(stopped(), false);
  await b.cancel();
  await eventually(stopped, Boolean);
});

test('five event requests evict the oldest three and leave HTTP/1.1 capacity for the pane',
    { timeout: 5000 }, async t => {
  const url = await serve(t, { standalone: true, requireToken: false, store: store(sample(t)) });
  const agent = new Agent({ keepAlive: true, maxSockets: 6 });
  t.after(() => agent.destroy());
  async function get(path) {
    const req = request(url + path, { agent });
    req.end();
    const [res] = await once(req, 'response');
    assert.equal(res.statusCode, 200);
    let body = '';
    res.setEncoding('utf8').on('data', chunk => { body += chunk; });
    return { res, end: once(res, 'end').then(() => body) };
  }

  const start = t.mock.method(globalThis, 'setInterval');
  const stop = t.mock.method(globalThis, 'clearInterval');
  const timers = t.mock.method(globalThis, 'setTimeout');
  const clear = t.mock.method(globalThis, 'clearTimeout');
  const keepalives = () => timers.mock.calls.filter(call => call.arguments[1] === 25_000);
  const active = () => keepalives().filter(timer =>
    !clear.mock.calls.some(call => call.arguments[0] === timer.result)).length;
  const streams = [];
  for (let i = 0; i < 5; i++) {
    streams.push(await get('/api/events'));
    assert.equal(keepalives().length, i + 1);
    assert.equal(active(), Math.min(i + 1, 2));
    if (i >= 2) {
      const oldest = streams[i - 2];
      assert.match(await oldest.end, /^event: graph\ndata: [^\n]+\n\nevent: evicted\ndata: \{"reason":"max_clients"\}\n\n$/);
      assert.equal(oldest.res.complete, true);
    }
  }
  const [page, graph] = await Promise.all([get('/'), get('/api/graph')]);
  assert.match(await page.end, /app\.js/);
  assert.ok(Array.isArray(JSON.parse(await graph.end).seats));
  for (const { res } of streams.slice(-2)) {
    assert.equal(res.complete, false);
    res.destroy();
  }
  await eventually(active, count => count === 0);
  const tickers = start.mock.calls.filter(call => call.arguments[1] === 1500);
  assert.equal(tickers.length, 1);
  assert.ok(stop.mock.calls.some(call => call.arguments[0] === tickers[0].result));
});

test('event client limit is configurable and clamps zero to one', { timeout: 5000 }, async t => {
  for (const maxEventClients of [0, 3]) {
    const server = createOrgPaneServer({
      standalone: true, requireToken: false, store: store(sample(t)), env: {}, maxEventClients,
    });
    const url = await listen(t, server);
    const streams = [];
    for (let i = 0; i <= Math.max(1, maxEventClients); i++) {
      const stream = await graphStream(url + '/api/events');
      await stream.graph();
      streams.push(stream);
    }
    const oldest = streams.shift();
    assert.equal(await oldest.frame(), 'event: evicted\ndata: {"reason":"max_clients"}');
    assert.equal(await oldest.frame(), null);
    server.close();
    for (const stream of streams) assert.equal(await stream.frame(), null);
  }
});

test('events send keepalives and server.close ends active streams and clears timers', { timeout: 5000 }, async t => {
  const f = sample(t);
  const server = createOrgPaneServer({ standalone: true, requireToken: false, store: store(f), env: {} });
  const url = await listen(t, server);
  const start = t.mock.method(globalThis, 'setInterval');
  const stop = t.mock.method(globalThis, 'clearInterval');
  const timers = t.mock.method(globalThis, 'setTimeout');
  const clear = t.mock.method(globalThis, 'clearTimeout');
  const stream = await graphStream(url + '/api/events?window=open');
  assert.equal((await stream.graph()).window, 'open');
  const ticker = start.mock.calls.find(call => call.arguments[1] === 1500);
  const heartbeat = timers.mock.calls.find(call => call.arguments[1] === 25_000);
  heartbeat.arguments[0]();
  assert.equal(await stream.frame(), ': keepalive');
  const closed = once(server, 'close');
  server.close();
  assert.equal(await stream.frame(), null);
  await closed;
  assert.ok(stop.mock.calls.some(call => call.arguments[0] === ticker.result));
  assert.ok(clear.mock.calls.some(call => call.arguments[0] === heartbeat.result));
});

// Run the shipped app with separate window realms, shared storage and controlled HTTP responses.
function paneChannel() {
  const peers = [];
  return class BroadcastChannel {
    static messages = [];
    constructor(name) {
      assert.equal(name, 'agent-kit-org-pane:live:v1');
      peers.push(this);
    }
    postMessage(message) {
      BroadcastChannel.messages.push(structuredClone(message));
      for (const peer of peers) {
        if (peer === this) continue;
        const data = structuredClone(message);
        queueMicrotask(() => peer.onmessage?.({ data }));
      }
    }
  };
}

async function paneWindow(t, {
  storage = new Map(), conversationId = '', isGlobalView = false, BroadcastChannel,
} = {}) {
  const noop = () => {};
  const elements = new Map();
  const timers = new Map();
  const requests = [];
  const listeners = {};
  const events = { addEventListener(name, fn) { listeners[name] = fn; } };
  const element = () => ({
    style: {}, dataset: {}, classList: { toggle: noop, add: noop, remove: noop },
    listeners: {}, addEventListener(name, fn) { this.listeners[name] = fn; },
    appendChild: noop, setAttribute: noop, remove: noop,
  });
  const document = {
    ...events, documentElement: element(), createElement: element, querySelectorAll: () => [],
    hidden: false, focused: false, hasFocus: () => document.focused,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element());
      return elements.get(id);
    },
  };
  const sidecar = {
    conversationId, isGlobalView,
    fetch(path, options) {
      // Allow late responses even after abort to exercise the app's own stale-result guards.
      return new Promise(resolve => {
        const request = { path, ...options, respond(response) {
          request.done = true;
          resolve(response);
        } };
        requests.push(request);
      });
    },
  };
  const Observer = class { observe() {} };
  await runInNewContext(readFileSync(new URL('../app.js', import.meta.url), 'utf8'), {
    document, window: { ...events, sidecar, innerWidth: 800, innerHeight: 600 }, location: { search: '' },
    localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
    ResizeObserver: Observer, MutationObserver: Observer, getComputedStyle: () => ({ color: 'rgb(0,0,0)' }),
    requestAnimationFrame: noop, cancelAnimationFrame: noop, BroadcastChannel,
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; },
    clearTimeout: fn => timers.delete(fn), AbortController, AbortSignal, URLSearchParams,
  });
  t.after(() => listeners.pagehide());
  return {
    document, listeners, requests, sidecar, timers,
    refresh() { elements.get('refresh-btn').listeners.click(); },
    html: () => elements.get('org-layers').innerHTML,
    label: () => elements.get('live-label').textContent,
    fire(ms) {
      const timer = [...timers].find(([, wait]) => wait === ms);
      assert.ok(timer, 'expected timer ' + ms);
      timers.delete(timer[0]);
      timer[0]();
    },
    async respond(response) {
      const req = requests.at(-1);
      assert.ok(!req.done && !req.signal.aborted);
      req.respond(response);
      await delay(0);
    },
    async push(...seats) {
      if (requests.at(-1).done) this.fire([...timers.values()].find(ms => ms === 1800 || ms === 2500));
      const etag = '"' + conversationId + '-' + requests.length + '"';
      const data = { seats: seats.map(seat => ({ role: 'direct', id: 'sample', name: '示例', ...seat })), etag };
      await this.respond(Response.json(data, { headers: { ETag: etag } }));
      return etag;
    },
  };
}

test('sidecar uses only conditional graph GETs and keeps the live indicator and cadence on 304', async t => {
  assert.doesNotMatch(readFileSync(new URL('../app.js', import.meta.url), 'utf8'), /\/api\/events|EventSource/);
  const BroadcastChannel = paneChannel();
  const pane = await paneWindow(t, { BroadcastChannel, conversationId: 'example' });
  assert.equal(pane.requests.length, 1);
  assert.equal(pane.requests[0].headers['If-None-Match'], undefined);
  const active = await pane.push({ status: 'working' });
  assert.match(pane.html(), /工作中/);
  const html = pane.html();
  for (let i = 0; i < 2; i++) {
    assert.deepEqual([...pane.timers.values()], [1800]);
    pane.fire(1800);
    assert.equal(pane.requests.at(-1).headers['If-None-Match'], active);
    await pane.respond(new Response(null, { status: 304, headers: { ETag: active } }));
    assert.equal(pane.label(), '实时');
    assert.equal(pane.html(), html);
  }
  assert.equal(BroadcastChannel.messages.length, 1);
  const idle = await pane.push({ status: 'waiting' });
  assert.deepEqual([...pane.timers.values()], [2500]);
  pane.fire(2500);
  assert.equal(pane.requests.at(-1).headers['If-None-Match'], idle);
  await pane.respond(new Response(null, { status: 304 }));
  assert.deepEqual([...pane.timers.values()], [2500]);
  pane.refresh();
  assert.equal(pane.requests.at(-1).headers['If-None-Match'], undefined);
  assert.equal(pane.timers.size, 0);
  for (const req of pane.requests) {
    assert.equal(req.method, 'GET');
    assert.equal(req.path, '/api/graph?window=24h&conversationId=example');
  }
});

test('hide and unload cancel both pending polls and timers, and late responses stay inactive', async t => {
  for (const event of ['beforeunload', 'pagehide', 'visibilitychange']) {
    for (const pending of [false, true]) {
      const pane = await paneWindow(t);
      await pane.push({ status: 'working' });
      if (pending) pane.fire(1800);
      else assert.equal(pane.timers.size, 1);
      const last = pane.requests.at(-1);
      if (event === 'visibilitychange') pane.document.hidden = true;
      pane.listeners[event]();
      if (pending) assert.equal(last.signal.aborted, true, event);
      assert.equal(pane.timers.size, 0, event);
      const count = pane.requests.length;
      pane.listeners.focus();
      pane.listeners.resize();
      if (pending) last.respond(Response.json({ seats: [] }));
      await delay(0);
      assert.equal(pane.label(), '已挂起');
      assert.equal(pane.timers.size, 0);
      assert.equal(pane.requests.length, count);
    }
  }
});

test('focus, visibility and pageshow immediately revalidate the last rendered snapshot', async t => {
  const pane = await paneWindow(t);
  const etag = await pane.push({ status: 'waiting' });
  for (const event of ['focus', 'visibilitychange', 'pageshow']) {
    if (event === 'visibilitychange') {
      pane.document.hidden = true;
      pane.listeners.visibilitychange();
      pane.document.hidden = false;
    }
    if (event === 'pageshow') pane.listeners.pagehide();
    const count = pane.requests.length;
    pane.listeners[event]();
    assert.equal(pane.requests.length, count + 1);
    assert.equal(pane.requests.at(-1).headers['If-None-Match'], etag);
    assert.equal(pane.timers.size, 0);
    await pane.respond(new Response(null, { status: 304 }));
    assert.deepEqual([...pane.timers.values()], [2500]);
    assert.equal(pane.label(), '实时');
  }
});

test('hiding a pane also cancels an open drawer request and its next graph poll', async t => {
  const pane = await paneWindow(t);
  await pane.push({ status: 'waiting' });
  pane.listeners.click({ target: { closest: selector => selector === '[data-action]' ?
    { dataset: { action: 'detail', seatId: 'sample' } } : null } });
  const detail = pane.requests.at(-1);
  assert.equal(detail.path, '/api/seat?id=sample');
  assert.equal(detail.signal.aborted, false);
  pane.document.hidden = true;
  pane.listeners.visibilitychange();
  assert.equal(detail.signal.aborted, true);
  assert.equal(pane.timers.size, 0);
});

test('passive snapshots localize sessions, defer polls and preserve unfocused replies', async t => {
  const BroadcastChannel = paneChannel();
  const storage = new Map();
  const a = await paneWindow(t, { BroadcastChannel, conversationId: 'a', storage });
  await a.push({ status: 'waiting' });
  const [timer] = a.timers.keys();
  const b = await paneWindow(t, { BroadcastChannel, conversationId: 'b', storage });
  const reply = iso(Date.now());
  const first = { id: 'first', lastReplyAt: reply, sessions: [
    { sid: 'a', lastReplyAt: reply }, { sid: 'other', lastReplyAt: iso(Date.now() + 1) },
  ] };
  const second = { id: 'second', isCurrent: true, lastReplyAt: reply,
    sessions: [{ sid: 'b', isCurrent: true, lastReplyAt: reply }] };
  const etag = await b.push(first, second);
  const current = pane => [...pane.html().matchAll(/class="seat-card [^"]*is-current[^"]*" data-seat-id="([^"]+)"/g)]
    .map(match => match[1]);
  assert.deepEqual(current(a), ['first']);
  assert.deepEqual(current(b), ['second']);
  assert.equal(storage.size, 0);
  assert.match(a.html(), /unread-reply-dot/);
  assert.equal(a.timers.has(timer), false);
  assert.deepEqual([...a.timers.values()], [2500]);
  assert.equal(a.requests.length, 1);
  assert.deepEqual(BroadcastChannel.messages.map(m => m.type), ['graph', 'graph']);
  const [next] = a.timers.keys();
  const peer = new BroadcastChannel('agent-kit-org-pane:live:v1');
  peer.postMessage(BroadcastChannel.messages.at(-1));
  await delay(0);
  assert.equal(a.timers.has(next), true);

  a.document.focused = true;
  a.listeners.focus();
  assert.equal(a.requests.at(-1).headers['If-None-Match'], etag);
  assert.deepEqual(JSON.parse([...storage.values()][0]).seenReplyAt, { first: reply });
  assert.match(a.html(), /unread-reply-dot/);
  const pending = a.requests.at(-1);
  await b.push({ status: 'working' });
  assert.equal(pending.signal.aborted, true);
  pending.respond(Response.json({ seats: [] }));
  await delay(0);
  assert.match(a.html(), /工作中/);
  assert.deepEqual([...a.timers.values()], [1800]);

  b.listeners.click({ target: { closest: () => ({ dataset: { window: '7d' } }) } });
  await b.push({ name: '其他范围', status: 'waiting' });
  assert.doesNotMatch(a.html(), /其他范围/);
  a.document.hidden = true;
  a.listeners.visibilitychange();
  b.listeners.click({ target: { closest: () => ({ dataset: { window: '24h' } }) } });
  await b.push({ name: '隐藏时更新', status: 'waiting' });
  assert.doesNotMatch(a.html(), /隐藏时更新/);
  assert.equal(a.timers.size, 0);
});

test('background panes leave replies unread until focus or a visible return, then sync other windows', async t => {
  const storage = new Map();
  const background = await paneWindow(t, { storage, conversationId: 'sample' });
  const foreground = await paneWindow(t, { storage, conversationId: 'other' });
  // A native preference bridge can lag behind the browser's storage event.
  background.sidecar.savePrefs = () => {};
  foreground.sidecar.loadPrefs = () => ({});
  foreground.document.focused = true;
  const reply = { status: 'waiting', lastReplyAt: iso(Date.now()) };
  const current = data => ({ ...data, isCurrent: true, sessions: [{ ...data, sid: 'sample', isCurrent: true }] });
  await background.push(current(reply));
  await foreground.push(reply);
  assert.equal(storage.size, 0);
  assert.match(foreground.html(), /unread-reply-dot/);
  assert.match(foreground.html(), /已回复/);
  assert.match(foreground.html(), /示例/);
  assert.equal(foreground.label(), '实时');
  background.document.hidden = true;
  background.document.focused = true;
  background.listeners.focus();
  assert.equal(background.timers.size, 0);
  assert.equal(storage.size, 0);
  background.document.hidden = false;
  background.listeners.visibilitychange();
  const [key] = storage.keys();
  assert.equal(JSON.parse(storage.get(key)).seenReplyAt.sample, reply.lastReplyAt);
  foreground.listeners.storage({ key });
  assert.doesNotMatch(foreground.html(), /unread-reply-dot/);

  await foreground.push({ status: 'working' });
  await foreground.push({ status: 'waiting', lastActiveAt: iso(Date.now() + 1) });
  assert.doesNotMatch(foreground.html(), /已回复/);
  const next = { ...reply, lastReplyAt: iso(Date.now() + 2) };
  background.document.focused = false;
  await background.push(current(next));
  assert.equal(JSON.parse(storage.get(key)).seenReplyAt.sample, reply.lastReplyAt);
  background.document.focused = true;
  background.listeners.focus();
  assert.equal(JSON.parse(storage.get(key)).seenReplyAt.sample, next.lastReplyAt);
});

test('viewing one session only acknowledges its own reply on a shared seat', async t => {
  const storage = new Map();
  const pane = await paneWindow(t, { storage, conversationId: 'a' });
  const observer = await paneWindow(t, { storage, conversationId: 'other' });
  pane.document.focused = true;
  const a = { sid: 'a', canJump: true, isCurrent: true, lastReplyAt: null };
  const b = { sid: 'b', canJump: true, lastReplyAt: iso(now) };
  const shared = { status: 'waiting', isCurrent: true, lastReplyAt: b.lastReplyAt, sessions: [b, a] };
  await pane.push(shared);
  assert.equal(storage.size, 0);
  a.lastReplyAt = iso(now - 1000);
  await pane.push(shared);
  pane.listeners.focus();
  const [key] = storage.keys();
  assert.equal(JSON.parse(storage.get(key)).seenReplyAt.sample, a.lastReplyAt);
  observer.listeners.storage({ key });
  await observer.push({ ...shared, isCurrent: false, sessions: [{ ...a, isCurrent: false }, b] });
  assert.match(observer.html(), /unread-reply-dot/);
  observer.listeners.click({ target: { closest: selector => selector === '[data-action]' ?
    { dataset: { action: 'jump', seatId: 'sample' } } : null } });
  assert.equal(JSON.parse(storage.get(key)).seenReplyAt.sample, a.lastReplyAt);
  assert.match(observer.html(), /unread-reply-dot/);
  pane.sidecar.conversationId = 'b';
  pane.listeners.focus();
  await pane.push({ ...shared, sessions: [{ ...a, isCurrent: false }, { ...b, isCurrent: true }] });
  observer.listeners.storage({ key });
  assert.doesNotMatch(observer.html(), /unread-reply-dot/);
});

test('an error seat never shows a reply dot alongside the error signal', async t => {
  const pane = await paneWindow(t);
  await pane.push({ status: 'error', lastReplyAt: iso(Date.now()) });
  assert.match(pane.html(), /异常/);
  assert.doesNotMatch(pane.html(), /unread-reply-dot|已回复/);
});

test('a host switching conversations in place cannot acknowledge the previous graph on focus', async t => {
  const storage = new Map();
  const pane = await paneWindow(t, { storage, conversationId: 'previous' });
  const reply = { status: 'waiting', lastReplyAt: iso(Date.now()) };
  await pane.push({ ...reply, isCurrent: true, sessions: [{ ...reply, sid: 'previous', isCurrent: true }] });
  pane.sidecar.conversationId = 'next';
  pane.document.focused = true;
  pane.listeners.focus();
  pane.listeners.visibilitychange();
  assert.equal(pane.requests.at(-2).signal.aborted, true);
  assert.equal(pane.requests.at(-1).path, '/api/graph?window=24h&conversationId=next');
  assert.equal(pane.requests.at(-1).headers['If-None-Match'], undefined);
  assert.equal(storage.size, 0);
  await pane.push({ ...reply, isCurrent: false, sessions: [{ sid: 'previous', canJump: true }] });
  assert.match(pane.html(), /unread-reply-dot/);
  pane.listeners.click({ target: { closest: selector => selector === '[data-action]' ?
    { dataset: { action: 'jump', seatId: 'sample' } } : null } });
  assert.doesNotMatch(pane.html(), /unread-reply-dot/);
  assert.equal(JSON.parse([...storage.values()][0]).seenReplyAt.sample, reply.lastReplyAt);
});

test('a click cannot acknowledge an unfocused, hidden or mismatched graph', async t => {
  const storage = new Map();
  const pane = await paneWindow(t, { storage, conversationId: 'first' });
  await pane.push({ status: 'waiting', lastReplyAt: iso(Date.now()), sessions: [{ sid: 'other', canJump: true }] });
  const click = () => pane.listeners.click({ target: { closest: selector => selector === '[data-action]' ?
    { dataset: { action: 'jump', seatId: 'sample' } } : null } });
  click();
  pane.document.focused = true;
  pane.document.hidden = true;
  pane.listeners.visibilitychange();
  click();
  pane.sidecar.conversationId = 'second';
  pane.document.hidden = false;
  pane.listeners.visibilitychange();
  click();
  assert.equal(storage.size, 0);
  assert.match(pane.html(), /unread-reply-dot/);
});

test('range changes cancel old requests, failures back off and global views poll independently', async t => {
  const pane = await paneWindow(t, { conversationId: 'example' });
  await pane.push({ status: 'working' });
  pane.fire(1800);
  for (const window of ['7d', 'open']) {
    const previous = pane.requests.at(-1);
    pane.listeners.click({ target: { closest: () => ({ dataset: { window } }) } });
    assert.equal(previous.signal.aborted, true);
    assert.equal(pane.requests.at(-1).path, '/api/graph?window=' + window + '&conversationId=example');
    assert.equal(pane.requests.at(-1).headers['If-None-Match'], undefined);
  }
  for (const wait of [3600, 7200, 14400, 15000, 15000]) {
    await pane.respond(Response.json({}, { status: 503 }));
    assert.equal(pane.label(), '重连中');
    assert.deepEqual([...pane.timers.values()], [wait]);
    pane.fire(wait);
  }
  await pane.push({ status: 'working' });
  assert.equal(pane.label(), '实时');
  assert.deepEqual([...pane.timers.values()], [1800]);
  const BroadcastChannel = paneChannel();
  const global = await paneWindow(t, { BroadcastChannel, isGlobalView: true });
  const etag = await global.push({ status: 'waiting' });
  assert.equal(BroadcastChannel.messages.length, 0);
  global.fire(2500);
  assert.deepEqual(global.requests.map(r => r.path), ['/api/graph?window=24h', '/api/graph?window=24h']);
  assert.equal(global.requests[1].headers['If-None-Match'], etag);
});

test('host graph and seat share ConversationService refreshes, supplements and the two-second cache', async t => {
  const f = sample(t);
  const listed = 'name:listed';
  const supplemented = 'name:supplemented';
  const first = fixtureSid(1);
  const second = fixtureSid(2);
  const extraIds = Array.from({ length: 11 }, (_, index) => fixtureSid(index + 3));
  f.writeHome('seats.json', { seats: {
    [listed]: { name: 'Listed seat', bound_sessions: [first] },
    [supplemented]: { name: 'Supplemented seat', bound_sessions: [second] },
    'name:zz-extra': { name: 'Extra seat', bound_sessions: [second, 'non-uuid', ...extraIds] },
  } });
  const before = imageOfTree(f.root);
  const requests = [];
  let clock = now;
  let title = 'First title token=fake-secret';
  let runState = 'RUN_STATE_RUNNING';
  let listFails = false;
  let getFails = false;
  const remote = await listen(t, createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    const payload = JSON.parse(body);
    requests.push({ url: req.url, method: req.method, headers: req.headers, payload });
    const response = (status, data) => {
      res.writeHead(status, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify(data));
    };
    if (req.url === conversationService + 'ListConversations') {
      response(listFails ? 503 : 200, { conversations: [{
        id: first, annotations: { title, tags: ['private tag'] },
        state: { runState, updateTime: iso(clock), summary: 'Private summary' },
      }], nextPageToken: 'another-page' });
    } else if (req.url === conversationService + 'GetConversation' && payload.conversationId === second) {
      response(getFails ? 503 : 200, {
        id: second, annotations: { title: 'Fetched separately' },
        state: { runState: 'RUN_STATE_RUNNING', updateTime: 'bad time' },
      });
    } else {
      response(req.url === conversationService + 'GetConversation' ? 404 : 405, {});
    }
  }));
  const env = {
    ANTIGRAVITY_SIDECAR_UI_TOKEN: 'sample-ui-token',
    ANTIGRAVITY_LS_ADDRESS: new URL(remote).host,
    ANTIGRAVITY_CSRF_TOKEN: 'sample-csrf-token',
  };
  const url = await listen(t, createOrgPaneServer({ store: store(f), env, now: () => clock }));
  const read = async path => {
    const response = await fetch(url + path, { headers: { 'X-Sidecar-Token': env.ANTIGRAVITY_SIDECAR_UI_TOKEN } });
    assert.equal(response.status, 200);
    return response.json();
  };
  const graph = () => read('/api/graph');
  const seat = id => read('/api/seat?id=' + encodeURIComponent(id));
  const [firstGraph, , concurrent] = await Promise.all([graph(), seat(supplemented), graph()]);
  assert.equal(firstGraph.etag, concurrent.etag);
  const listedSeat = findSeat(firstGraph, listed);
  assert.equal(listedSeat.status, 'working');
  assert.equal(listedSeat.name, 'First title token=[redacted]');
  assert.equal(listedSeat.lastActiveAt, iso(now));
  const detail = (await seat(supplemented)).seat;
  assert.equal(detail.name, 'Fetched separately');
  assert.equal(detail.status, 'working');
  assert.equal(detail.lastActiveAt, null);
  assert.doesNotMatch(JSON.stringify(firstGraph), /fake-secret|sample-csrf-token|private tag|Private summary/);
  const listCalls = () => requests.filter(call => call.url === conversationService + 'ListConversations');
  const getCalls = () => requests.filter(call => call.url === conversationService + 'GetConversation');
  assert.equal(listCalls().length, 1);
  assert.deepEqual(listCalls()[0].payload, { pageSize: 100, includeArchived: false });
  assert.deepEqual(getCalls().map(call => call.payload.conversationId).sort(),
    [second, ...extraIds.slice(0, 9)].sort());
  assert.equal(requests.length, 11);
  for (const call of requests) {
    assert.equal(call.method, 'POST');
    assert.equal(call.headers['content-type'], 'application/json');
    assert.equal(call.headers['connect-protocol-version'], '1');
    assert.equal(call.headers['x-antigravity-csrf-token'], env.ANTIGRAVITY_CSRF_TOKEN);
  }

  title = 'Second title';
  runState = 'RUN_STATE_IDLE';
  getFails = true;
  clock += 1_999;
  assert.equal((await graph()).etag, firstGraph.etag);
  assert.equal(listCalls().length, 1);
  clock += 1;
  const conditional = await fetch(url + '/api/graph', { headers: {
    'X-Sidecar-Token': env.ANTIGRAVITY_SIDECAR_UI_TOKEN, 'If-None-Match': firstGraph.etag,
  } });
  assert.equal(conditional.status, 200);
  const refreshed = await conditional.json();
  assert.equal(findSeat(refreshed, listed).name, title);
  assert.equal(findSeat(refreshed, listed).status, 'waiting');
  assert.equal(findSeat(refreshed, supplemented).name, 'Fetched separately');
  assert.notEqual(refreshed.etag, firstGraph.etag);
  assert.equal(listCalls().length, 2);
  assert.equal(getCalls().length, 20);

  clock += 2_000;
  listFails = true;
  assert.equal((await graph()).etag, refreshed.etag);
  assert.equal(listCalls().length, 3);
  assert.equal((await seat(listed)).seat.name, title);
  assert.equal(getCalls().length, 20);
  assert.deepEqual(imageOfTree(f.root), before);
});

test('ConversationService refuses other addresses, missing tokens and synthetic fixture access', async t => {
  const f = sample(t);
  const auth = { ANTIGRAVITY_SIDECAR_UI_TOKEN: 'sample-ui-token', ANTIGRAVITY_CSRF_TOKEN: 'sample-csrf-token' };
  const cases = [
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: '192.0.2.1:1234' } },
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: 'localhost.example:1234' } },
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: 'localhost:1234@192.0.2.1:1234' } },
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: '127.0.0.2:1234' } },
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:1234/path' } },
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: '[::1]:65536' } },
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:1234', ANTIGRAVITY_CSRF_TOKEN: '' } },
    { env: { ...auth, ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:1234' }, standalone: true, synthetic: true },
  ];
  let calls = 0;
  const unexpected = () => { calls++; return new Map(); };
  for (const options of cases) {
    const url = await serve(t, {
      store: store(f), fetch: unexpected, conversationClient: { getConversations: unexpected }, ...options,
    });
    const response = await fetch(url + '/api/graph?token=' + auth.ANTIGRAVITY_SIDECAR_UI_TOKEN);
    assert.equal(response.status, 200);
    assert.equal(findSeat(await response.json(), ids.backend).conversationTitle, '');
  }
  assert.equal(calls, 0);
  for (const address of ['127.0.0.1:1234', 'localhost:1234', '[::1]:1234']) {
    assert.ok(createConversationClient({ env: { ...auth, ANTIGRAVITY_LS_ADDRESS: address }, fetch: unexpected }));
  }
  const url = await listen(t, createOrgPaneServer({
    store: store(f), env: { ...auth, ANTIGRAVITY_LS_ADDRESS: 'localhost:1234' }, fetch: unexpected,
    conversationClient: {
      getConversations: () => new Map([['gov-main', { title: 'Injected title' }]]),
    },
  }));
  const response = await fetch(url + '/api/graph?token=' + auth.ANTIGRAVITY_SIDECAR_UI_TOKEN);
  assert.equal(response.status, 200);
  assert.equal(findSeat(await response.json(), ids.governance).name, 'Injected title');
  assert.equal(calls, 0);
});

test('the conversation cache stores only projected and redacted RPC fields', async () => {
  const sid = fixtureSid(1);
  const client = createConversationClient({
    env: { ANTIGRAVITY_LS_ADDRESS: '127.0.0.1:1234', ANTIGRAVITY_CSRF_TOKEN: 'sample-csrf-token' },
    fetch: async () => Response.json({ conversations: [{
      id: sid,
      annotations: { title: 'token=fake-secret ' + 'a'.repeat(120), tags: ['sample tag'] },
      state: { summary: 'password=fake-secret ' + 'b'.repeat(120), runState: 'RUN_STATE_IDLE', updateTime: iso(now) },
      metadata: { projectId: 'sample-project' },
    }] }),
  });
  const result = await eventually(() => client.getConversations(), map => map.has(sid));
  assert.deepEqual(result.get(sid), {
    title: 'token=[redacted] ' + 'a'.repeat(103),
    summary: 'password=[redacted] ' + 'b'.repeat(100),
    runState: 'RUN_STATE_IDLE',
    updateTime: now,
    completedAt: 0,
  });
});

test('a stalled ConversationService body times out while graph and seat return disk data', { timeout: 7000 }, async t => {
  const f = sample(t);
  const sid = fixtureSid(1);
  const seatId = 'name:sample';
  f.writeHome('seats.json', { seats: { [seatId]: { name: 'Sample seat', bound_sessions: [sid] } } });
  let callCount = 0;
  let stalled = true;
  let abort;
  let started;
  const requestAborted = new Promise(resolve => { abort = resolve; });
  const requestStarted = new Promise(resolve => { started = resolve; });
  let abortedAt = 0;
  let startedAt = 0;
  const remote = await listen(t, createServer((req, res) => {
    callCount++;
    req.resume();
    res.writeHead(200, { 'Content-Type': 'application/json' });
    if (stalled) {
      res.write('{"conversations":');
      started();
      return;
    }
    res.end(JSON.stringify({ conversations: [{ id: sid, annotations: { title: 'Recovered title' } }] }));
  }));
  let clockOffset = 0;
  const url = await serve(t, {
    store: store(f),
    now: () => Date.now() + clockOffset,
    fetch: (input, init) => {
      if (!startedAt) {
        startedAt = performance.now();
        init.signal.addEventListener('abort', () => {
          abortedAt = performance.now();
          abort();
        }, { once: true });
      }
      return fetch(input, init);
    },
    env: {
      ANTIGRAVITY_SIDECAR_UI_TOKEN: 'sample-ui-token', ANTIGRAVITY_LS_ADDRESS: new URL(remote).host,
      ANTIGRAVITY_CSRF_TOKEN: 'sample-csrf-token',
    },
  });
  const read = async path => {
    const response = await fetch(url + path, { headers: { 'X-Sidecar-Token': 'sample-ui-token' } });
    assert.equal(response.status, 200);
    return response.json();
  };
  const graph = () => read('/api/graph');
  const pendingGraph = graph();
  await requestStarted;
  const detail = await read('/api/seat?id=' + encodeURIComponent(seatId));
  assert.equal(abortedAt, 0);
  assert.equal(detail.seat.name, 'Sample seat');
  const initial = await pendingGraph;
  assert.equal(findSeat(initial, seatId).name, 'Sample seat');
  assert.equal(findSeat(initial, seatId).primarySession.canJump, true);
  assert.equal(callCount, 1);
  await requestAborted;
  assert.ok(abortedAt - startedAt > 1000);
  assert.ok(abortedAt - startedAt < 2500);

  assert.equal(findSeat(await graph(), seatId).name, 'Sample seat');
  assert.equal(callCount, 1);
  stalled = false;
  clockOffset += 2_000;
  assert.equal(findSeat(await graph(), seatId).name, 'Recovered title');
  assert.equal(callCount, 2);
});

test('HTTP only exposes allowlisted method/path pairs and keeps real data untouched', async t => {
  const f = sample(t);
  const before = imageOfTree(f.root);
  const url = await serve(t, { standalone: true, requireToken: false, store: store(f) });
  for (const [path, method] of [
    ['/_sidecar/send-message', 'POST'], ['/_sidecar/new-conversation', 'POST'],
    ['/api/graph', 'POST'], ['/api/seat', 'PUT'], ['/', 'DELETE'], ['/styles.css', 'HEAD'],
    ['/sidecar.json', 'GET'], ['/store.mjs', 'GET'], ['/test/org_pane.test.mjs', 'GET'],
    ['/%2Fapi%2Fgraph', 'GET'], ['/_sidecar/get-conversation-metadata', 'GET'],
    ['/api/seat?id=' + encodeURIComponent('../outside'), 'GET'],
  ]) {
    const response = await fetch(url + path, { method });
    assert.equal(response.status, 404, method + ' ' + path);
    await response.text();
  }
  for (const path of ['/', '/styles.css', '/app.js', '/preload.js', '/api/graph',
    '/api/seat?id=' + encodeURIComponent(ids.frontend)]) {
    const response = await fetch(url + path);
    assert.equal(response.status, 200);
    if (!path.startsWith('/api/')) {
      assert.equal(response.headers.get('cache-control'), 'no-cache');
      assert.equal(response.headers.get('content-security-policy'),
        "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; frame-ancestors *");
    }
    await response.text();
  }
  assert.deepEqual(imageOfTree(f.root), before);
});

test('metadata supports exactly 16 KiB and rejects larger fixed-length or chunked bodies', async t => {
  const f = sample(t);
  const url = await serve(t, { store: store(f), env: {
    ANTIGRAVITY_SIDECAR_UI_TOKEN: 'ui-token', ANTIGRAVITY_PROJECT_ID: 'project-id',
  } });
  const route = url + '/_sidecar/get-conversation-metadata';
  const headers = { 'X-Sidecar-Token': 'ui-token' };
  const exact = await fetch(route, { method: 'POST', headers, body: 'x'.repeat(16 * 1024) });
  assert.equal(exact.status, 200);
  assert.deepEqual(await exact.json(), { response: { conversationMetadata: { metadata: { projectId: 'project-id' } } } });
  const excess = await fetch(route, { method: 'POST', headers, body: 'x'.repeat(16 * 1024 + 1) });
  assert.equal(excess.status, 413);
  assert.deepEqual(await excess.json(), { error: 'body_too_large' });
  const chunked = await new Promise((resolve, reject) => {
    const req = request(route, { method: 'POST', headers }, response => {
      response.resume();
      response.on('end', () => resolve(response.statusCode));
    });
    req.on('error', reject);
    req.write(Buffer.alloc(16 * 1024));
    req.end('x');
  });
  assert.equal(chunked, 413);
});

test('graph bursts drain a six-socket keep-alive pool after both 200 and 304', { timeout: 5000 }, async t => {
  const server = createOrgPaneServer({ standalone: true, requireToken: false, store: store(sample(t)), env: {} });
  const path = await listen(t, server) + '/api/graph?window=24h';
  const agent = new Agent({ keepAlive: true, maxSockets: 6 });
  t.after(() => agent.destroy());
  const sockets = new Set();
  server.on('connection', socket => {
    sockets.add(socket);
    socket.once('close', () => sockets.delete(socket));
  });
  async function poll(etag) {
    const headers = etag ? { 'If-None-Match': etag } : {};
    const req = request(path, { agent, headers });
    req.end();
    const [res] = await once(req, 'response');
    res.resume();
    await once(res, 'end');
    assert.equal(res.statusCode, etag ? 304 : 200);
    assert.equal(res.httpVersion, '1.1');
    return res.headers.etag;
  }
  let validator;
  for (let i = 0; i < 2; i++) {
    const tags = await Promise.all(Array.from({ length: 12 }, () => poll(validator)));
    validator = tags[0];
    assert.ok(validator && tags.every(tag => tag === validator));
    await eventually(() => sockets.size, count => count === 0);
    assert.deepEqual(Object.keys(agent.freeSockets), []);
  }
});

test('conditional graph supports 304 without body and query-based unchanged responses', async t => {
  const f = sample(t);
  const url = await serve(t, { standalone: true, requireToken: false, store: store(f) });
  const path = url + '/api/graph?window=7d';
  const response = await fetch(path);
  const graph = await response.json();
  const etag = response.headers.get('etag');
  assert.equal(graph.etag, etag);
  assert.equal(response.headers.get('connection'), 'close');
  const hit = await fetch(path, { headers: { 'If-None-Match': '"other", W/' + etag } });
  assert.equal(hit.status, 304);
  assert.equal(hit.headers.get('etag'), etag);
  assert.equal(hit.headers.get('cache-control'), 'private, no-cache');
  assert.equal(hit.headers.get('connection'), 'close');
  assert.equal(await hit.text(), '');
  const query = await fetch(path + '&etag=' + encodeURIComponent(etag));
  assert.deepEqual(await query.json(), { unchanged: true, etag });
  const miss = await fetch(path + '&conversationId=backend-main', { headers: { 'If-None-Match': etag } });
  assert.equal(miss.status, 200);
  assert.equal(findSeat(await miss.json(), ids.backend).isCurrent, true);
  const invalid = await fetch(url + '/api/graph?window=today');
  assert.equal(invalid.status, 400);
  await invalid.text();
});

test('host CLI reports required environment and serves the SDK preload byte for byte', { timeout: 10_000 }, async t => {
  const f = sample(t);
  const invalid = spawnSync(process.execPath, [SIDE_CAR], { env: cleanEnv, encoding: 'utf8', timeout: 5000 });
  assert.notEqual(invalid.status, 0);
  assert.match(invalid.stderr, /ANTIGRAVITY_SIDECAR_WEB_PORT is required/);
  const sdk = join(f.root, 'sdk');
  mkdirSync(sdk);
  const original = Buffer.from('/* Unmodified SDK preload */\nwindow.sidecar = Object.freeze({});\n');
  writeFileSync(join(sdk, 'preload.js'), original);
  const moduleUrl = pathToFileURL(join(sdk, 'index.mjs')).href;
  const resolver = 'export function resolve(s, c, next) { return s === "sidecar_sdk" ? { url: ' +
    JSON.stringify(moduleUrl) + ', shortCircuit: true } : next(s, c); }';
  const loader = "import { register } from 'node:module'; register(" +
    JSON.stringify('data:text/javascript,' + encodeURIComponent(resolver)) + ', import.meta.url);';
  const { url } = await runCli(t, ['--import=data:text/javascript,' + encodeURIComponent(loader), SIDE_CAR], {
    ...cleanEnv, AGENT_KIT_HOME: f.home, ANTIGRAVITY_SIDECAR_WEB_PORT: '0', ANTIGRAVITY_SIDECAR_UI_TOKEN: 'a-host-token',
    ANTIGRAVITY_EXECUTABLE_DATA_DIR: join(f.root, 'sidecar_data', 'test-pane'),
  });
  const preload = await fetch(url + '/preload.js');
  assert.equal(preload.status, 200);
  assert.deepEqual(Buffer.from(await preload.arrayBuffer()), original);
  assert.equal((await (await fetch(url + '/api/graph?token=a-host-token')).json()).seats.length, 9);
});

test('standalone CLI serves fixture and mock preload, then removes its temporary directory', { timeout: 10_000 }, async t => {
  const prior = new Set(readdirSync('/tmp').filter(name => name.startsWith('org-pane-basic-')));
  const { url, child, exited } = await runCli(t, [SIDE_CAR, '--standalone', '--fixture', 'basic', '--port', '0']);
  const created = readdirSync('/tmp').filter(name => name.startsWith('org-pane-basic-') && !prior.has(name));
  assert.ok(created.length > 0);
  assert.match(await (await fetch(url + '/')).text(), /窗口协作图/);
  const preload = await (await fetch(url + '/preload.js')).text();
  const dispatched = [];
  const calls = [];
  const browser = {
    location: { search: '?conversationId=backend-main' },
    fetch: (...args) => calls.push(args),
    dispatchEvent: event => dispatched.push([event.type, event.detail.conversationId]),
  };
  runInNewContext(preload, {
    window: browser, URLSearchParams,
    CustomEvent: class {
      constructor(type, { detail }) { Object.assign(this, { type, detail }); }
    },
  });
  assert.equal(browser.sidecar.conversationId, 'backend-main');
  browser.sidecar.fetch('/api/graph');
  browser.sidecar.ui.toggleConversation('test-conversation');
  assert.deepEqual(calls, [['/api/graph']]);
  assert.deepEqual(dispatched, [['org-pane:mock-jump', 'test-conversation']]);
  assert.equal((await (await fetch(url + '/api/graph')).json()).seats.length, 9);
  assert.equal((await (await fetch(url + '/api/seat?id=' + encodeURIComponent(ids.backend))).json()).seat.id, ids.backend);
  child.kill('SIGTERM');
  assert.deepEqual(await exited, [0, null]);
  assert.ok(created.some(name => !existsSync(join('/tmp', name))));
});

test('standalone CLI defaults to synthetic data even when local roots are configured', { timeout: 10_000 }, async t => {
  const f = sample(t);
  const privateSeat = 'name:local-only-seat';
  const registry = persisted(f, 'seats.json');
  registry.seats[privateSeat] = { duty: 'local-only-duty' };
  f.writeHome('seats.json', registry);
  f.writeTranscript('backend-main', [{ type: 'ERROR_MESSAGE' }], Date.now());
  const { url } = await runCli(t, [SIDE_CAR, '--standalone'], {
    ...cleanEnv, AGENT_KIT_HOME: f.home,
    ANTIGRAVITY_EXECUTABLE_DATA_DIR: join(f.root, 'sidecar_data', 'test-pane'),
  });
  const response = await fetch(url + '/api/graph');
  assert.equal(response.status, 200);
  const graph = await response.json();
  assert.deepEqual(graph.seats.map(seat => seat.id).sort(), Object.values(ids).sort());
  assert.equal(findSeat(graph, ids.backend).status, 'working');
  const detail = await fetch(url + '/api/seat?id=' + encodeURIComponent(privateSeat));
  assert.equal(detail.status, 404);
  await detail.text();
});

test('standalone CLI requires a token for every option selecting local data', t => {
  const f = sample(t);
  for (const flags of [['--home', f.home], ['--brain', f.brainDir], ['--live'],
    ['--fixture', 'basic', '--home', f.home]]) {
    const launch = spawnSync(process.execPath, [SIDE_CAR, '--standalone', ...flags], {
      env: {
        ...cleanEnv, AGENT_KIT_HOME: f.home,
        ANTIGRAVITY_EXECUTABLE_DATA_DIR: join(f.root, 'sidecar_data', 'test-pane'),
      },
      encoding: 'utf8', timeout: 5000,
    });
    assert.ifError(launch.error);
    assert.equal(launch.status, 1, flags.join(' '));
    assert.match(launch.stderr, /ANTIGRAVITY_SIDECAR_UI_TOKEN is required.*standalone/);
    assert.doesNotMatch(launch.stdout, /listening/);
  }
});

test('standalone CLI honors explicit roots and authenticates business routes through mock preload', { timeout: 10_000 }, async t => {
  const f = sample(t);
  const token = 'local-preview-token';
  const { url } = await runCli(t, [SIDE_CAR, '--standalone', '--home', f.home, '--brain', f.brainDir], {
    ...cleanEnv, AGENT_KIT_HOME: join(f.root, 'unused'), ANTIGRAVITY_SIDECAR_UI_TOKEN: token,
  });
  const preload = await fetch(url + '/preload.js');
  assert.equal(preload.status, 200);
  const script = await preload.text();
  assert.ok(!script.includes(token));
  const location = new URL('/?conversationId=backend-main&token=' + encodeURIComponent(token), url);
  const browser = {
    location,
    fetch: (input, init) => fetch(input instanceof Request ? input : new URL(input, location), init),
  };
  runInNewContext(script, { window: browser, URL, URLSearchParams, Headers, Request });
  assert.equal(browser.sidecar.conversationId, 'backend-main');
  for (const [path, method] of [
    ['/api/graph', 'GET'],
    ['/api/seat?id=' + encodeURIComponent(ids.research), 'GET'],
    ['/_sidecar/get-conversation-metadata', 'POST'],
  ]) {
    const missing = await fetch(url + path, { method });
    assert.equal(missing.status, 401);
    assert.deepEqual(await missing.json(), { error: 'unauthorized' });
    const wrong = await fetch(url + path, { method, headers: { 'X-Sidecar-Token': 'wrong-token' } });
    assert.equal(wrong.status, 401);
    await wrong.text();
    const response = await browser.sidecar.fetch(path, { method, headers: { Accept: 'application/json' } });
    assert.equal(response.status, 200);
    const data = await response.json();
    if (path === '/api/graph') assert.equal(findSeat(data, ids.research).primarySession.canJump, true);
    if (path.startsWith('/api/seat')) assert.equal(data.seat.id, ids.research);
  }
  assert.equal(existsSync(join(f.root, 'unused')), false);
});

test('standalone --live reads configured local roots with token protection', { timeout: 10_000 }, async t => {
  const f = sample(t);
  const registry = persisted(f, 'seats.json');
  registry.seats['name:live-only-seat'] = { duty: 'live-only-duty' };
  f.writeHome('seats.json', registry);
  const { url } = await runCli(t, [SIDE_CAR, '--standalone', '--live'], {
    ...cleanEnv, AGENT_KIT_HOME: f.home, ANTIGRAVITY_SIDECAR_UI_TOKEN: 'live-token',
    ANTIGRAVITY_EXECUTABLE_DATA_DIR: join(f.root, 'sidecar_data', 'test-pane'),
  });
  const missing = await fetch(url + '/api/graph');
  assert.equal(missing.status, 401);
  await missing.text();
  const response = await fetch(url + '/api/graph?token=live-token');
  assert.equal(response.status, 200);
  assert.equal(findSeat(await response.json(), 'name:live-only-seat').duty, 'live-only-duty');
});

test('standalone server factory allows a test store to opt out of token protection explicitly', async t => {
  const f = sample(t);
  const options = {
    standalone: true, store: store(f), env: { ANTIGRAVITY_SIDECAR_UI_TOKEN: 'factory-token' },
  };
  const protectedUrl = await serve(t, options);
  const missing = await fetch(protectedUrl + '/api/graph');
  assert.equal(missing.status, 401);
  await missing.text();
  const authorized = await fetch(protectedUrl + '/api/graph?token=factory-token');
  assert.equal(authorized.status, 200);
  await authorized.text();
  const unprotectedUrl = await serve(t, { ...options, requireToken: false });
  const unprotected = await fetch(unprotectedUrl + '/api/graph');
  assert.equal(unprotected.status, 200);
  await unprotected.text();
});
