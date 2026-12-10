import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
FIXTURES = Path(__file__).resolve().parent / 'fixtures'


class Home(unittest.TestCase):
    """Each test gets its own HOME and data directory, so nothing touches the real ones."""

    def setUp(self):
        from agentkit.cli import AGENT_ENV
        self.tmp = Path(tempfile.mkdtemp(prefix='agent-kit-test-'))
        self.old = {k: os.environ.get(k) for k in ('HOME', 'AGENT_KIT_HOME', 'LANG', 'CODEX_HOME', 'AGENT_KIT_SEAT',
                                                    'LC_ALL', 'PATH', 'TMUX', 'TMUX_PANE', 'AGENT_KIT_NO_TMUX',
                                                    'ANTIGRAVITY_CSRF_TOKEN', 'ANTIGRAVITY_APP_DATA_DIR',
                                                    'ANTIGRAVITY_LS_VERSION', *AGENT_ENV)}
        for k in (*AGENT_ENV, 'TMUX', 'TMUX_PANE', 'ANTIGRAVITY_CSRF_TOKEN', 'ANTIGRAVITY_APP_DATA_DIR',
                  'ANTIGRAVITY_LS_VERSION'):
            os.environ.pop(k, None)  # tests do not run inside a harness or tmux, whatever runs them
        os.environ['HOME'] = str(self.tmp / 'home')
        os.environ['AGENT_KIT_HOME'] = str(self.tmp / 'home' / '.agent-kit')
        os.environ['LANG'] = 'en_US.UTF-8'
        os.environ.pop('LC_ALL', None)
        os.environ.pop('CODEX_HOME', None)
        os.environ.pop('AGENT_KIT_SEAT', None)
        os.environ.pop('AGENT_KIT_NO_TMUX', None)
        (self.tmp / 'home').mkdir()
        self.project = self.tmp / 'proj'
        self.project.mkdir()
        subprocess.run(['git', 'init', '-q', str(self.project)])
        from agentkit import config
        config._cache.clear()

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def home(self):
        return Path(os.environ['AGENT_KIT_HOME'])

    def policy(self, **values):
        from agentkit import config, store
        p = store.path('policy.json')
        data = store.read_json(p, {})
        data.update(values)
        store.write_json(p, data)
        config._cache.clear()

    # payload builders --------------------------------------------------------------
    def claude(self, event, sid='s1', cwd=None, **kw):
        d = {'hook_event_name': event, 'session_id': sid, 'cwd': str(cwd or self.project), 'transcript_path': ''}
        d.update(kw)
        return d

    def run_hook(self, harness, payload):
        from agentkit import hook
        return hook.handle(harness, payload)

    def cli(self, *args, input_text='', cwd=None, env=None):
        e = dict(os.environ)
        e.update(env or {})
        p = subprocess.run([str(REPO / 'bin' / 'agent-kit'), *args], capture_output=True, text=True, env=e,
                           input=input_text, cwd=str(cwd or self.project))
        return p.returncode, p.stdout, p.stderr


def load(name):
    return json.loads((FIXTURES / name).read_text())
