import { test } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { createBasicFixture } from '../org_pane/fixtures.mjs';
import { OrgPaneStore } from '../org_pane/store.mjs';

const file = name => fileURLToPath(new URL(name, import.meta.url));

for (const window of ['24h', '7d', 'open']) {
  test('desktop parity ' + window, () => {
    const fixture = createBasicFixture();
    try {
      const graph = new OrgPaneStore(fixture).graph({window});
      const data = JSON.parse(execFileSync(process.execPath, [
        file('source.mjs'), file('../org_pane/store.mjs'), window
      ], {env: { HOME: fixture.root, AGENT_KIT_HOME: fixture.home,
        ANTIGRAVITY_APP_DATA_DIR: fixture.root }}));
      const seats = graph.seats.filter(s => s.registered);
      assert.deepEqual(data.seats.map(s => s.id), seats.map(s => s.id));
      assert.deepEqual(data.flows.map(f => [f.from, f.to, f.kind]),
        graph.flows.map(f => [f.from, f.to, f.kind]));
      assert.equal(data.older, graph.olderOpenCount);
      for (const seat of data.seats) {
        assert.equal(seat.parent, graph.structuralEdges.find(e => e.to === seat.id)?.from ?? '');
        assert.equal('sessions' in seat, false);
      }
    } finally {
      fixture.cleanup();
    }
  });
}
