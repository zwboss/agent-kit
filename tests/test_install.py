"""The installer in a throwaway HOME: what it asks, what it writes, and how it takes over existing files."""
import json
import unittest
from pathlib import Path

from helpers import Home


class Install(Home):
    def fake_claude(self):
        h = Path(self.tmp / 'home')
        (h / '.claude').mkdir()
        (h / '.claude' / 'CLAUDE.md').write_text('# My rules\n- Reply in Chinese.\n')
        proj = h / '.claude' / 'projects' / '-tmp-proj'
        (proj / 'memory').mkdir(parents=True)
        (proj / 's.jsonl').write_text(json.dumps({'type': 'user', 'cwd': str(self.project)}) + '\n')
        (proj / 'memory' / 'deploy.md').write_text('---\nname: deploy\ndescription: Where releases go\nmetadata:\n  type: project\n---\n\nStaging first.\n')
        (proj / 'memory' / 'style.md').write_text('---\nname: style\ndescription: Code style the user wants\nmetadata:\n  type: feedback\n---\n\nAlways use tabs.\n')
        (proj / 'memory' / 'MEMORY.md').write_text('- [deploy](deploy.md)\n')

    def test_plan_lists_the_questions(self):
        from agentkit import install
        p = install.plan()
        self.assertEqual([q['id'] for q in p['questions']], ['daily', 'must_ask'])  # nothing to take over yet
        self.fake_claude()
        p = install.plan()
        self.assertEqual([q['id'] for q in p['questions']], ['consolidate', 'daily', 'must_ask'])
        self.assertIn('claude', p['harnesses'])

    def test_apply_fresh(self):
        from agentkit import config, install, norms, store
        out = install.apply(harnesses=[], consolidate_existing=False, daily='none', must_ask=['changing production'])
        self.assertTrue((store.home() / '.git').exists())
        self.assertIn('changing production', norms.global_file().read_text())
        self.assertEqual(config.config()['harnesses'], [])
        self.assertTrue((Path(self.tmp / 'home' / '.local' / 'bin' / 'agent-kit')).is_symlink())
        self.assertTrue(any('no scheduled job' in x for x in out))

    def test_norms_untouched_when_the_norms_feature_is_off(self):
        from agentkit import install, norms, store
        self.fake_claude()
        store.ensure_repo()
        self.policy(features={'norms': False})
        install.apply(harnesses=[], daily='none')
        self.assertFalse(norms.global_file().exists())
        self.assertNotIn('agent-kit:begin', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())

    def test_consolidate_takes_over_with_a_snapshot(self):
        from agentkit import govern, install, memory, norms, store
        self.fake_claude()
        store.ensure_repo()
        report = install.consolidate()
        self.assertIn('Reply in Chinese.', norms.global_file().read_text())
        self.assertEqual(Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text().strip(), '')
        snap = list(store.path('import').rglob('CLAUDE.md'))
        self.assertTrue(snap and 'Reply in Chinese.' in snap[0].read_text())
        d = memory.seat_dir(f'dir:{self.project.resolve()}')
        self.assertTrue((d / 'deploy.md').exists())
        fm, _ = memory.parse(d / 'style.md')
        self.assertEqual(fm['type'], 'decision')
        self.assertEqual(memory.lint(d)[0], [])
        review = [x for x in govern.open_items() if x['kind'] == 'proposal']
        self.assertTrue(review and 'style.md' in review[0]['text'])
        self.assertTrue(any('imported 2 notes' in x for x in report))
        norms.render(['claude'])
        self.assertIn('Reply in Chinese.', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())

    def test_uninstall_leaves_data_and_user_text(self):
        from agentkit import install, norms
        self.fake_claude()
        install.apply(harnesses=[], daily='none', must_ask=['x'])
        norms.render(['claude'])
        f = Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md')
        self.assertTrue(norms.BLOCK.search(f.read_text()))
        install.uninstall(shells=False)
        self.assertFalse(norms.BLOCK.search(f.read_text()))
        self.assertIn('My rules', f.read_text())
        self.assertTrue(norms.global_file().exists())


if __name__ == '__main__':
    unittest.main()
