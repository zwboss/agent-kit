"""Read-only diagnostics, full-file previews and approval list display."""
import hashlib
import json
from unittest.mock import patch

if __package__:
    from .helpers import Home
else:
    from helpers import Home

from agentkit import adapters, builtin, config, daily, govern, memory, rules, seats, session, shell, store, todo
from agentkit.adapters import antigravity, claude, codex
from agentkit.i18n import t

STRICT = 'strict_readonly_memory_verify'
GUARD = 'AK-memory-verify-readonly'
WARN = 'AK-todo-verify-readonly-warn'
SCRIPT = "python3 -c 'print(1)'"


def note(cmd):
    return f'---\nname: sample\ndescription: Sample check\nmetadata:\n  type: fact\nverify: {cmd}\n---\nBody.\n'


def task(cmd):
    return f'- [ ] Check sample\n  verify: {cmd}\n'


def agy(name, path, **args):
    return antigravity.to_tool(dict(name=name, args=dict(TargetFile=str(path), **args)))


class Diagnostics(Home):
    def test_reasons_and_localized_hints(self):
        cases = {
            'invalid_command': [None, 0, b'pwd', '', '  ', 'ls\npwd', 'ls\r', 'ls\0'],
            'shell_expansion': ['echo $x', 'echo `pwd`', 'cat <(ls)', 'cat >(cat)'],
            'syntax_error': ["ls '", 'cat |', 'ls | | cat', '# empty'],
            'unquoted_glob': ['ls *.json', 'ls a?', 'ls [ab]', 'ls {a,b}'],
            'disallowed_operator': ['ls > out', 'ls 1>&2', 'ls >>log', 'cat <file', 'pwd &', '(( 1 ))', '[[ -f x ]]'],
            'inline_interpreter': [SCRIPT, 'python -c pass', 'python3.12', 'node', 'ruby', 'perl', 'bash', 'sh',
                                   'zsh', 'awk', 'sed', 'osascript'],
            'disallowed_command': ['find .', './ls', 'FOO=1 ls', 'env cat'],
            'disallowed_flag_or_arg': ['tail -f log', 'sort -o out', 'git checkout', 'uniq in out', 'date 01010000', 'arch cmd'],
        }
        translations = {}
        for lang in ('en', 'zh'):
            self.policy(language=lang)
            for code, cmds in cases.items():
                for cmd in cmds:
                    with self.subTest(lang=lang, cmd=cmd):
                        diag = shell.explain_verify_rejection(cmd)
                        self.assertEqual(set(diag), {'code', 'detail', 'risk', 'suggestion'})
                        self.assertEqual(diag['code'], code)
                        self.assertTrue(all(isinstance(v, str) and v for v in diag.values()))
                        self.assertFalse(shell.safe_readonly_verify(cmd))
                        for field in ('risk', 'suggestion'):
                            self.assertNotIn('verify.', diag[field])
                            if lang == 'en':
                                translations[code, field] = diag[field]
                            else:
                                self.assertNotEqual(translations[code, field], diag[field])
            for hint in ('jq -e', 'test -f', 'test -d', 'grep -q'):
                self.assertIn(hint, shell.explain_verify_rejection(SCRIPT)['suggestion'])
            self.assertIn('ls <dir> | grep', shell.explain_verify_rejection('ls *.json')['suggestion'])

    def test_details_exclude_operands_and_scripts(self):
        for cmd, name in [('find hidden', 'find'), ('git checkout hidden', 'git'), ('FOO=hidden ls', 'ls'),
                          ('python3 -c hidden', 'python3'), ('ls >hidden', '>')]:
            diag = shell.explain_verify_rejection(cmd)
            self.assertEqual(diag['detail'], name)
            self.assertNotIn('hidden', str(diag))

    def test_allowlist_and_pipeline_invariant(self):
        for name in shell.SAFE_READONLY_VERIFY_COMMANDS:
            for arg in ('', " 'a*'", ' *', ' 2>/dev/null', ' >out', ' | cat', ' &&', ' | sh'):
                cmd = name + arg
                self.assertEqual(shell.explain_verify_rejection(cmd) is None, shell.safe_readonly_verify(cmd), cmd)


class GuardPolicy(Home):
    def test_only_boolean_user_values(self):
        self.assertEqual(config.STRICT_READONLY_MEMORY_VERIFY, STRICT)
        self.assertIs(config.default_policy()[STRICT], False)
        self.assertIs(config.policy()[STRICT], False)
        for value in (1, 0, 1.0, 'true', [], {}, None):
            self.policy(**{STRICT: value})
            self.assertIs(config.policy()[STRICT], False)
            self.assertTrue(any(STRICT in msg and 'bool' in msg for msg in config.policy_warnings()))
        with patch.object(config, 'PACKS', self.tmp / 'packs'):
            store.write_json(config.PACKS / 'sample' / 'settings.json', {STRICT: True})
            store.write_json(store.path('policy.json'), {'packs': ['sample']})
            self.assertTrue(any(STRICT in msg and 'sample' in msg for msg in config.policy_warnings()))
            self.assertIs(config.policy()[STRICT], False)

    def test_grant_required(self):
        self.assertIn(STRICT, govern.PROTECTED_KEYS)
        path = store.path('policy.json')
        for old in ({}, {STRICT: 1}, {STRICT: False}):
            store.write_json(path, {STRICT: True})
            self.assertTrue(govern.guard_policy_write(path, json.dumps(old)))
            self.assertEqual(store.read_json(path), old)
        with patch.object(govern, 'granted', return_value=True):
            store.write_json(path, {STRICT: True})
            self.assertEqual(govern.guard_policy_write(path, '{}'), [])
            self.assertIs(config.policy()[STRICT], True)

    def test_examples_follow_policy_and_features(self):
        for strict in (False, True):
            for enabled in (False, True):
                self.policy(**{STRICT: strict}, features={'memory': enabled, 'todo': enabled})
                self.assertEqual(rules.self_test(only={GUARD, WARN}), [])
        todo.approve('ls *.json')
        self.assertEqual(rules.self_test(only={GUARD, WARN}), [])


class VerifyWrites(Home):
    def setUp(self):
        super().setUp()
        self.path = memory.seat_dir('name:sample') / 'sample.md'
        self.tasks = todo.file_of('name:sample')
        self.policy(**{STRICT: True})

    def check(self, tool, block=False, warn=False, hint='jq -e', code='inline_interpreter'):
        catalog = [r for r in rules.all_rules() if r.id in (GUARD, WARN)]
        blocks, reminders, trials = rules.run(dict(event='before_tool', tool=tool), {}, rules=catalog)
        self.assertEqual([r for r, msg in blocks], [GUARD] if block else [], blocks)
        self.assertEqual([r for r, msg in reminders], [WARN] if warn else [], reminders)
        self.assertFalse(trials)
        for _, message in blocks + reminders:
            self.assertIn(code, message)
            self.assertIn(hint, message)

    def test_disabled_ignored_and_non_notes(self):
        self.path.write_text(note(SCRIPT))
        self.policy(**{STRICT: False})
        self.check(agy('write_file', self.path, Content=note(SCRIPT)))
        self.check(agy('write_file', self.tasks, Content=task(SCRIPT)))
        self.assertEqual(memory.lint(self.path.parent)[0], [])
        self.policy(**{STRICT: True}, features={'memory': False, 'todo': False})
        self.check(agy('write_file', self.path, Content=note(SCRIPT)))
        self.check(agy('write_file', self.tasks, Content=task(SCRIPT)))
        self.policy(features={'memory': True, 'todo': True})
        for p in (self.path.with_name('MEMORY.md'), self.path.with_suffix('.txt'), self.project / 'sample.md'):
            self.check(agy('write_file', p, Content=note(SCRIPT)))
        self.check(agy('delete_file', self.path))
        self.check(dict(kind='read', paths=[str(self.path)], text=note(SCRIPT)))

    def test_writes_and_lint(self):
        for cmd, code, hint in [(SCRIPT, 'inline_interpreter', 'jq -e'), ('ls *.json', 'unquoted_glob', 'ls <dir> | grep')]:
            self.check(agy('write_file', self.path, Content=note(cmd)), block=True, code=code, hint=hint)
            self.check(claude.to_tool('Write', dict(file_path=str(self.path), content=note(cmd))),
                       block=True, code=code, hint=hint)
            self.path.write_text(note(cmd))
            errors, _ = memory.lint(self.path.parent)
            self.assertEqual(len(errors), 1)
            self.assertIn(code, errors[0])
            self.assertIn(hint, errors[0])
        for cmd in ('jq -e . data.json', 'test -f sample', 'test -d .', 'grep -q ok log', 'ls /tmp | grep foo'):
            self.check(agy('write_file', self.path, Content=note(cmd)))
        self.path.write_text(note('test -f sample'))
        self.assertEqual(memory.lint(self.path.parent)[0], [])

    def test_line_only_edits(self):
        self.path.write_text(note('pwd'))
        old, new = 'verify: pwd', 'verify: ' + SCRIPT
        edit = dict(old_string=old, new_string=new)
        chunk = dict(TargetContent=old, ReplacementContent=new)
        for tool in [
                agy('edit_file', self.path, Target=old, Replacement=new),
                agy('edit_file', self.path, Edits=[dict(Target=old, Replacement=new)]),
                agy('replace_file_content', self.path, **chunk),
                agy('multi_replace_file_content', self.path, ReplacementChunks=[chunk]),
                claude.to_tool('Edit', dict(file_path=str(self.path), **edit)),
                claude.to_tool('MultiEdit', dict(file_path=str(self.path), edits=[edit]))]:
            self.assertEqual(tool['edits'], [dict(old=old, new=new, replace_all=tool['name'] == 'edit_file')])
            self.assertEqual(builtin.merged_write_text(self.path, tool), note(SCRIPT))
            self.check(tool, block=True)
        self.assertEqual(self.path.read_text(), note('pwd'))

    def test_bounded_body_edit_preserves_manually_approved_header(self):
        original = note(SCRIPT).replace('Body.', SCRIPT)
        self.path.write_text(original)
        todo.approve(SCRIPT)
        changed = SCRIPT.replace('1', '2')
        chunk = dict(TargetContent=SCRIPT, ReplacementContent=changed, StartLine=8, EndLine=8)
        for tool in (agy('replace_file_content', self.path, **chunk),
                     agy('multi_replace_file_content', self.path, ReplacementChunks=[chunk]),
                     agy('multi_replace_file_content', self.path, StartLine=8, EndLine=8,
                         ReplacementChunks=[dict(TargetContent=SCRIPT, ReplacementContent=changed, AllowMultiple=True)])):
            self.assertEqual(builtin.merged_write_text(self.path, tool), note(SCRIPT).replace('Body.', changed))
            self.check(tool)
        header = agy('replace_file_content', self.path, **dict(chunk, StartLine=6, EndLine=6))
        self.check(header, block=True)
        self.assertEqual(self.path.read_text(), original)

    def test_bounds_use_original_lines_and_never_retry_outside_range(self):
        self.path.write_text('one\nsame\nsame\nsame\n')
        chunks = [dict(TargetContent='one', ReplacementContent='one\nextra', EndLine=1),
                  dict(TargetContent='same', ReplacementContent='new', StartLine=3, AllowMultiple=True)]
        tool = agy('multi_replace_file_content', self.path, ReplacementChunks=chunks)
        self.assertEqual(builtin.merged_write_text(self.path, tool), 'one\nextra\nsame\nnew\nnew\n')
        tool = agy('replace_file_content', self.path, TargetContent='same', ReplacementContent='new', EndLine=1)
        self.assertEqual(builtin.merged_write_text(self.path, tool), self.path.read_text())

    def test_edit_file_replaces_all_by_default_and_honors_opt_out(self):
        original = note('pwd').replace('Sample check', 'pwd')
        self.path.write_text(original)
        for flags in ({}, {'ReplaceAll': False}, {'replace_all': False}, {'AllowMultiple': False}):
            tool = agy('edit_file', self.path, Target='pwd', Replacement=SCRIPT, **flags)
            self.assertEqual(builtin.merged_write_text(self.path, tool), original.replace('pwd', SCRIPT, 1 if flags else -1))
            self.check(tool, block=not flags)

    def test_codex_patch_isolates_additions_and_updates(self):
        def addition(path, cmd):
            return f'*** Add File: {path}\n' + ''.join('+' + line for line in note(cmd).splitlines(True))

        def preview(content):
            tool = codex.to_tool('apply_patch', {'input': '*** Begin Patch\n' + content + '*** End Patch'})
            adapters.normalize(dict(tool=tool, cwd=str(self.path.parent)))
            return tool

        other = self.project / 'example.md'
        for first, second in ((SCRIPT, 'pwd'), ('pwd', SCRIPT)):
            tool = preview(addition(other, first) + addition(self.path.name, second))
            self.assertEqual(tool['paths'], [str(other.resolve()), str(self.path.resolve())])
            self.assertEqual(tool['text'], (note(first) + note(second)).rstrip('\n'))
            self.assertEqual(builtin.merged_write_text(self.path, tool), note(second).rstrip('\n'))
            self.check(tool, block=second == SCRIPT)
        self.path.write_text(note('pwd'))
        update = f'*** Update File: {self.path.name}\n@@\n-verify: pwd\n+verify: {SCRIPT}\n@@\n-Body.\n+New.\n'
        tool = preview(addition(other, 'ls') + update)
        self.assertEqual(builtin.merged_write_text(self.path, tool), note(SCRIPT).replace('Body.', 'New.'))
        self.check(tool, block=True)
        self.check(preview(addition(other, SCRIPT) + f'*** Update File: {self.path.name}\n@@\n-Body.\n+New.\n'))

    def test_codex_anchor_and_eof_select_body_verify(self):
        todo.approve(SCRIPT)
        self.assertEqual(todo.approval_source(SCRIPT), 'manual')
        old, new = 'verify: ' + SCRIPT, "verify: python3 -c 'print(2)'"
        original = note(SCRIPT).replace('Body.', '## Example\n' + old)
        self.path.write_text(original)
        for header, end in (('@@ ## Example', ''), ('@@', '*** End of File\n'),
                            ('@@ ## Example', '*** End of File\n')):
            with self.subTest(header=header, end=end):
                content = (f'*** Begin Patch\n*** Update File: {self.path}\n{header}\n'
                           f'-{old}\n+{new}\n{end}*** End Patch')
                tool = codex.to_tool('apply_patch', {'input': content})
                expected = note(SCRIPT).replace('Body.', '## Example\n' + new)
                self.assertEqual(builtin.merged_write_text(self.path, tool), expected)
                self.check(tool)

    def test_non_string_verify_scalars_are_not_commands(self):
        for scalar in ('true', '123'):
            self.path.write_text(note(scalar))
            self.check(agy('write_file', self.path, Content=note(scalar)))
            self.assertEqual(memory.verify_commands(self.path.parent), [])
            self.assertIn(t('memory.verify-not-command', f=self.path.name), memory.lint(self.path.parent)[0])
            self.assertEqual(todo.pending(), [])
            with patch.object(todo, 'run_verify') as run:
                daily.run()
                run.assert_not_called()

    def test_manual_exception_and_revocation(self):
        self.path.write_text(note(SCRIPT))
        todo.approve(SCRIPT)
        edit = agy('edit_file', self.path, Target='Body.', Replacement='Other.')
        self.check(edit)
        self.check(agy('write_file', self.tasks, Content=task(SCRIPT)))
        self.assertEqual(memory.lint(self.path.parent)[0], [])
        self.assertTrue(todo.revoke(SCRIPT))
        self.assertEqual(todo.approval_source(SCRIPT), '')
        self.check(edit, block=True)
        self.check(agy('write_file', self.path, Content=note(SCRIPT)), block=True)
        self.assertIn('inline_interpreter', memory.lint(self.path.parent)[0][0])

    def test_hook_blocks_note_and_queues_todo_reminder(self):
        self.run_hook('claude', self.claude('SessionStart', source='startup'))
        seat = session.load('s1')['seat']
        p = memory.seat_dir(seat) / 'sample.md'
        p.write_text(note('pwd'))
        _, err, code = self.run_hook('claude', self.claude('PreToolUse', tool_name='Edit', tool_input={
            'file_path': str(p), 'old_string': 'pwd', 'new_string': SCRIPT}))
        self.assertEqual(code, 2, err)
        self.assertIn(GUARD, err)
        self.assertIn('jq -e', err)
        _, err, code = self.run_hook('claude', self.claude('PreToolUse', tool_name='Write', tool_input={
            'file_path': str(todo.file_of(seat)), 'content': task(SCRIPT)}))
        self.assertEqual(code, 0, err)
        self.assertTrue(any(WARN in msg and 'jq -e' in msg for msg in session.load('s1')['pending']))

    def test_preview_original_sequential_and_fallback(self):
        self.path.write_text('one two two')
        chunks = [dict(Target='one', Replacement='two'), dict(Target='two', Replacement='three', ReplaceAll=True)]
        self.assertEqual(builtin.merged_write_text(self.path, agy('edit_file', self.path, Edits=chunks)), 'two three three')
        edits = [dict(old_string='one', new_string='two'), dict(old_string='two', new_string='three', replace_all=True)]
        multi = claude.to_tool('MultiEdit', dict(file_path=str(self.path), edits=edits))
        self.assertEqual(builtin.merged_write_text(self.path, multi), 'three three three')
        self.path.write_text('one')
        self.assertEqual(builtin.merged_write_text(self.path, agy('edit_file', self.path, Edits=chunks)), 'three')
        self.assertEqual(builtin.merged_write_text(self.path, dict(old='one', text='two')), 'two')
        self.assertIsNone(builtin.merged_write_text(self.path, dict(delete_only=True)))
        missing = agy('edit_file', self.path, Target='missing', Replacement='fallback')
        self.assertEqual(builtin.merged_write_text(self.path, missing), 'fallback')
        self.path.unlink()
        self.assertEqual(builtin.merged_write_text(self.path, missing), 'fallback')
        self.assertEqual(builtin.merged_write_text(self.path, dict(append=True, text='start')), 'start')

    def test_multiple_paths_and_append(self):
        self.path.write_text(note('pwd'))
        self.tasks.write_text(task('pwd'))
        tool = antigravity.to_tool(dict(name='edit_file', args=dict(Edits=[
            dict(TargetFile=self.path.name, Target='pwd', Replacement=SCRIPT),
            dict(TargetFile=str(self.tasks), Target='pwd', Replacement='ls')])))
        adapters.normalize(dict(tool=tool, cwd=str(self.path.parent)))
        self.check(tool, block=True)
        self.assertEqual(builtin.merged_write_text(self.tasks, tool), task('ls'))
        self.path.write_text('---\nname: sample\n')
        self.check(agy('write_file', self.path, Append=True, Content=f'verify: {SCRIPT}\n---\n'), block=True)

    def test_todo_warning_only(self):
        self.check(agy('write_file', self.tasks, Content=task(SCRIPT)), warn=True)
        self.tasks.write_text(task('pwd'))
        self.check(agy('edit_file', self.tasks, Target='pwd', Replacement=SCRIPT), warn=True)
        self.tasks.write_text('- [ ] Check sample\n')
        self.check(agy('write_file', self.tasks, Append=True, Content='  verify: ' + SCRIPT), warn=True)
        self.tasks.write_text(task(SCRIPT))
        self.assertEqual(todo.lint(self.tasks), [])
        self.policy(rule_overrides={WARN: {'action': 'block'}})
        self.check(agy('write_file', self.tasks, Content=task(SCRIPT)), warn=True)
        self.check(agy('write_file', self.tasks, Content=task('test -f sample')))


class ApprovalDisplay(Home):
    def setUp(self):
        super().setUp()
        self.run_hook('claude', self.claude('SessionStart', source='startup'))
        seats.set_governance(f'dir:{self.project.resolve()}')
        self.first = todo.file_of('name:alpha')
        self.second = todo.file_of('name:beta')

    def reminder(self):
        daily.run()
        [item] = [it for it in govern.open_items() if it['kind'] == 'unapproved']
        return item

    def test_daily_subset_never_confirms_a_partial_list(self):
        self.first.write_text(task('pwd'))
        path = memory.seat_dir('name:alpha') / 'sample.md'
        path.write_text(note(SCRIPT))
        for lang in ('en', 'zh'):
            self.policy(language=lang, features={'memory': False})
            self.second.write_text('')
            for invalid in (False, True):
                if invalid:
                    self.policy(features={'memory': True})
                    self.second.write_text(task('ls') + '  due: soon\n')
                text = self.reminder()['text']
                self.assertIn(t('verify.inspect'), text)
                self.assertIn('agent-kit todo pending', text)
                self.assertNotIn('One-line confirmation template' if lang == 'en' else '一键确认短句模板', text)
                self.assertNotIn(todo.list_id(todo.pending()), text)
                self.assertNotIn(todo.list_id(['pwd', SCRIPT] if invalid else ['pwd']), text)
            self.second.write_text(task('pwd'))
            text = self.reminder()['text']
            self.assertIn(t('verify.confirm', id=todo.list_id(todo.pending()), n=2), text)
            self.assertNotIn(t('verify.inspect'), text)

    def test_inbox_show_expires_old_confirmation_without_mutating_item(self):
        for lang, display in (('en', 'zh'), ('zh', 'en')):
            self.policy(language=lang)
            self.first.write_text(task('echo ' + 'x' * 220 if lang == 'en' else 'pwd'))
            item = self.reminder()
            old_id = todo.list_id(todo.pending())
            template = t('verify.confirm', id=old_id, n=1)
            self.assertIn(template, item.get('full_text', item['text']))
            self.policy(language=display)
            for content, message in ((None, None), (task('ls'), 'verify.stale'), ('', 'verify.empty')):
                if content is not None:
                    self.first.write_text(content)
                rc, out, err = self.cli('inbox', 'show', item['id'])
                self.assertEqual(rc, 0, err)
                shown = json.loads(out)
                self.assertNotIn('full_text', shown)
                if message:
                    self.assertIn(t(message), shown['text'])
                    self.assertNotIn(template, out)
                    self.assertNotIn(old_id, shown['text'])
                else:
                    self.assertIn(template, shown['text'])
                self.assertIn(item, govern.open_items())

    def test_closed_and_expired_reminders_hide_obsolete_confirmation(self):
        self.first.write_text(task('pwd'))
        closed = self.reminder()
        self.assertEqual(govern.close(closed['id'], 'done', 'List reviewed'), '')
        expired = self.reminder()
        with store.update_json(store.path(*govern.INBOX)) as data:
            next(it for it in data['items'] if it['id'] == expired['id'])['created_unix'] -= 8 * 86400
        govern.prune_inbox(auto_expire_days=7)
        saved = govern.inbox()
        template = t('verify.confirm', id=todo.list_id(['pwd']), n=1)
        for item, left in ((closed, 'done'), (expired, govern.AUTO_EXPIRED)):
            self.assertIn(template, item['text'])
            for content, message in (('', 'verify.empty'), (task('ls'), 'verify.stale')):
                with self.subTest(left=left, message=message):
                    self.first.write_text(content)
                    rc, out, err = self.cli('inbox', 'show', item['id'])
                    self.assertEqual(rc, 0, err)
                    shown = json.loads(out)
                    self.assertEqual((shown['status'], shown['left']), ('closed', left))
                    self.assertIn(t(message), shown['text'])
                    self.assertNotIn(template, out)
        self.assertEqual(govern.inbox(), saved)

    def test_malformed_seat_metadata_does_not_affect_pending(self):
        home = store.path('seats', 'imported')
        (home / 'memory').mkdir(parents=True)
        (home / 'todo.md').write_text(task('pwd'))
        (home / 'memory' / 'sample.md').write_text(note('pwd'))
        for raw in ('[]', 'null', '42', '"sample"'):
            with self.subTest(raw=raw):
                (home / 'seat.json').write_text(raw)
                self.assertEqual(todo.pending(), ['pwd'])
                rc, out, err = self.cli('todo', 'pending')
                self.assertEqual(rc, 0, err)
                self.assertIn(t('verify.group', seat='imported', code='readonly_pending_approval', n=2), out)
                self.assertNotIn('AttributeError', err)

    def test_imported_seat_and_global_label_collision(self):
        home = store.path('seats', 'imported')
        (home / 'memory').mkdir(parents=True)
        (home / 'todo.md').write_text(task('pwd'))
        (home / 'memory' / 'sample.md').write_text(note('ls'))
        self.assertFalse((home / 'seat.json').exists())
        entries = todo.pending_items()
        self.assertEqual({(x['source'], x['seat']) for x in entries}, {('todo', 'imported'), ('memory', 'imported')})
        self.assertNotIn(t('verify.global'), todo.format_unapproved_summary(entries))
        todo.file_of('name:Global memory').write_text(task('pwd'))
        memory.global_dir().mkdir(parents=True, exist_ok=True)
        (memory.global_dir() / 'sample.md').write_text(note('pwd'))
        rc, out, err = self.cli('todo', 'pending')
        self.assertEqual(rc, 0, err)
        for text in (out, self.reminder()['text']):
            for seat, n in (('imported', 2), (t('verify.global'), 1), (t('verify.seat', seat='Global memory'), 1)):
                self.assertIn(t('verify.group', seat=seat, code='readonly_pending_approval', n=n), text)
        rows = store.read_json(store.state('daily.json'))['todo']
        self.assertEqual({r['source'] for r in rows if r['seat'] == 'imported'}, {'todo', 'memory'})

    def test_multiline_commands_keep_their_raw_id(self):
        (memory.seat_dir('name:alpha') / 'sample.md').write_text(note('|\n  pwd\n  echo ok'))
        cmd = 'pwd\necho ok'
        self.assertEqual(todo.pending(), [cmd])
        expected = hashlib.sha1(cmd.encode()).hexdigest()[:8]
        rc, out, err = self.cli('todo', 'pending')
        self.assertEqual(rc, 0, err)
        for text in (out, self.reminder()['text']):
            self.assertIn('  - pwd\n    | echo ok', text)
            self.assertIn(t('verify.confirm', id=expected, n=1), text)
        self.assertEqual(todo.list_id(todo.pending()), expected)
        summary = todo.format_unapproved_summary([dict(cmd='pwd\recho ok\r\nls')])
        self.assertIn('  - pwd\n    | echo ok\n    | ls', summary)

    def test_summary_and_hashes(self):
        long_cmd = 'echo ' + 'x' * 1600
        self.first.write_text(task(SCRIPT) + task('ls *.json') + task(long_cmd))
        self.second.write_text(task(SCRIPT) + task('tail -f log'))
        memory.global_dir().mkdir(parents=True, exist_ok=True)
        (memory.global_dir() / 'sample.md').write_text(note('pwd'))
        (memory.seat_dir('name:alpha') / 'sample.md').write_text(note(f'"  {SCRIPT}  "'))
        entries = todo.pending_items()
        self.assertEqual(len(entries), 7)
        self.assertIn(dict(cmd=SCRIPT, seat='name:alpha', source='memory', title='sample.md'), entries)
        self.assertIn(dict(cmd=SCRIPT, seat='name:beta', source='todo', title='Check sample'), entries)
        unique = {SCRIPT, 'ls *.json', long_cmd, 'tail -f log', 'pwd'}
        self.assertCountEqual(todo.pending(), unique)
        list_id = hashlib.sha1('\n'.join(sorted(unique)).encode()).hexdigest()[:8]
        self.assertEqual(todo.list_id(todo.pending()), list_id)
        self.assertEqual(todo.list_id({x['cmd'] for x in entries}), list_id)
        self.assertEqual(todo._command_digest('  pwd '), hashlib.sha1(b'pwd').hexdigest())
        for lang, template, risk in [('en', 'One-line confirmation template', 'arbitrary code'),
                                     ('zh', '一键确认短句模板', '任意代码')]:
            self.policy(language=lang)
            with patch.object(todo, 'run_verify') as run:
                daily.run()
                run.assert_not_called()
            [inbox] = [it for it in govern.open_items() if it['kind'] == 'unapproved']
            rows = store.read_json(store.state('daily.json'))['todo']
            commands = sorted((x['title'], x['cmd']) for x in rows)
            self.assertEqual(inbox['fingerprint'], hashlib.sha256(json.dumps(commands).encode()).hexdigest())
            self.assertEqual(inbox['command_digests'],
                             sorted(hashlib.sha256(json.dumps(c).encode()).hexdigest() for c in commands))
            self.assertTrue(inbox['text'].startswith(t('daily.unapproved')))
            self.assertNotIn(template, inbox['text'])
            rc, detail, err = self.cli('inbox', 'show', inbox['id'])
            self.assertEqual(rc, 0, detail + err)
            self.assertEqual(json.loads(detail)['text'], inbox['full_text'])
            rc, out, err = self.cli('todo', 'pending')
            self.assertEqual(rc, 0, out + err)
            self.assertTrue(out.rstrip().endswith(t('todo.list-id', id=list_id, n=5)))
            for text in (out, inbox['full_text']):
                for value in (*unique, 'Check sample', 'sample.md', t('verify.global'), 'unquoted_glob',
                              'disallowed_flag_or_arg', 'readonly_pending_approval', risk, 'jq -e', 'ls <dir> | grep',
                              template, t('verify.confirm', id=list_id, n=5)):
                    self.assertIn(value, text)
                for seat, count in [('alpha', 2), ('beta', 1)]:
                    self.assertEqual(text.count(t('verify.group', seat=seat, code='inline_interpreter', n=count)), 1)
        self.first.write_text(task('pwd'))
        daily.run()
        [updated] = [it for it in govern.open_items() if it['kind'] == 'unapproved']
        self.assertNotIn('full_text', updated)
        self.assertIn(t('verify.confirm', id=todo.list_id(todo.pending()), n=3), updated['text'])

    def test_pending_requires_fresh_matching_list_and_single_use_consent(self):
        self.first.write_text(task(SCRIPT))
        shown = todo.list_id(todo.pending())
        quote = f'Approve pending verify list {shown} (1 command(s))'
        args = ('todo', 'approve', '--pending', shown)
        self.assertEqual(self.cli(*args)[0], 1)
        self.assertEqual(self.cli(*args, '--quote', quote)[0], 1)
        self.run_hook('claude', self.claude('UserPromptSubmit', prompt=quote))
        self.second.write_text(task('pwd'))
        self.assertEqual(self.cli(*args, '--quote', quote)[0], 1)
        self.assertFalse(todo.approved(SCRIPT))
        self.second.write_text('')
        self.assertEqual(self.cli(*args, '--quote', quote)[0], 0)
        self.assertEqual(todo.approval_source(SCRIPT), 'manual')
        todo.revoke(SCRIPT)
        self.assertEqual(self.cli(*args, '--quote', quote)[0], 1)
        self.assertFalse(todo.approved(SCRIPT))

    def test_auto_approval_and_revoked_readonly_checks(self):
        self.policy(auto_approve_readonly_verify=True)
        self.first.write_text(task('pwd') + task('ls') + task(SCRIPT))
        todo.approve(SCRIPT)
        self.assertEqual(todo.pending_items(), [])
        todo.revoke('pwd')
        self.assertEqual(todo.pending(), ['pwd'])
        self.assertIn('readonly_pending_approval', todo.format_unapproved_summary(todo.pending_items()))
