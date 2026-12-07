import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, rmSync, utimesSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { seatKey } from './store.mjs';

const MINUTE = 60_000;
const DAY = 24 * 60 * MINUTE;
const iso = ms => new Date(ms).toISOString();

export const BASIC_SEATS = Object.freeze({
  governance: 'dir:/org-demo/governance',
  journal: 'name:巡检',
  engineering: 'dir:/org-demo/engineering',
  product: 'name:产品主管',
  backend: 'name:后端',
  frontend: 'name:前端',
  research: 'name:需求研究',
  direct: 'name:值班',
  orphan: 'name:历史席位',
});

export function sessionFile(sid) {
  return createHash('sha1').update(sid).digest('hex').slice(0, 20) + '.json';
}

export function createBasicFixture({ now = Date.now(), parentDir = '/tmp' } = {}) {
  const root = mkdtempSync(join(parentDir, 'org-pane-basic-'));
  const home = join(root, 'agent-kit');
  const brainDir = join(root, 'brain');
  const cleanup = () => rmSync(root, { recursive: true, force: true });
  const put = (base, path, content, mtime = now) => {
    const target = join(base, path);
    mkdirSync(dirname(target), { recursive: true });
    writeFileSync(target, typeof content === 'string' ? content : JSON.stringify(content, null, 2) + '\n');
    utimesSync(target, mtime / 1000, mtime / 1000);
  };
  const writeHome = (path, content, mtime) => put(home, path, content, mtime);
  const writeSession = (sid, seat, extra = {}) => writeHome(join('state', 'sessions', sessionFile(sid)), {
    sid, seat, harness: 'antigravity', touched: (now - MINUTE) / 1000, ...extra,
  });
  const writeTranscript = (sid, steps, mtime) => put(
    brainDir, join(sid, '.system_generated', 'logs', 'transcript.jsonl'),
    typeof steps === 'string' ? steps : steps.map(row => JSON.stringify(row)).join('\n') + '\n', mtime,
  );

  const { governance, journal, engineering, product, backend, frontend, research, direct, orphan } = BASIC_SEATS;
  const retiredName = 'name:旧后端';
  try {
    writeHome('seats.json', {
      governance, governance_sessions: ['gov-main'], renamed: { [retiredName]: backend },
      pending: { 'name:数据': { name: '数据', duty: '核对业务口径' } },
      retired_domains: ['d-retired'],
      seats: {
        [governance]: { name: '总控', duty: '处理跨域事项' },
        [journal]: { name: '巡检', duty: '整理日报', tags: ['journal'], bound_sessions: ['journal-main'] },
        [engineering]: { name: '工程主管', duty: '分派工程事项', leads_domain: 'd-eng', lead_sessions: ['eng-main'], domain_epoch: 'lead-eng-v1' },
        [product]: { name: '产品主管', duty: '确认需求优先级', leads_domain: 'd-product', bound_sessions: ['product-main'] },
        [backend]: { name: '后端', duty: '维护服务接口', parent_domain: 'd-eng', bound_sessions: ['backend-main'], sessions: ['backend-history'], domain_epoch: 'backend-v2' },
        [frontend]: { name: '前端', duty: '维护面板交互', parent_domain: 'd-eng', domain_epoch: 'frontend-v1' },
        [research]: { name: '需求研究', duty: '核实用户需求', parent_domain: 'd-product', sessions: ['research-history'] },
        [direct]: { name: '值班', duty: '跟进值班事项' },
        [orphan]: { name: '历史席位', duty: '旧域遗留任务', parent_domain: 'd-retired' },
      },
    });
    writeHome('policy.json', {});
    writeHome('state/paused.json', { all: false, projects: ['/org-demo/product'], sessions: ['backend-history'] });
    writeSession('gov-main', governance);
    writeSession('journal-main', journal, { j: { start: (now - 2 * MINUTE) / 1000 } });
    writeSession('eng-main', engineering, { project: '/org-demo/engineering' });
    writeSession('product-main', product, { project: '/org-demo/product' });
    writeSession('backend-main', retiredName, { touched: (now - 3 * MINUTE) / 1000 });
    writeSession('backend-history', backend, { harness: 'codex' });
    writeSession('frontend-main', frontend, { harness: 'claude', j: { start: (now - 2 * MINUTE) / 1000 } });
    writeSession('direct-main', direct, { harness: 'codex', touched: (now - DAY) / 1000 });
    writeTranscript('gov-main', [{ type: 'USER_INPUT' }, { type: 'PLANNER_RESPONSE', content: '已确认。' }], now - MINUTE);
    writeTranscript('journal-main', [
      { type: 'USER_INPUT' },
      { type: 'PLANNER_RESPONSE', tool_calls: [{ name: 'swarm_wait' }] },
      { type: 'GENERIC', status: 'DONE' },
    ], now - MINUTE);
    writeTranscript('backend-main', [{ type: 'USER_INPUT' }], now - MINUTE);
    writeTranscript('research-history', [{ type: 'ERROR_MESSAGE' }], now - MINUTE);

    const item = (id, kind, seat, handler, age, extra = {}) => ({
      id, kind, seat, handler, status: 'open', created_unix: (now - age) / 1000,
      text: '合成事项 ' + id, ...extra,
    });
    writeHome('governance/inbox.json', { items: [
      item('I-0001', 'proposal', retiredName, 'd-eng', MINUTE),
      item('I-0002', 'crossseat', backend, 'd-eng', 2 * MINUTE, { ref: frontend }),
      item('I-0003', 'admit', frontend, 'd-eng', 3 * MINUTE, { blocking: true }),
      item('I-0004', 'daily-review', '', 'review', 4 * MINUTE),
      item('I-0005', 'error', frontend, 'governance', 5 * MINUTE, {
        ref: 'E-0001', history: [{ handler: 'd-eng', note: '升级为组织事项', at: iso(now - MINUTE) }],
      }),
      item('I-0006', 'proposal', backend, 'd-eng', 8 * DAY),
      item('I-0007', 'proposal', frontend, 'd-eng', 2 * MINUTE, { status: 'closed', by: engineering, closed: iso(now - MINUTE) }),
      item('I-0008', 'proposal', retiredName, 'd-eng', 6 * MINUTE),
      item('I-0009', 'digest', journal, 'governance', 2 * DAY, { status: 'closed', by: governance, closed: iso(now - 2 * DAY) }),
    ] });
    writeHome('governance/errors.json', { items: [
      { id: 'E-0001', status: 'open', seat: frontend, source: 'rule', at: iso(now - 5 * MINUTE), count: 1 },
    ] });

    // Exercise the metadata lookup even when the directory is named differently from seatKey().
    const backendFolder = join('seats', 'legacy-backend-folder');
    writeHome(join(backendFolder, 'seat.json'), { seat: retiredName });
    writeHome(join(backendFolder, 'todo.md'), '- [ ] 核对接口\n  verify: node --test\n  open-if: 数据结构有变动\n');
    writeHome(join(backendFolder, 'inbox.json'), { items: [
      { id: 'N-0001', text: '请看接口核对结果', domain: 'd-eng', domain_epoch: 'backend-v2', created: iso(now - MINUTE) },
      { id: 'N-0002', text: '上一轮域归属的通知', domain: 'd-eng', domain_epoch: 'backend-v1' },
    ] });
    writeHome(join('seats', seatKey(frontend), 'inbox.json'), { items: [
      { id: 'N-0001', ref: 'I-0007', text: '提议已关闭', global_notice: true, created: iso(now - MINUTE) },
      { id: 'N-0002', ref: 'I-0001', text: '普通通知', global_notice: true, created: iso(now - MINUTE) },
    ] });
    const date = new Date(now);
    const day = [date.getFullYear(), date.getMonth() + 1, date.getDate()].map(n => String(n).padStart(2, '0')).join('-');
    writeHome('state/journal/' + day + '.jsonl', JSON.stringify({
      id: 'backend-turn-1', seat: retiredName, start: iso(now - 2 * MINUTE), end: iso(now - MINUTE),
      status: 'done', prompt: '请核对接口。', reply: '接口已核对。', nwrites: 1, ncmds: 2, commits: 0, tests: { ok: 1 }, blocks: {},
    }) + '\n');
    return { root, home, brainDir, cleanup, writeHome, writeSession, writeTranscript };
  } catch (error) {
    cleanup();
    throw error;
  }
}
