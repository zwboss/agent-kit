import { createHash } from 'node:crypto';
import {
  closeSync, constants, fstatSync, openSync, readdirSync, readFileSync, readlinkSync, readSync,
  realpathSync, statSync,
} from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';

const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;
const ACTIVE = 5 * MINUTE;
const MAX_JOURNAL_TURN_AGE = 2 * 60 * MINUTE;
const TOOL_ERROR_GRACE = 30_000;
const WINDOWS = new Map([['24h', DAY], ['7d', 7 * DAY], ['open', Infinity]]);
const SAFE_SID = /^[A-Za-z0-9][A-Za-z0-9_.-]*$/;
export const UUID_SID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DOMAIN_ID = /^d-[a-z0-9][a-z0-9-]*$/;
const SWARM_WAIT = /(?:^|[_:./-])swarm_wait$/;
const PROPOSALS = new Set(['proposal', 'admit', 'admit-review', 'confirm', 'selfcheck']);
const DAILY = new Set(['daily-review', 'digest']);
const ERRORS = new Set(['error', 'escalate']);
const NOTICE_LABEL = '待投递通知（发送方未记录）';
const EMPTY = Object.freeze({});

const object = value => value && typeof value === 'object' && !Array.isArray(value);
const record = value => object(value) ? value : EMPTY;
export const string = value => typeof value === 'string' ? value : '';
const array = value => Array.isArray(value) ? value : [];
const rows = value => array(record(value).items).filter(object);
const validSid = value => typeof value === 'string' && SAFE_SID.test(value);
const own = (value, key) => Object.hasOwn(value, key) ? value[key] : undefined;
const compare = (a, b) => a < b ? -1 : a > b ? 1 : 0;
const sha1 = text => createHash('sha1').update(text).digest('hex');

function validSeat(id) {
  return typeof id === 'string' && (id.startsWith('name:') && id.slice(5).trim() !== '' ||
    id.startsWith('dir:') && isAbsolute(id.slice(4)));
}

export function timestamp(value) {
  if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
    const ms = value < 1e11 ? value * 1000 : value;
    return ms <= 8.64e15 ? ms : 0;
  }
  const parsed = typeof value === 'string' ? Date.parse(value) : NaN;
  return Number.isFinite(parsed) ? parsed : 0;
}

const iso = value => value ? new Date(value).toISOString() : null;
const createdAt = item => timestamp(item.created_unix) || timestamp(item.created) || timestamp(item.at);
const isOpen = item => item.status === 'open';

// Apply a public projection before caching responses. Disk summaries can contain credentials too.
const secretPatterns = [
  /-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)/g,
  /\b(?:(?:AKIA|ASIA)[0-9A-Z]{16}|gh[pousr]_[\w]{30,}|github_pat_[\w]{30,}|sk-[\w-]{20,}|xox[abprs]-[\w-]{10,}|AIza[\w-]{30,}|glpat-[\w-]{20,}|npm_[\w-]{30,}|pypi-[\w-]{30,}|eyJ[\w-]{10,}\.eyJ[\w-]{10,}\.[\w-]+)\b/g,
  /(?<![\w/+=-])(?=[\w+=-]*[a-z])(?=[\w+=-]*[A-Z])(?=[\w+=-]*\d)[A-Za-z0-9_+=-]{40,}(?![\w/+=-])/g,
];
const credentialName = String.raw`[\w-]*(?:api[_-]?key|token|secret|passw(?:or)?d|passwd|pwd|cookie|credential|private[_-]?key|access[_-]?key)[\w-]*`;
const assignments = new RegExp('\\b(' + credentialName + String.raw`["']?\s*[:=]\s*["']?)(?!\[redacted)[^\s"'&,;]{4,}`, 'gi');
const flags = new RegExp('(--?' + credentialName + String.raw`\s+)(?!-|\[redacted)\S{4,}`, 'gi');

export function clean(value, limit = Infinity) {
  let text = string(value)
    .replace(/(\b[a-z][a-z0-9+.-]*:\/\/)[^/\s:@]+:[^/\s@]+@/gi, '$1[redacted]@')
    .replace(assignments, '$1[redacted]')
    .replace(flags, '$1[redacted]')
    .replace(/(\b(?:bearer|basic)\s+)[A-Za-z0-9._~+/=-]{12,}/gi, '$1[redacted]')
    .replace(/((?:密码|口令|密钥|令牌)\s*(?:[:：=是为]\s*)?)[^\s，。,;；]{4,}/gu, '$1[redacted]');
  for (const pattern of secretPatterns) text = text.replace(pattern, '[redacted]');
  return text.length > limit ? Array.from(text).slice(0, limit).join('') : text;
}

function resolveWithMissingSuffix(path, seen = new Set()) {
  try {
    return realpathSync.native(path);
  } catch {
    const parent = dirname(path);
    if (parent === path) return path;
    const resolvedParent = resolveWithMissingSuffix(parent, seen);
    const child = join(resolvedParent, basename(path));
    if (seen.has(child)) return child;
    let link;
    try {
      link = readlinkSync(child);
    } catch {
      return child;
    }
    seen.add(child);
    const target = isAbsolute(link) ? link : resolvedParent + sep + link;
    const resolved = resolveWithMissingSuffix(target, seen);
    seen.delete(child);
    return resolved;
  }
}

export function seatKey(seatId) {
  const colon = seatId.indexOf(':');
  const key = colon < 0 ? '' : seatId.slice(colon + 1);
  if (seatId.startsWith('name:')) {
    const slug = key.replace(/[^\p{L}\p{N}_-]+/gu, '-').replace(/^-+|-+$/g, '') || 'seat';
    return slug + '-' + sha1(key).slice(0, 4);
  }
  const path = key ? resolveWithMissingSuffix(isAbsolute(key) ? key : resolve(key)) : '';
  return (basename(path) || 'root') + '-' + sha1(path).slice(0, 6);
}

function inside(root, path) {
  const rel = relative(root, path);
  return rel !== '..' && !rel.startsWith('..' + sep) && !isAbsolute(rel);
}

const signature = stat => [stat.dev, stat.ino, stat.size, stat.mtimeMs].join(':');

// Paths are derived from trusted roots and validated names. Resolve the target before opening,
// then verify the opened descriptor still belongs to the same regular file.
class RootReader {
  constructor(root) {
    this.root = root ? resolveWithMissingSuffix(resolve(root)) : '';
    this.cache = new Map();
  }

  locate(path) {
    if (!this.root) return null;
    const target = realpathSync(join(this.root, path));
    return inside(this.root, target) ? target : null;
  }

  directory(path) {
    try {
      const target = this.locate(path);
      return target && statSync(target).isDirectory() ? target : null;
    } catch {
      return null;
    }
  }

  list(path) {
    try {
      const target = this.directory(path);
      return target ? readdirSync(target).sort(compare) : [];
    } catch {
      return [];
    }
  }

  read(path, parse) {
    try {
      const target = this.locate(path);
      if (!target) {
        this.cache.delete(path);
        return undefined;
      }
      const stat = statSync(target);
      if (!stat.isFile()) return undefined;
      const version = signature(stat);
      const cached = this.cache.get(path);
      if (cached?.version === version && cached.target === target) return cached.value;
      const fd = openSync(target, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
      try {
        const opened = fstatSync(fd);
        if (!opened.isFile() || signature(opened) !== version || this.locate(path) !== target ||
            signature(statSync(target)) !== version) return undefined;
        const value = parse(fd, stat);
        if (signature(fstatSync(fd)) !== version) return undefined;
        this.cache.set(path, { version, target, value });
        return value;
      } finally {
        closeSync(fd);
      }
    } catch {
      this.cache.delete(path);
      return undefined;
    }
  }

  json(path) {
    return this.read(path, fd => parseJSON(readFileSync(fd, 'utf8')));
  }

  prune(directory, livePaths) {
    const prefix = directory + sep;
    for (const path of this.cache.keys()) {
      if (path.startsWith(prefix) && !livePaths.has(path)) this.cache.delete(path);
    }
  }
}

function parseJSON(text) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

function parseJSONL(text) {
  return text.split('\n').map(parseJSON).filter(object);
}

function existingDirectory(path) {
  try {
    return statSync(path).isDirectory();
  } catch {
    return false;
  }
}

export function brainDirectory(options = {}) {
  const env = options.env ?? process.env;
  if (options.brainDir) return options.brainDir;
  if (env.ANTIGRAVITY_APP_DATA_DIR) {
    const cliBrain = join(resolve(env.ANTIGRAVITY_APP_DATA_DIR), 'brain');
    if (existingDirectory(cliBrain)) return cliBrain;
  }
  if (env.ANTIGRAVITY_EXECUTABLE_DATA_DIR) {
    let directory = resolve(env.ANTIGRAVITY_EXECUTABLE_DATA_DIR);
    while (directory !== dirname(directory)) {
      if (basename(directory) === 'sidecar_data') return join(dirname(directory), 'brain');
      directory = dirname(directory);
    }
  }
  for (const rel of [join('.gemini', 'antigravity', 'brain'), join('.gemini', 'antigravity-cli', 'brain')]) {
    const fallback = join(homedir(), rel);
    if (existingDirectory(fallback)) return fallback;
  }
  return '';
}

export function parseTodos(path, text) {
  const items = [];
  let current;
  const lines = text.split(/\r\n|[\n\r\v\f\u001c-\u001e\u0085\u2028\u2029]/u);
  for (const [index, line] of lines.entries()) {
    const item = /^- \[ \] (.+)$/u.exec(line);
    if (item) {
      current = { title: clean(item[1].trim()), line: index + 1, file: path };
      items.push(current);
      continue;
    }
    const field = /^\s+(verify|open-if|due|waiting|after):\s*(.*)$/u.exec(line);
    if (field && current) current[field[1].replace('-', '_')] = clean(field[2].trim());
    else if (line.trim() && !line.startsWith(' ')) current = undefined;
  }
  return items;
}

function toolCalls(step) {
  const raw = step.tool_calls;
  if (typeof raw === 'string' && raw.trim()) {
    const decoded = parseJSON(raw);
    return Array.isArray(decoded) ? decoded : [decoded ?? raw];
  }
  return Array.isArray(raw) ? raw : object(raw) ? [raw] : [];
}

function toolName(tool) {
  return string(tool?.name || tool?.function?.name || tool?.tool_name || tool?.tool || tool).trim();
}

function toolId(tool) {
  return string(tool?.tool_call_id || tool?.call_id || tool?.id);
}

function stepTimestamp(step) {
  return timestamp(step?.completed_at) || timestamp(step?.updated_at) ||
    timestamp(step?.created_at) || timestamp(step?.timestamp);
}

function transcriptState(steps) {
  let boundary = false;
  let turnEnded = false;
  let lastReplyAt = 0;
  let calls = [];
  for (const step of steps) {
    if (step.type === 'USER_INPUT') {
      boundary = true;
      turnEnded = false;
      calls = [];
    } else if (step.type === 'PLANNER_RESPONSE') {
      calls = toolCalls(step);
      turnEnded = calls.length === 0;
      boundary ||= turnEnded;
      if (turnEnded) lastReplyAt = stepTimestamp(step);
    } else if (step.type === 'GENERIC' && calls.length) {
      const id = toolId(step);
      const name = toolName(step);
      const index = id && calls.some(toolId) ? calls.findIndex(call => toolId(call) === id) :
        name ? calls.findIndex(call => toolName(call) === name) : 0;
      if (index !== -1) {
        const [call] = calls.splice(index, 1);
        if (SWARM_WAIT.test(toolName(call)) && step.status === 'DONE') {
          turnEnded = true;
          boundary = true;
          lastReplyAt = stepTimestamp(step);
        }
      }
    }
  }
  const last = steps.at(-1);
  return {
    boundary, turnEnded, lastReplyAt, hasStep: Boolean(last),
    modelError: last?.type === 'ERROR_MESSAGE',
    toolError: last?.status === 'ERROR' && last.type !== 'PLANNER_RESPONSE' && last.type !== 'USER_INPUT',
    errorAt: stepTimestamp(last),
  };
}

function readBlock(fd, length, position) {
  const buffer = Buffer.allocUnsafe(length);
  let offset = 0;
  while (offset < length) {
    const read = readSync(fd, buffer, offset, length - offset, position + offset);
    if (!read) break;
    offset += read;
  }
  return buffer.subarray(0, offset);
}

function parseTail(buffer, start) {
  if (start > 0) {
    const newline = buffer.indexOf(10);
    buffer = newline < 0 ? Buffer.alloc(0) : buffer.subarray(newline + 1);
  }
  return transcriptState(parseJSONL(buffer.toString('utf8')));
}

function readTranscript(fd, stat) {
  const initial = Math.max(0, stat.size - 64 * 1024);
  const tail = readBlock(fd, stat.size - initial, initial);
  let state = parseTail(tail, initial);
  if (initial && (!state.boundary || (!state.turnEnded && !state.lastReplyAt))) {
    const start = Math.max(0, stat.size - 256 * 1024);
    const prefix = readBlock(fd, initial - start, start);
    state = parseTail(Buffer.concat([prefix, tail]), start);
  }
  return { ...state, mtime: stat.mtimeMs };
}

function idMap(value) {
  return new Map(Object.entries(record(value)).filter(([id, info]) => validSeat(id) && object(info)));
}

function registry(home) {
  const raw = home.json('seats.json');
  const policy = record(home.json('policy.json'));
  const warnings = new Set();
  if (raw === undefined) warnings.add('seats_json_missing');
  else if (!object(raw) || !object(raw.seats) ||
      raw.pending !== undefined && !object(raw.pending) ||
      raw.renamed !== undefined && !object(raw.renamed) ||
      raw.governance && !validSeat(raw.governance)) warnings.add('seats_json_invalid');
  if (policy.seat_registry_import) warnings.add('imported_registry_not_merged');

  const data = record(raw);
  const entries = idMap(data.seats);
  const registered = new Set(entries.keys());
  const pending = idMap(data.pending);
  if (entries.size !== Object.keys(record(data.seats)).length ||
      pending.size !== Object.keys(record(data.pending)).length) warnings.add('seats_json_invalid');
  const aliases = record(data.renamed);
  function canonical(id) {
    const visited = new Set();
    while (validSeat(id) && !entries.has(id) && !pending.has(id) && own(aliases, id) !== undefined) {
      if (visited.has(id)) {
        warnings.add('cyclic_seat_rename');
        return '';
      }
      visited.add(id);
      id = own(aliases, id);
    }
    return validSeat(id) ? id : '';
  }
  for (const id of Object.keys(aliases)) canonical(id);

  const pinned = string(policy.governance_seat);
  const stored = canonical(data.governance);
  const nominated = pinned ? canonical(pinned.includes(':') ? pinned : 'name:' + pinned) : stored;
  if (nominated && !entries.has(nominated)) {
    warnings.add('governance_seat_not_registered');
    if (pinned) entries.set(nominated, EMPTY);
  }
  const governance = entries.has(nominated) ? nominated : '';
  const ids = [...entries.keys()].sort(compare);
  const reviewer = governance && ids.find(id => id !== governance && array(entries.get(id).tags).includes('journal')) || '';

  const retired = new Set(array(data.retired_domains));
  const leads = new Map();
  for (const id of ids) {
    const entry = entries.get(id);
    const domain = string(entry.leads_domain);
    if (id === governance || id === reviewer || entry.parent_domain || !DOMAIN_ID.test(domain) || retired.has(domain)) continue;
    if (leads.has(domain)) {
      // Ambiguous domains cannot be used to infer a parent or an inbox endpoint.
      leads.set(domain, '');
      warnings.add('duplicate_domain_lead');
    } else {
      leads.set(domain, id);
    }
  }
  for (const [domain, lead] of leads) {
    if (!lead) leads.delete(domain);
  }
  return {
    data, entries, registered, pending, ids, canonical, governance, stored, reviewer, leads, warnings,
    hasDomains: retired.size > 0 || [...entries.values()].some(entry => Boolean(entry.leads_domain)),
  };
}

function roleAndDomain(org, id, entry) {
  if (id === org.governance) return ['governance', ''];
  if (id === org.reviewer) return ['journal', ''];
  const parent = string(entry.parent_domain);
  const lead = string(entry.leads_domain);
  if (lead && org.leads.get(lead) === id) return ['lead', lead];
  if (parent && org.leads.has(parent)) return ['work', parent];
  return parent || lead ? ['orphan', parent || lead] : ['direct', ''];
}

function seatFolders(home, org) {
  const result = new Map();
  for (const key of home.list('seats')) {
    const meta = record(home.json(join('seats', key, 'seat.json')));
    const id = org.canonical(meta.seat);
    if (org.entries.has(id) && (meta.seat === id || !result.has(id))) result.set(id, key);
  }
  return result;
}

function loadSessions(home) {
  const directory = join('state', 'sessions');
  const sessions = new Map();
  const ephemeral = new Set();
  const livePaths = new Set();
  for (const name of home.list(directory)) {
    if (!/^[a-f0-9]{20}\.json$/.test(name)) continue;
    const path = join(directory, name);
    livePaths.add(path);
    const state = record(home.json(path));
    if (!validSid(state.sid) || name !== sha1(state.sid).slice(0, 20) + '.json') continue;
    if (state.ephemeral === true) ephemeral.add(state.sid);
    else sessions.set(state.sid, state);
  }
  home.prune(directory, livePaths);
  return { sessions, ephemeral };
}

function* boundSessions(org) {
  if (org.governance && org.governance === org.stored) {
    for (const sid of array(org.data.governance_sessions)) yield [org.governance, sid];
  }
  for (const id of org.ids) {
    const entry = org.entries.get(id);
    if (roleAndDomain(org, id, entry)[0] === 'lead') {
      for (const sid of array(entry.lead_sessions)) yield [id, sid];
    }
  }
  for (const id of org.ids) {
    if (id.startsWith('name:')) {
      for (const sid of array(org.entries.get(id).bound_sessions)) yield [id, sid];
    }
  }
}

function assignSessions(org, { sessions, ephemeral }) {
  const candidates = new Map(org.ids.map(id => [id, new Map()]));
  const owners = new Map();
  const add = (id, sid, bound) => {
    if (!validSid(sid) || ephemeral.has(sid) || owners.has(sid) && owners.get(sid) !== id) return;
    if (bound) owners.set(sid, id);
    const seat = candidates.get(id);
    if (!seat.has(sid)) seat.set(sid, bound);
  };
  for (const [id, sid] of boundSessions(org)) add(id, sid, true);
  for (const id of org.ids) {
    for (const sid of array(org.entries.get(id).sessions)) add(id, sid, false);
  }
  for (const [sid, state] of sessions) {
    const id = org.canonical(state.seat);
    if (org.entries.has(id)) add(id, sid, false);
  }
  return candidates;
}

function pauseScope(paused, sid, project) {
  if (paused.all === true) return 'all';
  if (project && array(paused.projects).includes(project)) return 'project';
  return array(paused.sessions).includes(sid) ? 'session' : null;
}

function sessionView(brain, sid, bound, state, id, paused, current, now, liveConv) {
  const logs = join(sid, '.system_generated', 'logs');
  const reported = string(state?.harness).toLowerCase();
  const transcript = !reported || reported === 'antigravity' ?
    brain.read(join(logs, 'transcript.jsonl'), readTranscript) : undefined;
  const nativeEvidence = liveConv || transcript ||
    ((!reported || reported === 'antigravity') && brain.directory(logs));
  const harness = reported || (nativeEvidence || (bound && UUID_SID.test(sid)) ? 'antigravity' : 'unknown');
  const touched = timestamp(state?.touched);
  const updateTime = liveConv?.updateTime;
  const liveAt = typeof updateTime === 'number' ? new Date(updateTime).getTime() || 0 : timestamp(updateTime);
  const at = Math.max(touched, transcript?.mtime ?? 0, liveAt);
  const transcriptReplyAt = transcript ? (transcript.lastReplyAt || (transcript.turnEnded ? transcript.mtime : 0)) : 0;
  // A later idle observation must not turn the same transcript reply into a new one.
  const replyAt = transcriptReplyAt || liveConv?.completedAt || 0;
  const runState = liveConv?.runState;
  const idle = runState === 'RUN_STATE_IDLE';
  const running = runState === 'RUN_STATE_RUNNING' || runState === 'RUN_STATE_CANCELLING';
  const turnEnded = Boolean(transcript?.turnEnded || (idle && replyAt > 0));
  const scope = pauseScope(paused, sid, string(state?.project) || (id.startsWith('dir:') ? id.slice(4) : ''));
  const journalStart = object(state?.j) ? timestamp(state.j.start) : 0;
  let active = running;
  if (!running && !idle) {
    active = transcript ? transcript.hasStep && !transcript.turnEnded && now - transcript.mtime < ACTIVE :
      touched && now - touched < ACTIVE &&
        journalStart > 0 && journalStart <= now && now - journalStart <= MAX_JOURNAL_TURN_AGE;
  }
  const error = runState !== 'RUN_STATE_RUNNING' && transcript && (transcript.modelError ||
    transcript.toolError && now - (transcript.errorAt || transcript.mtime) >= TOOL_ERROR_GRACE);
  const status = scope ? 'paused' : error ? 'error' : active ? 'working' : 'waiting';
  return {
    sid, harness, bound, canJump: harness === 'antigravity' && Boolean(bound || nativeEvidence),
    conversationTitle: liveConv?.title || '',
    isCurrent: sid === current,
    status, pausedScope: scope, lastActiveAt: iso(at),
    turnEnded, lastReplyAt: iso(replyAt),
  };
}

function sessionInfo(sessions) {
  sessions.sort((a, b) => Number(b.isCurrent) - Number(a.isCurrent) ||
    Number(b.bound) - Number(a.bound) || compare(b.lastActiveAt ?? '', a.lastActiveAt ?? '') ||
    compare(a.sid, b.sid));
  // Pause details and activity timestamps still describe the full session list.
  const paused = sessions.filter(session => session.pausedScope);
  const scopes = [...new Set(paused.map(session => session.pausedScope))];
  let pausedScope = null;
  if (paused.length && paused.length === sessions.length) pausedScope = scopes.length === 1 ? scopes[0] : 'all-sessions';
  else if (paused.length) pausedScope = 'partial';
  const lastActiveAt = sessions.reduce((latest, item) =>
    item.lastActiveAt && (!latest || item.lastActiveAt > latest) ? item.lastActiveAt : latest, null);
  const lastReplyAt = sessions.reduce((latest, item) =>
    item.lastReplyAt && (!latest || item.lastReplyAt > latest) ? item.lastReplyAt : latest, null);

  const boundSessions = sessions.filter(s => s.bound);
  const statusSessions = boundSessions.length ? boundSessions : sessions;
  const working = statusSessions.some(s => s.status === 'working');
  const error = statusSessions.some(s => s.status === 'error' &&
    (s.bound || !lastActiveAt || s.lastActiveAt === lastActiveAt));
  const allPaused = statusSessions.length > 0 && statusSessions.every(s => s.pausedScope);
  const status = working ? 'working' : error ? 'error' : allPaused ? 'paused' : sessions.length ? 'waiting' : 'unbound';

  const primarySession = sessions.find(item => item.canJump) ?? sessions[0] ?? null;
  const turnEnded = status === 'waiting' && (primarySession?.turnEnded ||
    sessions.some(item => item.lastActiveAt === lastActiveAt && item.turnEnded));
  return {
    sessions, status, lastActiveAt, lastReplyAt, turnEnded,
    statusDetail: { pausedScope, pausedSessionIds: paused.map(item => item.sid) },
    isCurrent: sessions.some(item => item.isCurrent),
    primarySession,
  };
}

function resolveHandler(org, route, fallback = true) {
  if (route === 'governance') return org.governance;
  if (route === 'review') return org.reviewer || org.governance;
  return org.leads.get(route) || (fallback ? org.governance : '');
}

function shapeInbox(org, item, errors) {
  const initiator = org.canonical(item.seat);
  const ref = string(item.ref);
  const route = string(item.handler) ||
    (DAILY.has(item.kind) || item.kind === 'proposal' && string(item.text).startsWith('[memory]') ? 'review' : 'governance');
  const history = array(item.history).filter(object);
  const error = errors.get(ref);
  const at = createdAt(item);
  const closedAt = timestamp(item.closed);
  return {
    id: clean(item.id), kind: clean(item.kind), status: clean(item.status),
    text: clean(item.text, 200), at: iso(Math.max(at, closedAt)),
    createdAt: iso(at), closedAt: iso(closedAt), ref: clean(ref),
    seatId: org.entries.has(initiator) ? initiator : null,
    handlerSeatId: resolveHandler(org, route) || null,
    blocking: item.blocking === true || item.blocking === undefined && ['admit', 'selfcheck'].includes(item.kind),
    errorId: error ? clean(ref) : null,
    errorStatus: error ? clean(error.status) : null,
    history: history.map((previous, i) => ({
      from: resolveHandler(org, previous.handler, false) || null,
      to: resolveHandler(org, history[i + 1]?.handler ?? route, false) || null,
      at: iso(timestamp(previous.at)), note: clean(previous.note, 200),
    })),
  };
}

function noticeIsValid(notice, org, seat, entry) {
  if (notice.delivered) return false;
  if (notice.global_notice === true) return true;
  if (!Object.hasOwn(notice, 'domain')) return !org.hasDomains;
  if (seat.role === 'orphan') return false;
  return notice.domain === seat.domainId && notice.domain_epoch === (seat.domainId ? string(entry.domain_epoch) : '');
}

function shapeNotice(notice, seat, org, closed) {
  const ref = string(notice.ref);
  const item = /^I-\d+$/.test(ref) ? closed.get(ref) : undefined;
  // govern.close names the closer in "by" and queues the receipt for the originating seat.
  const closer = item && org.canonical(item.by);
  const receipt = org.entries.has(closer) && org.canonical(item.seat) === seat.id;
  return {
    id: clean(notice.id), ref: clean(ref), text: clean(notice.text, 200),
    at: iso(createdAt(notice)), status: 'open',
    label: receipt ? '待投递回执' : NOTICE_LABEL,
    senderSeatId: receipt ? closer : null,
  };
}

function structure(org, seats) {
  const edges = [];
  const domains = [...org.leads].sort(([a], [b]) => compare(a, b)).map(([id, leadSeatId]) => ({
    id, leadSeatId, childSeatIds: [],
  }));
  const byDomain = new Map(domains.map(domain => [domain.id, domain]));
  for (const { id, role, domainId } of seats) {
    const domain = byDomain.get(domainId);
    if (role === 'work') {
      domain.childSeatIds.push(id);
      edges.push({ from: domain.leadSeatId, to: id, kind: 'domain' });
    } else if (org.governance) {
      const kind = { direct: 'direct', lead: 'govern', journal: 'review' }[role];
      if (kind) edges.push({ from: org.governance, to: id, kind });
    }
  }
  return { domains, structuralEdges: edges };
}

function inboxFlows(org, raw, item) {
  const flows = [];
  const add = (from, to, kind, at = item.at, hop = null) => {
    if (from && to) flows.push({ ...item, from, to, kind, sourceKind: item.kind, at, hop });
  };
  const recipient = org.canonical(raw.ref);
  const oldestHandler = item.history[0] ? item.history[0].from : item.handlerSeatId;
  if (DAILY.has(item.kind)) {
    add(item.seatId || (!raw.seat ? 'system:daily' : ''), item.handlerSeatId, item.kind);
  } else if (item.kind === 'crossseat' && org.entries.has(recipient)) {
    add(item.seatId, recipient, 'crossseat');
  } else if (ERRORS.has(item.kind)) {
    add(item.seatId, oldestHandler, item.kind, item.history.length ? item.createdAt : item.at);
  } else if (PROPOSALS.has(item.kind) || item.kind === 'crossseat') {
    add(item.seatId, oldestHandler, 'propose', item.history.length ? item.createdAt : item.at);
  }
  for (const [index, step] of item.history.entries()) {
    if (step.from !== step.to) add(step.from, step.to, 'escalate', step.at, index + 1);
  }
  return flows;
}

function byLatest(a, b) {
  return compare(b.at ?? '', a.at ?? '') || compare(a.id, b.id);
}

function aggregateFlows(all, window, now) {
  const flows = [];
  const edges = new Map();
  const older = new Set();
  const cutoff = now - WINDOWS.get(window);
  for (const flow of all) {
    if (window === 'open' && !isOpen(flow)) continue;
    if (window !== 'open') {
      const at = timestamp(flow.at);
      if (!at) continue;
      if (at < cutoff) {
        if (isOpen(flow)) older.add(flow.kind === 'receipt' ? JSON.stringify([flow.to, flow.id]) : flow.id);
        continue;
      }
    }
    flows.push(flow);
    const { from, to, kind } = flow;
    const key = JSON.stringify([from, to, kind]);
    if (!edges.has(key)) edges.set(key, {
      from, to, kind, openCount: 0, totalCount: 0, blockingCount: 0, latestAt: null, items: [],
    });
    const edge = edges.get(key);
    edge.totalCount++;
    if (isOpen(flow)) edge.openCount++;
    if (isOpen(flow) && flow.blocking) edge.blockingCount++;
    if (flow.at && (!edge.latestAt || flow.at > edge.latestAt)) edge.latestAt = flow.at;
    edge.items.push(flow);
  }
  for (const edge of edges.values()) edge.items.sort(byLatest);
  return { flows: flows.sort(byLatest), collabEdges: [...edges.values()], olderOpenCount: older.size };
}

function seatLabels(id, entry) {
  return {
    id, name: clean(entry.name) || clean(id.startsWith('dir:') ? basename(id.slice(4)) : id.slice(5)) || id,
    duty: clean(entry.duty),
    tags: array(entry.tags).filter(value => typeof value === 'string').map(value => clean(value)),
  };
}

function appendFor(map, key, item) {
  if (!key) return;
  if (!map.has(key)) map.set(key, []);
  map.get(key).push(item);
}

function dateKey(date) {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()].map(n => String(n).padStart(2, '0')).join('-');
}

const count = value => Number.isFinite(value) && value >= 0 ? value : 0;
const counters = value => Object.fromEntries(Object.entries(record(value))
  .filter(([, n]) => typeof n === 'number' && Number.isFinite(n))
  .map(([key, n]) => [clean(key, 80), count(n)]));

function recentTurns(home, org, id, now) {
  const directory = join('state', 'journal');
  const livePaths = new Set();
  const turns = [];
  const day = new Date(now);
  day.setHours(12, 0, 0, 0);
  for (let i = 0; i < 7; i++) {
    const path = join(directory, dateKey(day) + '.jsonl');
    livePaths.add(path);
    const lines = home.read(path, fd => parseJSONL(readFileSync(fd, 'utf8')));
    for (const row of array(lines)) {
      if (org.canonical(row.seat) === id) turns.push(row);
    }
    day.setDate(day.getDate() - 1);
  }
  home.prune(directory, livePaths);
  const at = row => timestamp(row.w) || timestamp(row.end) || timestamp(row.start);
  return turns.sort((a, b) => at(b) - at(a) || compare(string(b.id), string(a.id))).slice(0, 10).map(row => ({
    id: clean(row.id), start: typeof row.start === 'number' ? iso(timestamp(row.start)) : clean(row.start, 40),
    end: typeof row.end === 'number' ? iso(timestamp(row.end)) : clean(row.end, 40),
    status: clean(row.status, 40), prompt: clean(row.prompt, 240), reply: clean(row.reply, 240),
    nwrites: count(row.nwrites), ncmds: count(row.ncmds), commits: count(row.commits),
    tests: counters(row.tests), blocks: counters(row.blocks),
  }));
}

function publicError(item) {
  return {
    id: clean(item.id), status: clean(item.status), source: clean(item.source),
    said: clean(item.said, 200), context: clean(item.context, 200),
    at: iso(createdAt(item)), count: count(item.count),
  };
}

export class OrgPaneStore {
  constructor(options = {}) {
    const env = options.env ?? process.env;
    this.home = new RootReader(options.home || env.AGENT_KIT_HOME || join(homedir(), '.agent-kit'));
    this.brain = new RootReader(brainDirectory(options));
    this.now = options.now ?? Date.now;
  }

  boundConversationIds() {
    return [...boundSessions(registry(this.home))]
      .map(([, sid]) => sid).filter(sid => typeof sid === 'string' && UUID_SID.test(sid));
  }

  snapshot(current, now, liveConversations = new Map()) {
    const org = registry(this.home);
    const sessions = loadSessions(this.home);
    const candidates = assignSessions(org, sessions);
    const paused = record(this.home.json(join('state', 'paused.json')));
    const folders = seatFolders(this.home, org);
    const rawInbox = rows(this.home.json(join('governance', 'inbox.json')));
    const errors = new Map(rows(this.home.json(join('governance', 'errors.json')))
      .filter(item => /^E-\d+$/.test(string(item.id))).map(item => [item.id, item]));
    const closed = new Map(rawInbox.filter(item => item.status === 'closed').map(item => [item.id, item]));
    const inboxHandling = new Map();
    const inboxInitiated = new Map();
    const openErrors = new Map();
    const flows = [];
    for (const raw of rawInbox) {
      const item = shapeInbox(org, raw, errors);
      flows.push(...inboxFlows(org, raw, item));
      if (isOpen(item)) {
        appendFor(inboxHandling, item.handlerSeatId, item);
        appendFor(inboxInitiated, item.seatId, item);
      }
    }
    for (const item of errors.values()) {
      if (isOpen(item)) appendFor(openErrors, org.canonical(item.seat), publicError(item));
    }

    const details = new Map();
    const seats = org.ids.map(id => {
      const entry = org.entries.get(id);
      const [role, domainId] = roleAndDomain(org, id, entry);
      const seat = { ...seatLabels(id, entry), role, domainId, registered: org.registered.has(id) };
      const folder = join('seats', folders.get(id) ?? seatKey(id));
      const todoPath = join(folder, 'todo.md');
      const todos = this.home.read(todoPath, fd => parseTodos(todoPath, readFileSync(fd, 'utf8'))) ?? [];
      const pendingNotices = rows(this.home.json(join(folder, 'inbox.json')))
        .filter(notice => noticeIsValid(notice, org, seat, entry))
        .map(notice => shapeNotice(notice, seat, org, closed)).sort(byLatest);
      for (const notice of pendingNotices) {
        if (notice.senderSeatId) flows.push({
          id: notice.id, ref: notice.ref,
          text: notice.text, at: notice.at, status: notice.status, blocking: false,
          from: notice.senderSeatId, to: seat.id, kind: 'receipt',
        });
      }
      const handling = (inboxHandling.get(id) ?? []).sort(byLatest);
      const initiated = (inboxInitiated.get(id) ?? []).sort(byLatest);
      const problems = (openErrors.get(id) ?? []).sort(byLatest);
      const list = [...candidates.get(id)].map(([sid, bound]) =>
        sessionView(this.brain, sid, bound, sessions.sessions.get(sid), id, paused, current, now,
          liveConversations.get(sid)));
      const info = sessionInfo(list);
      const jumpable = list.filter(session => session.canJump);
      const registryName = seat.name;
      const conversationTitle = info.primarySession?.conversationTitle || '';
      Object.assign(seat, info, {
        registryName, conversationTitle,
        name: jumpable.length === 1 && conversationTitle ? conversationTitle : registryName,
        parentDomain: clean(entry.parent_domain),
        leadsDomain: clean(entry.leads_domain),
        counts: {
          todos: todos.length, pendingNotices: pendingNotices.length,
          inboxHandling: handling.length, inboxInitiated: initiated.length, openErrors: problems.length,
          blockingInbox: new Set([...handling, ...initiated].filter(item => item.blocking).map(item => item.id)).size,
        },
      });
      details.set(id, { seat, todos, pendingNotices, inboxHandling: handling, inboxInitiated: initiated, openErrors: problems });
      return seat;
    });
    return { org, seats, flows, details };
  }

  graph({ window = '24h', currentConversationId = '', liveConversations } = {}) {
    if (!WINDOWS.has(window)) return null;
    const now = this.now();
    const { org, seats, flows } = this.snapshot(currentConversationId, now, liveConversations);
    const filtered = aggregateFlows(flows, window, now);
    const graph = {
      window, seats, pendingSeats: [...org.pending].sort(([a], [b]) => compare(a, b))
        .map(([id, entry]) => seatLabels(id, entry)),
      governanceSeatId: org.governance || null, journalSeatId: org.reviewer || null,
      ...structure(org, seats),
      systemNodes: filtered.flows.some(flow => flow.from === 'system:daily') ?
        [{ id: 'system:daily', name: '定时巡检' }] : [],
      ...filtered, warnings: [...org.warnings],
    };
    const version = createHash('sha256').update(JSON.stringify(graph)).update(':' + Math.floor(now / ACTIVE)).digest('hex');
    return { ...graph, etag: '"' + version + '"' };
  }

  seat(id, { currentConversationId = '', liveConversations } = {}) {
    if (!validSeat(id)) return null;
    const now = this.now();
    const { org, details } = this.snapshot(currentConversationId, now, liveConversations);
    const detail = details.get(id);
    return org.registered.has(id) ? { ...detail, recentTurns: recentTurns(this.home, org, id, now) } : null;
  }
}
