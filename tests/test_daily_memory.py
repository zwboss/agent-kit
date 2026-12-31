from unittest.mock import patch

if __package__:
    from .helpers import Home
else:
    from helpers import Home

from agentkit import daily, govern, memory, seats, store, todo
from agentkit.i18n import t


class DailyMemory(Home):
    def test_domain_discovery_is_separate_and_skips_redirects(self):
        seat = memory.seat_dir('name:example')
        self.assertEqual(memory.domain_stores(), [])
        root = store.path('domains')
        a, b = memory.domain_dir('d-a'), memory.domain_dir('d-b')
        for d in (b, a, root / 'invalid' / 'memory', root / 'd-a.b' / 'memory'):
            d.mkdir(parents=True)
        memory.domain_home('d-empty').mkdir()
        (root / 'd-alias').symlink_to(a.parent)
        outside = memory.write_note(self.project, 'outside', 'Example', 'fact', 'Example.', verify='pwd')
        memory.domain_home('d-link').mkdir()
        memory.domain_dir('d-link').symlink_to(self.project)
        (a / 'link.md').symlink_to(outside)
        redirected = memory.domain_dir('d-index')
        redirected.mkdir(parents=True)
        (redirected / 'MEMORY.md').symlink_to(outside)
        self.assertEqual(memory.domain_stores(), [a, b])
        self.assertEqual(memory.all_stores(), [memory.global_dir(), seat])
        self.assertEqual(todo.pending(), [])
        self.assertEqual(todo.pending_items(), [])
        root.rename(self.tmp / 'other')
        root.symlink_to(self.tmp / 'other')
        self.assertEqual(memory.domain_stores(), [])

    def test_domain_pending_before_daily_preserves_each_source(self):
        seats.set_governance('name:control')
        for domain in ('d-a', 'd-b'):
            memory.write_note(memory.domain_dir(domain), 'check', 'Example', 'fact', 'Example.', verify='  pwd  ')
        self.assertEqual(todo.pending(), ['pwd'])
        items = todo.pending_items()
        self.assertEqual(items, [dict(cmd='pwd', seat=f'domain:{d}', source='memory', title='check.md')
                                 for d in ('d-a', 'd-b')])
        for item in items:
            self.assertIn(item['seat'], todo.format_unapproved_summary(items))
        todo.approve('pwd')
        self.assertEqual(todo.pending(), [])
        self.assertEqual(todo.pending_items(), [])

    def test_domain_daily_review_index_approval_and_failure(self):
        seats.set_governance('name:control')
        self.policy(features={'norms': False})
        d = memory.domain_dir('d-a')
        memory.write_note(d, 'old', 'Example', 'fact', '完成后删除', expires='2000-01-01')
        memory.write_note(d, 'check', 'Example', 'fact', 'Example.', verify='test -f .')
        memory.write_note(d, 'waiting', 'Example', 'fact', 'Example.', verify='pwd')
        (d / 'broken.md').write_text('No header.')
        todo.approve('test -f .')
        with patch.object(todo, 'run_verify', wraps=todo.run_verify) as run:
            summary = daily.run()
            run.assert_called_once_with('test -f .', '')
        result = store.read_json(store.state('daily.json'))
        review = result['review']
        expected = [t('memory.no-frontmatter', f='broken.md'),
                    t('memory.todo', f='old.md', line=2, word='完成后删'),
                    t('memory.expired', f='old.md', date='2000-01-01'),
                    t('memory.verify-failed', f='check.md', out='')]
        self.assertCountEqual(review['domains'], [f'domain:d-a: {line}' for line in expected])
        self.assertEqual(summary, t('daily.summary', todo=1, memory=4, fails=0))
        self.assertEqual(result['memory_verify'], [dict(title='domain:d-a/check.md', cmd='test -f .',
                                                        seat='domain:d-a', approval='manual', code=1)])
        [waiting] = result['todo']
        self.assertEqual((waiting['seat'], waiting['state'], waiting['cmd']), ('domain:d-a', 'unapproved', 'pwd'))
        inbox = {i['kind']: i['text'] for i in govern.open_items()}
        self.assertIn(t('review.domains', n=4), inbox['daily-review'])
        for line in review['domains']:
            self.assertIn(line, inbox['daily-review'])
        self.assertIn('domain:d-a', inbox['unapproved'])
        self.assertIn(t('verify.confirm', id=todo.list_id(['pwd']), n=1), inbox['unapproved'])
        index = d / 'MEMORY.md'
        self.assertIn('](old.md)', index.read_text())
        self.assertEqual(store.git('show', f'HEAD:{store.rel(index)}').stdout, index.read_text())

    def test_malformed_domain_frontmatter_does_not_stop_review(self):
        seats.set_governance('name:control')
        d = memory.domain_dir('d-a')
        memory.write_note(d, 'bad-type', 'Example', ['fact'], 'Example.', source='test')
        memory.write_note(d, 'string-fields', 'Example', 'fact', 'Example.', fields='invalid')
        memory.write_note(d, 'list-fields', 'Example', 'fact', 'Example.', fields=['evidence'])
        memory.write_note(memory.domain_dir('d-b'), 'other', 'Example', 'fact', 'TODO', source='test')
        memory.write_note(memory.seat_dir('name:example'), 'local', 'Example', 'fact', 'TODO', source='test')

        review = daily.review()
        errors = [t('memory.bad-type', f='bad-type.md', type=['fact'], types=', '.join(memory.TYPES)),
                  t('memory.no-stale', f='string-fields.md'), t('memory.no-stale', f='list-fields.md')]
        self.assertCountEqual(memory.lint(d)[0], errors)
        self.assertCountEqual(review['domains'], [f'domain:d-a: {error}' for error in errors] + [
            'domain:d-b: ' + t('memory.todo', f='other.md', line=2, word='TODO')])
        self.assertEqual(review['seats'], [seats.label('name:example') + ': ' +
                                           t('memory.todo', f='local.md', line=2, word='TODO')])

    def test_store_findings_uses_single_argument_lint(self):
        d = memory.domain_dir('d-a')
        with patch.object(memory, 'lint', return_value=([], [])) as lint:
            daily.store_findings(d, 'domain:d-a')
            lint.assert_called_once_with(d)

    def test_daily_forwards_todos_and_directives_in_both_languages(self):
        seats.set_governance('name:control')
        self.assertEqual(daily.review_text({'domains': []}), daily.review_text({}))
        stores = {'global': memory.global_dir(), 'domains': memory.domain_dir('d-a'),
                  'seats': memory.seat_dir('name:example')}
        for key, d in stores.items():
            memory.write_note(d, key, 'Example', 'fact', 'Delete after review.\nAlways check.\nPreviously.', source='test')
        for language, phrase in (('en', 'looks like a to-do'), ('zh', '像一条待办')):
            with self.subTest(language=language):
                self.policy(language=language)
                review = daily.review()
                text = daily.review_text(review)
                for key in stores:
                    rows = review[key]
                    self.assertEqual(len(rows), 1 if key == 'global' else 2)
                    self.assertIn(phrase, rows[0])
                    if key != 'global':
                        self.assertIn(t('memory.directive', f=f'{key}.md', line=3, word='Always'), rows[1])
                    for row in rows:
                        self.assertIn(row, text)

    def test_todo_markers_are_narrow_and_reminders_only(self):
        markers = ['完成后删', '待用户确认后', '拟落地', 'DELETE AFTER', 'Remove Once Done']
        d = memory.seat_dir(f'dir:{self.project.resolve()}')
        p = memory.write_note(d, 'sample', 'Example', 'fact', '\n'.join(markers), source='test')
        expected = [t('memory.todo', f=p.name, line=i, word=word) for i, word in enumerate(markers, 2)]
        self.assertEqual(memory.lint(d), ([], expected))
        self.assertEqual(memory.after_write(p), ([], expected, True))
        self.run_hook('claude', self.claude('SessionStart', source='startup'))
        for event in ('PreToolUse', 'PostToolUse'):
            out, err, code = self.run_hook('claude', self.claude(event, tool_name='Write',
                                          tool_input={'file_path': str(p), 'content': p.read_text()}))
            self.assertEqual(code, 0, err)
            if event == 'PostToolUse':
                self.assertIn('looks like a to-do', out)
        memory.write_note(d, 'sample', 'Example', 'fact',
                          '索引建成后可复用。写入完成后发布一次性快照。\n'
                          '模拟落地过程时记录加速度\nDo not delete after import.\n'
                          'The cache uses immutable snapshots.\n'
                          'undelete after review, delete afterward, remove once done2, `delete after`', source='test')
        self.assertEqual(memory.lint(d), ([], []))
