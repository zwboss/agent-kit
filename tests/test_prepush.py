"""The repository's own pre-push check (.githooks): pushes to a scratch bare remote."""
import hashlib
import os
import shutil
import subprocess
import unittest
from pathlib import Path

from helpers import REPO, Home


class PrePush(Home):

    def setUp(self):
        super().setUp()
        self.remote = self.tmp / 'remote.git'
        subprocess.run(['git', 'init', '-q', '--bare', str(self.remote)], check=True)
        self.work = self.tmp / 'work'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(self.work)], check=True)
        shutil.copytree(REPO / '.githooks', self.work / '.githooks')
        (self.work / '.githooks' / 'denylist.sha256').unlink()
        os.symlink(REPO / 'agentkit', self.work / 'agentkit')          # the registry check reads agent-kit's seats
        (self.work / '.git' / 'info' / 'exclude').write_text('agentkit\n')
        self.git('remote', 'add', 'origin', str(self.remote))
        self.list = self.tmp / 'private' / 'denylist.txt'
        self.list.parent.mkdir()
        self.list.write_text('# private words\nsecret-host\nmy_project\n')

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.work), '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                              capture_output=True, text=True)

    def commit(self, name, text, message='change'):
        (self.work / name).write_text(text)
        self.git('add', name)
        self.git('add', '.githooks')
        return self.git('commit', '-qm', message)

    def push(self, *extra):
        return self.git('push', *extra, 'origin', 'main')

    def install(self):
        p = subprocess.run(['sh', '.githooks/install', str(self.list)], cwd=str(self.work), capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_without_the_list_nothing_is_pushed(self):
        self.git('config', 'core.hooksPath', '.githooks')
        self.commit('a.txt', 'plain\n')
        p = self.push()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('no private word list', p.stderr)
        self.git('config', 'agentkit.denylist', str(self.tmp / 'missing.txt'))
        self.assertNotEqual(self.push().returncode, 0)

    def test_private_words_in_files_or_messages_are_refused_and_plain_ones_pass(self):
        self.install()
        self.commit('a.txt', 'plain\n')
        self.assertEqual(self.push().returncode, 0)
        self.commit('b.txt', 'runs on Secret-Host\n')                                  # case does not matter
        p = self.push()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('private words', p.stderr)
        self.git('reset', '-q', '--hard', 'HEAD~1')
        self.commit('c.txt', 'plain too\n', message='fix my_project')
        self.assertNotEqual(self.push().returncode, 0)
        self.git('reset', '-q', '--hard', 'HEAD~1')
        self.commit('d.txt', 'still plain\n')
        self.assertEqual(self.push().returncode, 0)

    def test_a_list_other_than_the_one_the_repository_names_refuses_the_push(self):
        (self.work / '.githooks' / 'denylist.sha256').write_text(hashlib.sha256(self.list.read_bytes()).hexdigest() + '\n')
        self.install()
        self.commit('a.txt', 'plain\n')
        self.assertEqual(self.push().returncode, 0)
        self.list.write_text(self.list.read_text() + 'another-word\n')                # changed here, not recorded
        self.commit('b.txt', 'plain\n')
        p = self.push()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('not the one this repository expects', p.stderr)
        (self.work / '.githooks' / 'denylist.sha256').write_text(hashlib.sha256(self.list.read_bytes()).hexdigest() + '\n')
        self.commit('c.txt', 'plain\n', message='word list updated')                   # recorded in the same push
        self.assertEqual(self.push().returncode, 0)

    def test_a_registered_window_name_the_list_does_not_cover_refuses_the_push(self):
        from agentkit import store
        store.write_json(store.path('seats.json'), {'governance': '', 'pending': {}, 'seats': {'name:night-desk': {'duty': 'x'}}})
        self.install()
        self.commit('a.txt', 'plain\n')
        p = self.push()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn('night-desk', p.stderr)
        self.list.write_text(self.list.read_text() + 'night-desk\n')
        self.assertEqual(self.push().returncode, 0)

    def test_a_rewritten_history_is_checked_whole(self):
        self.install()
        self.commit('a.txt', 'plain\n')
        self.assertEqual(self.push().returncode, 0)
        self.git('checkout', '-q', '--orphan', 'new')
        self.commit('a.txt', 'secret-host\n')
        self.commit('a.txt', 'plain\n')
        self.git('branch', '-q', '-D', 'main')
        self.git('branch', '-q', '-m', 'main')
        p = self.push('--force')
        self.assertNotEqual(p.returncode, 0)                                            # an old commit of it has the word
        self.assertIn('private words', p.stderr)


if __name__ == '__main__':
    unittest.main()
