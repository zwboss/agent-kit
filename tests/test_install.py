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

    def test_plan_asks_at_most_two_questions_and_writes_nothing(self):
        from agentkit import install, store
        p = install.plan()
        self.assertEqual([q['id'] for q in p['questions']], ['manage', 'daily'])
        self.fake_claude()
        p = install.plan()
        self.assertEqual([q['id'] for q in p['questions']], ['manage', 'daily'])
        self.assertIn('claude', p['harnesses'])
        code, out, _ = self.cli('init', '--plan')
        self.assertEqual(code, 0)
        code, out, _ = self.cli('init', '--dry-run', '--yes', '--harness', '', '--daily', 'none')
        self.assertEqual(code, 0, out)
        self.assertFalse(store.home().exists())
        code, out, _ = self.cli('init', '--yes', '--harness', '', '--daily', '25:99')
        self.assertEqual(code, 2)
        self.assertFalse(store.home().exists())

    def test_apply_fresh_writes_the_seed_norm(self):
        from agentkit import config, install, norms, store
        out = install.apply(harnesses=[], manage=True, daily='none')
        self.assertTrue((store.home() / '.git').exists())
        text = norms.global_file().read_text()
        self.assertIn('Whatever I ask of you once', text)
        self.assertNotIn('Ask the user before', text)
        self.assertEqual(config.config()['harnesses'], [])
        self.assertTrue((Path(self.tmp / 'home' / '.local' / 'bin' / 'agent-kit')).is_symlink())
        self.assertTrue(any('no scheduled job' in x for x in out))

    def test_someone_elses_program_is_left_alone(self):
        from agentkit import install
        target = Path(self.tmp / 'home' / '.local' / 'bin' / 'agent-kit')
        target.parent.mkdir(parents=True)
        target.write_text('#!/bin/sh\necho other\n')
        out = install.apply(harnesses=[], daily='none')
        self.assertEqual(target.read_text(), '#!/bin/sh\necho other\n')
        self.assertTrue(any('left alone' in x for x in out))

    def test_claude_memory_is_switched_off_and_restored(self):
        from agentkit import install
        self.fake_claude()
        settings = Path(self.tmp / 'home' / '.claude' / 'settings.json')
        settings.write_text(json.dumps({'theme': 'dark', 'autoMemoryEnabled': True}))
        install.apply(harnesses=['claude'], manage=True, daily='none', shells=False)
        d = json.loads(settings.read_text())
        self.assertEqual((d['autoMemoryEnabled'], d['autoDreamEnabled'], d['theme']), (False, False, 'dark'))
        install.uninstall(shells=False)
        d = json.loads(settings.read_text())
        self.assertEqual(d, {'theme': 'dark', 'autoMemoryEnabled': True})

    def test_no_means_memory_stays_with_the_harnesses(self):
        from agentkit import config, install
        self.fake_claude()
        install.apply(harnesses=['claude'], manage=False, daily='none', shells=False)
        config._cache.clear()
        self.assertFalse(config.feature('memory'))
        self.assertFalse(Path(self.tmp / 'home' / '.claude' / 'settings.json').exists())
        self.assertIn('Reply in Chinese', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())

    def test_norms_untouched_when_the_norms_feature_is_off(self):
        from agentkit import install, norms, store
        self.fake_claude()
        store.ensure_repo()
        self.policy(features={'norms': False})
        install.apply(harnesses=[], manage=False, daily='none')
        self.assertFalse(norms.global_file().exists())
        self.assertNotIn('agent-kit:begin', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())

    def test_consolidate_takes_over_with_a_snapshot(self):
        from agentkit import govern, install, memory, norms, store
        self.fake_claude()
        codex = Path(self.tmp / 'home' / '.codex')
        codex.mkdir()
        (codex / 'AGENTS.md').write_text('codex only\n')
        store.ensure_repo()
        report = install.consolidate(['claude'])
        self.assertIn('Reply in Chinese.', norms.global_file().read_text())
        self.assertEqual(Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text().strip(), '')
        self.assertEqual((codex / 'AGENTS.md').read_text(), 'codex only\n')  # not installed there: untouched
        snap = list(store.path('import').rglob('CLAUDE.md'))
        self.assertTrue(snap and 'Reply in Chinese.' in snap[0].read_text())
        d = memory.seat_dir(f'dir:{self.project.resolve()}')
        self.assertTrue((d / 'deploy.md').exists())
        fm, _ = memory.parse(d / 'style.md')
        self.assertEqual(fm['type'], 'decision')
        review = [x for x in govern.open_items() if x['kind'] == 'proposal']
        self.assertTrue(review and 'style.md' in review[0]['text'])
        self.assertTrue(any('imported 2 notes' in x for x in report))
        norms.render(['claude'])
        self.assertIn('Reply in Chinese.', Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md').read_text())
        # a second take-over the same day keeps the first snapshot and does not overwrite same-named notes
        install.consolidate(['claude'])
        self.assertEqual(len(list(store.path('import').iterdir())), 2)
        self.assertTrue((d / 'deploy-2.md').exists())

    def test_memory_of_an_unknown_project_stays_in_the_snapshot(self):
        from agentkit import govern, install, memory, store
        h = Path(self.tmp / 'home')
        proj = h / '.claude' / 'projects' / '-gone'
        (proj / 'memory').mkdir(parents=True)
        (proj / 'memory' / 'x.md').write_text('---\nname: x\ndescription: d\nmetadata:\n  type: fact\n---\n\nb\n')
        store.ensure_repo()
        install.consolidate(['claude'])
        self.assertEqual(memory.notes(memory.global_dir()), [])
        self.assertTrue(any('belong to no project' in x['text'] for x in govern.open_items()))

    def test_uninstall_leaves_data_and_user_text(self):
        from agentkit import install, norms
        self.fake_claude()
        install.apply(harnesses=[], daily='none')
        norms.render(['claude'])
        f = Path(self.tmp / 'home' / '.claude' / 'CLAUDE.md')
        self.assertTrue(norms.BLOCK.search(f.read_text()))
        install.uninstall(shells=False)
        self.assertFalse(norms.BLOCK.search(f.read_text()))
        self.assertTrue(norms.global_file().exists())
        self.assertFalse(Path(self.tmp / 'home' / '.local' / 'bin' / 'agent-kit').exists())


if __name__ == '__main__':
    unittest.main()
