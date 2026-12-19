"""Panel button and refresh paths must not flash a Windows console."""
import json
from contextlib import ExitStack
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
SCRIPTS_DIR = TESTS_DIR.parent / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import git_remotes
from run_history import auto_finish, ticket_sync, tickets

CREATE_NO_WINDOW = 0x08000000


def completed(stdout='', returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr='')


class PanelSubprocessCall:
    def start_patches(self, stack, platform, fake, *extra):
        stack.enter_context(patch.object(sys, 'platform', platform))
        stack.enter_context(patch.object(subprocess, 'CREATE_NO_WINDOW', CREATE_NO_WINDOW, create=True))
        for context in extra:
            stack.enter_context(context)
        return stack.enter_context(patch.object(subprocess, 'run', return_value=fake))

    def call(self, name, platform):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            if name == 'git_remotes':
                repo = root / 'repo'
                repo.mkdir()
                git_remotes._GIT_REMOTE_REPO_CACHE.clear()
                fake = completed('git@github.com:owner/repo.git\n')
                with ExitStack() as stack:
                    run = self.start_patches(stack, platform, fake)
                    value = git_remotes.resolve_git_github_repo(repo)
                return value, run
            if name == 'tickets':
                fake = completed(json.dumps({'number': 7, 'title': 'Ticket'}))
                with ExitStack() as stack:
                    run = self.start_patches(stack, platform, fake)
                    value = tickets._run_gh_view(['gh'], 'owner/repo', 7, 'number,title')
                return value, run
            if name == 'ticket_sync':
                payload = {'data': {'repository': {'issues': {
                    'nodes': [{
                        'number': 3,
                        'title': 'Issue',
                        'state': 'OPEN',
                        'labels': {'nodes': []},
                        'parent': None,
                        'blockedBy': {'nodes': []},
                    }],
                    'pageInfo': {'hasNextPage': False},
                }}}}
                fake = completed(json.dumps(payload))
                gh_available = patch.object(tickets, 'is_gh_available', return_value=(True, ['gh']))
                with ExitStack() as stack:
                    run = self.start_patches(stack, platform, fake, gh_available)
                    value = ticket_sync.sync_tickets('owner/repo', runs_dir=root)
                return value, run
            if name == 'auto_finish':
                repo = root / 'repo'
                (repo / '.git').mkdir(parents=True)
                auto_finish._MERGED_CACHE.clear()
                fake = completed()
                with ExitStack() as stack:
                    run = self.start_patches(stack, platform, fake)
                    value = auto_finish._is_branch_merged({'cwd': str(repo), 'branch': 'task/x'}, 'run-1')
                return value, run
            raise AssertionError(f'unknown call site {name}')


class TestWindowsPanelSubprocesses(PanelSubprocessCall, unittest.TestCase):
    def test_git_remotes_hides_console(self):
        value, run = self.call('git_remotes', 'win32')
        self.assertEqual(value, 'owner/repo')
        self.assertEqual(run.call_args.kwargs['creationflags'], CREATE_NO_WINDOW)
        self.assertEqual(run.call_args.kwargs['timeout'], 2.0)
        self.assertEqual(run.call_args.args[0][:2], ['git', '-C'])

    def test_ticket_lookup_hides_console(self):
        value, run = self.call('tickets', 'win32')
        self.assertEqual(value, {'number': 7, 'title': 'Ticket'})
        self.assertEqual(run.call_args.kwargs['creationflags'], CREATE_NO_WINDOW)
        self.assertEqual(run.call_args.args[0][:2], ['gh', 'issue'])

    def test_ticket_sync_hides_console(self):
        value, run = self.call('ticket_sync', 'win32')
        self.assertEqual(value['repo'], 'owner/repo')
        self.assertEqual([t['number'] for t in value['tickets']], [3])
        self.assertEqual(run.call_args.kwargs['creationflags'], CREATE_NO_WINDOW)
        self.assertEqual(run.call_args.args[0][:2], ['gh', 'api'])

    def test_auto_finish_hides_console(self):
        value, run = self.call('auto_finish', 'win32')
        self.assertTrue(value)
        self.assertEqual(run.call_args.kwargs['creationflags'], CREATE_NO_WINDOW)
        self.assertEqual(run.call_args.args[0], ['git', 'merge-base', '--is-ancestor', 'task/x', 'HEAD'])


class TestNonWindowsPanelSubprocesses(PanelSubprocessCall, unittest.TestCase):
    def test_results_unchanged_and_no_flags(self):
        expected = {
            'git_remotes': 'owner/repo',
            'tickets': {'number': 7, 'title': 'Ticket'},
            'auto_finish': True,
        }
        for name, want in expected.items():
            with self.subTest(name=name):
                value, run = self.call(name, 'linux')
                self.assertEqual(run.call_args.kwargs['creationflags'], 0)
                self.assertEqual(value, want)
        with self.subTest(name='ticket_sync'):
            value, run = self.call('ticket_sync', 'linux')
            self.assertEqual(run.call_args.kwargs['creationflags'], 0)
            self.assertEqual([t['number'] for t in value['tickets']], [3])


if __name__ == '__main__':
    unittest.main()
