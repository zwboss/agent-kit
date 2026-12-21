// Project the same snapshot as the desktop panel. Keep commands and transcripts out of it.
import {pathToFileURL} from 'node:url';
import {resolve} from 'node:path';
const {OrgPaneStore, UUID_SID} = await import(pathToFileURL(resolve(process.argv[2])));
const store = new OrgPaneStore();
const graph = store.graph({window: process.argv[3]});
const parents = new Map(graph.structuralEdges.map(e => [e.to, e.from]));
const seats = graph.seats.filter(s => s.registered).map(s => {
  const ids = new Set(s.sessions.filter(x => x.harness === 'antigravity'
    && x.canJump && x.bound && UUID_SID.test(x.sid)).map(x => x.sid));
  return {
    id: s.id, name: s.registryName || s.name, role: s.role,
    parent: parents.get(s.id) || '', status: s.status,
    ended: s.turnEnded, duty: s.duty, sid: ids.size === 1 ? [...ids][0] : ''
  };
});
const flows = graph.flows.map(({from, to, kind, status, text, blocking}) => ({
  from, to, kind, text: text?.slice(0, 240), blocking,
  state: status === 'closed' ? 'done' : status
}));
process.stdout.write(JSON.stringify({seats, flows, older: graph.olderOpenCount}));
