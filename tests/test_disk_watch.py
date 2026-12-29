import errno
import json
import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import ANY, patch

from helpers import Home
from agentkit import config, daily, govern, store
from agentkit.i18n import t


def usage(used, total=1000):
    return SimpleNamespace(used=used, total=total, free=total - used)


class DiskWatch(Home):
    def setUp(self):
        super().setUp()
        self.policy(language='en')
        self.scan_dir = self.tmp / 'projects'
        self.scan_dir.mkdir()

    def report(self):
        with patch.object(store, 'commit'), patch.object(daily, '_wake_inbox_item'):
            daily.run()
        state = store.read_json(store.state('daily.json'))
        [text] = [it['text'] for it in govern.open_items() if it['kind'] == 'daily-review']
        self.assertEqual(text, daily.review_text(state['review'])[:1500])
        return state['disk_watch'], text

    def test_disabled(self):
        self.assertEqual(config.policy()['disk_watch'], [])
        with patch.object(shutil, 'disk_usage') as read, patch.object(os, 'scandir') as scan, \
                patch.object(subprocess, 'run') as run:
            self.assertEqual(daily.check_disk_watch(), [])
            read.assert_not_called()
            scan.assert_not_called()
            run.assert_not_called()
        self.assertEqual(daily.review_text({'disk': []}), daily.review_text({}))
        self.policy(disk_watch=[])
        results, text = self.report()
        self.assertEqual(results, [])
        self.assertNotIn(t('review.disk'), text)

    def test_below_threshold_is_silent(self):
        self.policy(disk_watch=[dict(path='/mount', scan_dir='/mount/projects')])
        with patch.object(shutil, 'disk_usage', return_value=usage(799)) as read, \
                patch.object(daily, '_scan_disk_dirs') as scan:
            [result], text = self.report()
        read.assert_called_once_with('/mount')
        scan.assert_not_called()
        self.assertEqual(result['level'], 'ok')
        self.assertAlmostEqual(result['used_pct'], 79.9)
        self.assertNotIn(t('review.disk'), text)

    def test_warn_and_critical_in_inbox(self):
        self.policy(disk_watch=[dict(path='/mount', scan_dir=str(self.scan_dir), top_n=2, timeout_seconds=2.5)])
        dirs = [self.scan_dir / name for name in ('proj-a', 'proj-b', 'proj-c')]
        for path in dirs:
            path.mkdir()
        stdout = ''.join(f'{kib}\t{path}\n' for kib, path in zip((2048, 4096, 1024), dirs))
        for used, lang, label in ((800, 'en', '[WARN]'), (825, 'zh', '[黄灯]'),
                                  (850, 'zh', '[红灯]'), (920, 'en', '[CRITICAL]')):
            with self.subTest(used=used):
                self.policy(language=lang)
                with patch.object(shutil, 'disk_usage', return_value=usage(used)), \
                        patch.object(daily, 'lookback', return_value=['x' * 3000]), \
                        patch.object(daily, 'subprocess', DEVNULL=subprocess.DEVNULL) as process:
                    process.run.return_value = subprocess.CompletedProcess([], 0, stdout)
                    [result], text = self.report()
                process.run.assert_called_once_with(['du', '-skx', *map(str, dirs)], capture_output=True,
                                                    text=True, errors='replace', timeout=ANY, stdin=subprocess.DEVNULL)
                self.assertTrue(0 < process.run.call_args.kwargs['timeout'] <= 2.5)
                self.assertEqual(len(text), 1500)
                self.assertTrue(text.startswith(t('daily.review') + '\n' + t('review.disk')))
                self.assertIn(label + ' /mount', text)
                self.assertIn(f'{used / 10:.1f}%', text)
                self.assertIn(f'{used}.0 B / 1000.0 B', text)
                self.assertLess(text.index('proj-b (4.0 MiB)'), text.index('proj-a (2.0 MiB)'))
                self.assertNotIn('proj-c', text)
                self.assertEqual([d['bytes'] for d in result['top_dirs']], [4194304, 2097152])
                critical = used >= 850
                self.assertEqual(result['level'], 'critical' if critical else 'warn')
                self.assertIn('85%' if critical else '80%', text)
                prompt = ('生成清理/冷归档确认清单' if lang == 'zh'
                          else 'generate a cleanup/cold-archive confirmation checklist')
                self.assertEqual(prompt in text, critical)

    def test_alerts_and_real_friction_survive_inbox_limit(self):
        entries = [dict(path=f'/disk-{i}', scan_dir=str(self.scan_dir), top_n=20) for i in range(5)]
        dirs = [self.scan_dir / (str(i) + 'x' * 200) for i in range(20)]
        for path in dirs:
            path.mkdir()
        output = ''.join(f'{i + 1}\t{path}\n' for i, path in enumerate(dirs))
        store.write_json(store.path(*govern.ERRORS), {'items': [
            dict(status='open', key=f'repeated-{i}', count=3, at='2000-01-01T00:00:00', id=str(i))
            for i in range(4)]})
        friction = daily.friction_summary(daily.collect_friction())
        self.assertEqual(len(friction), 2)
        for lang in ('en', 'zh'):
            self.policy(language=lang, disk_watch=entries)
            with self.subTest(lang=lang), patch.object(shutil, 'disk_usage', side_effect=map(usage, (800, 910, 840, 950, 850))), \
                    patch.object(daily, 'knowledge_dirs', return_value=['x' * 3000]), \
                    patch.object(daily, 'subprocess', DEVNULL=subprocess.DEVNULL) as process:
                process.run.return_value = subprocess.CompletedProcess([], 0, output)
                results, text = self.report()
            self.assertEqual(len(text), 1500)
            section = t('review.disk') + ''.join(f'\n  - {line}' for line in daily.disk_summary(results))
            self.assertLessEqual(len(section), 520)
            self.assertIn(section, text)
            self.assertIn('state/daily.json', section)
            self.assertIn(t('review.disk-cleanup'), section)
            self.assertEqual([section.index(f'/disk-{i}') for i in (1, 3, 4, 0, 2)],
                             sorted(section.index(e['path']) for e in entries))
            for line in friction:
                self.assertIn(line, text)
            self.assertTrue(all(len(r['top_dirs']) == 20 for r in results))
            self.assertEqual(results[0]['top_dirs'][0]['name'], dirs[-1].name)
            self.assertNotIn(dirs[-1].name, section)

    def test_disk_budget_counts_every_omitted_alert(self):
        entries = [dict(path=f'/disk-{i}') for i in range(40)]
        with patch.object(shutil, 'disk_usage', return_value=usage(900)):
            results = daily.check_disk_watch(entries)
        for budget in (100, 250, 520):
            with self.subTest(budget=budget):
                lines = daily.disk_summary(results, max_chars=budget)
                section = t('review.disk') + ''.join(f'\n  - {line}' for line in lines)
                self.assertLessEqual(len(section), budget)
                shown = section.count('[CRITICAL]')
                self.assertIn(t('review.disk-more', n=len(results) - shown), section)
                if budget >= 250:
                    self.assertGreater(shown, 0)
                    self.assertIn(t('review.disk-cleanup'), section)

    def test_directory_details_never_displace_alerts_or_later_signals(self):
        entries = [dict(path=f'/disk-{i}') for i in range(10)]
        with patch.object(shutil, 'disk_usage', return_value=usage(900)):
            results = daily.check_disk_watch(entries)
        results[0].update(scan_dir='/scan', top_dirs=[dict(name='x' * 200, human='1 MiB')])
        lines = daily.disk_summary(results)
        section = t('review.disk') + ''.join(f'\n  - {line}' for line in lines)
        self.assertLessEqual(len(section), 520)
        self.assertEqual(section.count('[CRITICAL]'), len(results))
        self.assertIn('state/daily.json', section)
        friction = daily.friction_summary(dict(repeated_errors=[dict(key='x' * 2000, count=3)],
                                               top_blocks_7d=[dict(rule='last-rule', count=2)]))
        text = daily.review_text(dict(disk=lines, friction=friction))[:1500]
        self.assertIn('open repeated errors', text)
        self.assertIn(friction[-1], text)

    def test_long_directory_label_shortens_only_in_summary(self):
        name = 'prefix-' + 'x' * 200 + '-suffix'
        (self.scan_dir / name).mkdir()
        result = self.scan()
        text = '\n'.join(daily.disk_summary([result]))
        self.assertIn('prefix-', text)
        self.assertIn('-suffix', text)
        self.assertIn('…', text)
        self.assertIn('state/daily.json', text)
        self.assertNotIn(name, text)
        self.assertEqual(result['top_dirs'][0]['name'], name)

    def test_real_missing_path_is_silent_and_next_path_is_measured(self):
        missing = str(self.tmp / 'missing')
        self.policy(disk_watch=[dict(path=missing), dict(path=str(self.scan_dir), warn_pct=100, critical_pct=100)])
        [absent, measured], text = self.report()
        self.assertEqual(absent['level'], 'unavailable')
        self.assertNotIn(missing, text)
        self.assertGreater(measured['total_bytes'], 0)
        self.assertAlmostEqual(measured['used_pct'], measured['used_bytes'] / measured['total_bytes'] * 100)

    def test_unavailable_and_missing_scan_dir_do_not_stop_daily(self):
        missing = str(self.tmp / 'missing')
        self.policy(disk_watch=[dict(path=missing), dict(path='/mount'), dict(path='/mount', scan_dir=missing)])
        with patch.object(shutil, 'disk_usage', side_effect=[FileNotFoundError(), usage(0, 0), usage(920)]):
            [absent, empty, alert], text = self.report()
        for result in (absent, empty):
            self.assertEqual(result['status'], 'unavailable')
            self.assertEqual(result['level'], 'unavailable')
        self.assertNotIn(f'[CRITICAL] {missing}', text)
        self.assertIn('[CRITICAL] /mount', text)
        self.assertEqual(alert['top_dirs'], [])
        self.assertTrue(alert['scan_error'])
        self.assertIn(t('review.disk-scan-fallback', path=missing), text)

    def test_scan_failures_keep_alert(self):
        path = self.scan_dir / 'proj-a'
        path.mkdir()
        (self.scan_dir / 'proj-b').mkdir()
        entry = dict(path='/mount', scan_dir=str(self.scan_dir))
        partial = subprocess.CompletedProcess([], 1, f'bad\n1024\t{path}\n512\t/mount/other\n', 'permission denied')
        for outcome in (subprocess.TimeoutExpired('du', 15), PermissionError(), partial):
            with self.subTest(outcome=outcome), patch.object(shutil, 'disk_usage', return_value=usage(850)), \
                    patch.object(subprocess, 'run', side_effect=[outcome]):
                [result] = daily.check_disk_watch([entry])
                text = daily.review_text({'disk': daily.disk_summary([result])})
                self.assertIn('[CRITICAL] /mount', text)
                self.assertIn('Directory scan incomplete', text)
                timed_out = isinstance(outcome, subprocess.TimeoutExpired)
                self.assertEqual(result['scan_timed_out'], timed_out)
                self.assertEqual(bool(result['scan_error']), not timed_out)
                if outcome is partial:
                    self.assertIn('proj-a (1.0 MiB)', text)
                    self.assertEqual([d['path'] for d in result['top_dirs']], [str(path)])
                else:
                    self.assertEqual(result['top_dirs'], [])

    def test_exact_thresholds(self):
        for used, total, threshold in ((814, 1000, 81.4), (57, 100, 57)):
            for critical, level in ((threshold, 'critical'), (100, 'warn')):
                with self.subTest(threshold=threshold, level=level), \
                        patch.object(shutil, 'disk_usage', side_effect=[usage(used, total), usage(used - 1, total)]):
                    entries = [dict(path=path, warn_pct=threshold, critical_pct=critical)
                               for path in ('/mount', '/other')]
                    at, below = daily.check_disk_watch(entries)
                    self.assertEqual(at['level'], level)
                    self.assertIsInstance(at['used_pct'], float)
                    self.assertEqual(below['level'], 'ok')

    def scan(self, timeout=15, top_n=5):
        with patch.object(shutil, 'disk_usage', return_value=usage(900)):
            [result] = daily.check_disk_watch([dict(path='/mount', scan_dir=str(self.scan_dir),
                                                   timeout_seconds=timeout, top_n=top_n)])
        return result

    def test_deadline_during_scandir_and_before_du(self):
        (self.scan_dir / 'a').mkdir()
        (self.scan_dir / 'b').mkdir()
        for clock in ([0, 1, 2], [0, 1, 1, 2]):
            with self.subTest(clock=clock), patch.object(daily, 'time') as timer, \
                    patch.object(subprocess, 'run') as run:
                timer.monotonic.side_effect = clock
                result = self.scan(timeout=2)
                self.assertTrue(result['scan_timed_out'])
                self.assertFalse(result['scan_error'])
                run.assert_not_called()

    def test_scan_error_at_deadline_also_marks_timeout(self):
        for error in (OSError('scan failed'), ValueError('scan failed')):
            with self.subTest(error=error), patch.object(daily, 'time') as timer, \
                    patch.object(os, 'scandir', side_effect=error):
                timer.monotonic.side_effect = [0, 2]
                result = self.scan(timeout=2)
            self.assertEqual(result['scan_error'], 'scan failed')
            self.assertTrue(result['scan_timed_out'])

    def test_du_byte_batches_share_deadline_and_merge_sizes(self):
        paths = [str(self.scan_dir / (str(i) + '界' * 60)) for i in range(500)]
        entries = [SimpleNamespace(path=p, is_symlink=lambda: False, is_dir=lambda **kw: True) for p in paths]
        elapsed = 0

        def measure(args, **kwargs):
            nonlocal elapsed
            self.assertEqual(args[:2], ['du', '-skx'])
            self.assertLessEqual(sum(len(os.fsencode(p)) + 1 for p in args[2:]), 64 * 1024)
            self.assertEqual(kwargs['timeout'], 10 - elapsed)
            elapsed += 1
            return subprocess.CompletedProcess(args, 0, ''.join(f'{elapsed}\t{p}\n' for p in args[2:]))

        with patch.object(os, 'scandir') as scan, patch.object(daily, 'time') as timer, \
                patch.object(subprocess, 'run', side_effect=measure) as run:
            timer.monotonic.side_effect = lambda: elapsed
            scan.return_value.__enter__.return_value = entries
            result = self.scan(timeout=10)
        self.assertGreater(run.call_count, 1)
        self.assertCountEqual([p for call in run.call_args_list for p in call.args[0][2:]], paths)
        self.assertEqual(result['top_dirs'][0]['bytes'], run.call_count * 1024)
        self.assertFalse(result['scan_error'])
        self.assertFalse(result['scan_timed_out'])

    def test_du_e2big_bisects_and_stops_retries_at_deadline(self):
        for name in ('a', 'b', 'c', 'd'):
            (self.scan_dir / name).mkdir()
        for timeout, expected in ((10, ['d', 'c', 'b', 'a']), (2, ['b', 'a'])):
            elapsed = 0

            def measure(args, **kwargs):
                nonlocal elapsed
                self.assertEqual(kwargs['timeout'], timeout - elapsed)
                elapsed += 1
                if len(args) > 4:
                    raise OSError(errno.E2BIG, 'argument list too long')
                return subprocess.CompletedProcess(args, 0, ''.join(f'{ord(p[-1])}\t{p}\n' for p in args[2:]))

            with self.subTest(timeout=timeout), patch.object(daily, 'time') as timer, \
                    patch.object(subprocess, 'run', side_effect=measure) as run:
                timer.monotonic.side_effect = lambda: elapsed
                result = self.scan(timeout=timeout)
            self.assertEqual([len(call.args[0]) - 2 for call in run.call_args_list], [4, 2, 2][:timeout])
            self.assertEqual(result['scan_timed_out'], timeout == 2)
            self.assertFalse(result['scan_error'])
            self.assertEqual([d['name'] for d in result['top_dirs']], expected)

    def test_single_e2big_keeps_later_measurements(self):
        first, second = self.scan_dir / 'a', self.scan_dir / 'b'
        first.mkdir()
        second.mkdir()
        error = OSError(errno.E2BIG, 'argument list too long')
        success = subprocess.CompletedProcess([], 0, f'42\t{second}\n')
        with patch.object(subprocess, 'run', side_effect=[error, error, success]):
            result = self.scan()
        self.assertEqual(result['scan_error'], str(error))
        self.assertFalse(result['scan_timed_out'])
        self.assertEqual([d['name'] for d in result['top_dirs']], ['b'])

    def test_timeout_keeps_only_complete_records(self):
        first, second = self.scan_dir / 'first', self.scan_dir / 'second'
        first.mkdir()
        second.mkdir()
        output = f'42\t{first}\n99\t{second}'
        for partial in (output, b'bad\xff\n' + output.encode(), None):
            with self.subTest(partial=partial), patch.object(subprocess, 'run',
                                                             side_effect=subprocess.TimeoutExpired('du', 15, output=partial)):
                result = self.scan()
            self.assertTrue(result['scan_timed_out'])
            self.assertFalse(result['scan_error'])
            self.assertEqual([(d['name'], d['bytes']) for d in result['top_dirs']],
                             [('first', 42 * 1024)] if partial else [])

    def test_multiline_du_requires_exact_complete_record(self):
        for path in ('/scan/a\nb', '/scan/a\rb', '/scan/a\n'):
            record = f'42\t{path}\n'
            for partial in (False, True):
                with self.subTest(path=path, partial=partial):
                    self.assertEqual(daily._du_sizes([path], record.encode(), partial=partial), {path: 42 * 1024})
                    for bad in ('42\n', '42\t/scan/a\n', record[:-1], record + '999\t/scan/other\n'):
                        self.assertEqual(daily._du_sizes([path], bad, partial=partial), {})

    def test_newlines_are_measured_separately_and_controls_are_escaped(self):
        names = ['plain', 'tab\tname', 'line\nbreak', 'return\rname', 'control\x1bname']
        for name in names:
            (self.scan_dir / name).mkdir()

        def measure(args, **kwargs):
            self.assertEqual(args[:2], ['du', '-skx'])
            if any('\n' in path or '\r' in path for path in args[2:]):
                self.assertEqual(len(args), 3)
                if '\r' in args[2]:
                    self.assertFalse(kwargs.get('text') or kwargs.get('errors'))
                return subprocess.CompletedProcess(args, 0, f'42\t{args[2]}\n')
            return subprocess.CompletedProcess(args, 0, ''.join(f'1\t{p}\n' for p in args[2:]))

        with patch.object(subprocess, 'run', side_effect=measure) as run:
            result = self.scan()
        self.assertEqual(run.call_count, 3)
        self.assertEqual({d['name']: d['bytes'] for d in result['top_dirs']},
                         {name: (42 if name in names[2:4] else 1) * 1024 for name in names})
        text = '\n'.join(daily.disk_summary([dict(result, path='/mount\nx', scan_dir='/scan\ry')]))
        for escaped in (r'/mount\nx', r'/scan\ry', r'tab\tname', r'line\nbreak', r'return\rname', r'control\x1bname'):
            self.assertIn(escaped, text)
        self.assertNotIn('\t', text)
        self.assertNotIn('\r', text)

    def test_surrogateescaped_directory_is_safe_to_store(self):
        path = str(self.scan_dir / 'bad\udcff')
        entry = SimpleNamespace(path=path, is_symlink=lambda: False, is_dir=lambda **kw: True)
        with patch.object(os, 'scandir') as scan, patch.object(subprocess, 'run') as run:
            scan.return_value.__enter__.return_value = [entry]
            run.return_value = subprocess.CompletedProcess([], 0, f'42\t{path}\n')
            result = self.scan()
        state = store.state('daily.json')
        store.write_json(state, result)
        [directory] = store.read_json(state)['top_dirs']
        self.assertEqual(directory['name'], 'bad\ufffd')
        self.assertEqual(directory['path'], str(self.scan_dir / 'bad\ufffd'))
        self.assertEqual(directory['bytes'], 42 * 1024)

    def test_defaults_deduplication_and_custom_thresholds(self):
        custom = dict(path='/mount', warn_pct=50.5, critical_pct=50.5,
                      top_n=20, timeout_seconds=120)
        self.policy(disk_watch=[custom, dict(custom, scan_dir=''),
                                dict(path='/mount', scan_dir='/mount/projects')])
        self.assertEqual(config.policy()['disk_watch'], [
            dict(custom, scan_dir=''),
            dict(path='/mount', scan_dir='/mount/projects', warn_pct=80, critical_pct=85, top_n=5, timeout_seconds=15),
        ])
        self.assertEqual(config.policy_warnings(), [])
        with patch.object(shutil, 'disk_usage', return_value=usage(505)), patch.object(os, 'scandir') as scan:
            self.assertEqual([r['level'] for r in daily.check_disk_watch()], ['critical', 'ok'])
            scan.assert_not_called()

    def test_normalized_duplicates_warn_only_on_conflicting_options(self):
        first = dict(path='/mount/', scan_dir='/mount/./projects')
        same = dict(path='/mount', scan_dir='/mount/projects/', top_n=5, timeout_seconds=15)
        conflicts = [dict(same, **kw) for kw in (dict(warn_pct=75), dict(critical_pct=95),
                                                  dict(timeout_seconds=30), dict(top_n=4))]
        warnings = []
        with patch.object(os.path, 'realpath', side_effect=AssertionError):
            entries = config.validated_disk_watch([first, same, *conflicts, dict(path='/mount'),
                                                   dict(path='/mount/.', scan_dir='')], warnings)
        self.assertEqual(entries, [dict(first, warn_pct=80, critical_pct=85, top_n=5, timeout_seconds=15),
                                   dict(path='/mount', scan_dir='', warn_pct=80, critical_pct=85,
                                        top_n=5, timeout_seconds=15)])
        self.assertEqual(len(warnings), len(conflicts))
        for index, warning in enumerate(warnings, 2):
            self.assertIn('Invalid policy override disk_watch', warning)
            self.assertIn(f'disk_watch[{index}]', warning)

    def test_parent_components_rejected_before_deduplication(self):
        warnings = []
        entries = config.validated_disk_watch([
            dict(path='/missing/../disk'), dict(path='/disk'),
            dict(path='/disk', scan_dir='/missing/../scan'), dict(path='/disk', scan_dir='/scan'),
            dict(path='/disk..name')], warnings)
        self.assertEqual([(e['path'], e['scan_dir']) for e in entries],
                         [('/disk', ''), ('/disk', '/scan'), ('/disk..name', '')])
        self.assertEqual(len(warnings), 2)
        self.assertIn('disk_watch[0].path', warnings[0])
        self.assertIn('disk_watch[2].scan_dir', warnings[1])

    def test_invalid_paths_cannot_break_daily_json(self):
        bad = [{'path': '/mount', key: value} for key in ('path', 'scan_dir')
               for value in (None, '/m\0x', '/m\tx', '/m\nx', '/m\rx', '/m\x1fx', '/m\x7fx',
                             '/m\x80x', '/m\x85x', '/m\x9fx', '/m\ud800x', '/m\udcffx')]
        store.path('policy.json').write_text(json.dumps(dict(language='en', disk_watch=bad + [dict(path='/mount')])))
        with patch.object(shutil, 'disk_usage', return_value=usage(900)) as read:
            [result], text = self.report()
        read.assert_called_once_with('/mount')
        self.assertEqual(result['scan_dir'], '')
        self.assertIn('[CRITICAL] /mount', text)
        self.assertEqual(len(config.policy_warnings()), len(bad))

    def test_invalid_policy(self):
        for value in (None, {}, 'bad', False):
            with self.subTest(value=value):
                self.policy(disk_watch=value)
                self.assertEqual(config.policy()['disk_watch'], [])
                self.assertEqual(config.policy_warnings(), [
                    t('policy.bad-override', key='disk_watch', field='disk_watch', expected='list')])
        bad = [None, [], {}, dict(path=''), dict(path=None), dict(path='/mount', extra=True),
               dict(path='/mount', warn_pct=90, critical_pct=80)]
        for key in ('path', 'scan_dir'):
            for value in ('relative', ' /mount', '/mount ', False, 0, []):
                bad.append({'path': '/mount', key: value})
        for key in ('warn_pct', 'critical_pct', 'timeout_seconds'):
            for value in (True, 0, -1, '80', float('nan'), float('inf'), 10**400, 121 if key == 'timeout_seconds' else 101):
                bad.append({'path': '/mount', key: value})
        bad.extend(dict(path='/mount', top_n=v) for v in (True, 0, -1, 21, 1.0, None))
        self.policy(disk_watch=bad + [dict(path='/mount')])
        self.assertEqual([e['path'] for e in config.policy()['disk_watch']], ['/mount'])
        warnings = config.policy_warnings()
        self.assertEqual(len(warnings), len(bad))
        for index, warning in enumerate(warnings):
            self.assertIn('Invalid policy override disk_watch', warning)
            self.assertIn(f'disk_watch[{index}]', warning)

    def test_pack_cannot_inject_paths(self):
        self.assertNotIn('disk_watch', govern.PROTECTED_KEYS)
        with patch.object(config, 'PACKS', self.tmp / 'packs'):
            store.write_json(config.PACKS / 'sample' / 'settings.json', {'disk_watch': [dict(path='/mount')]})
            self.policy(packs=['sample'])
            self.assertEqual(config.policy()['disk_watch'], [])
            self.assertEqual(config.policy_warnings(), [t('policy.user-only', pack='sample', key='disk_watch')])

    def test_real_du_only_reports_immediate_directories(self):
        large = self.scan_dir / 'proj a'
        nested = large / 'nested'
        nested.mkdir(parents=True)
        (nested / 'data').write_bytes(os.urandom(256 * 1024))
        small = self.scan_dir / 'proj-b'
        small.mkdir()
        (self.scan_dir / 'file').touch()
        (self.scan_dir / 'link').symlink_to(large, target_is_directory=True)
        with patch.object(shutil, 'disk_usage', return_value=usage(900)):
            [result] = daily.check_disk_watch([dict(path='/mount', scan_dir=str(self.scan_dir))])
        self.assertFalse(result['scan_error'])
        first, second = result['top_dirs']
        self.assertEqual([first['path'], second['path']], [str(large), str(small)])
        self.assertGreaterEqual(first['bytes'], 256 * 1024)
        self.assertGreater(first['bytes'], second['bytes'])
