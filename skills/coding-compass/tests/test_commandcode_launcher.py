"""Command Code launcher resolution tests; all mutable state lives in TEMP."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from agy_task.backends import get_backend


class CommandCodeLauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve() / 'workspace'
        self.root.mkdir()
        self.runs = self.root.parent / 'runs'
        self.runs.mkdir()

    def test_configured_launchers_preserve_prompt_without_shell(self):
        folder = self.root / 'launcher with spaces'
        folder.mkdir()
        node, script = folder / 'node.exe', folder / 'index.mjs'
        node.touch()
        script.touch()
        config = self.runs / 'agents.json'
        # Keep unrelated role/model settings aligned with the current schema.
        baseline = Path(__file__).resolve().parents[1] / 'agents/agents.json'
        config_data = json.loads(baseline.read_text(encoding='utf-8'))
        for suffix, content, expected in (
            ('', f'#!/bin/sh\nexec "{node}" "{script}" "$@"\n', [str(node), str(script)]),
            ('.cmd', f'@echo off\n"{node}" "{script}" %*\n', [str(node), str(script)]),
            ('.exe', '', None),
        ):
            with self.subTest(suffix=suffix):
                if sys.platform != 'win32' and suffix:
                    continue
                launcher = folder / ('command-code' + suffix)
                launcher.write_text(content, encoding='utf-8')
                if sys.platform != 'win32':
                    launcher.chmod(0o755)
                agent = config_data['agents'].setdefault('commandcode', {
                    'command': str(launcher), 'max_parallel': 1,
                    'models': {'test': {'channel': 'test', 'effort': 'high',
                                        'role': 'worker', 'bench': {}}}})
                agent['command'] = str(launcher)
                config.write_text(json.dumps(config_data), encoding='utf-8')
                with mock.patch.dict(os.environ, COMMANDCODE_BIN='', AGY_TASK_AGENTS_CONFIG=str(config)):
                    prompt = 'quoted "text"\nand $variables remain literal'
                    cmd = get_backend('commandcode').build_cmd(
                        prompt, 'session-123', None, None, 'deepseek/deepseek-v4.1-flash', None,
                        self.root, self.runs, self.runs)
                prefix = [str(launcher)] if sys.platform != 'win32' else (expected or [str(launcher)])
                self.assertEqual(cmd[:len(prefix) + 3], prefix + ['-p', '--resume', 'session-123'])
                self.assertEqual(cmd[-1].split('\n\n', 1)[1], prompt)

    def test_environment_launcher_override(self):
        with mock.patch.dict(os.environ, COMMANDCODE_BIN='node.exe custom.mjs --custom-flag',
                             AGY_TASK_AGENTS_CONFIG=str(self.runs / 'missing.json')):
            cmd = get_backend('commandcode').build_cmd(
                'prompt', None, None, None, 'deepseek/deepseek-v4.1-flash', None, self.root, self.runs, self.runs)
        self.assertEqual(cmd[:4], ['node.exe', 'custom.mjs', '--custom-flag', '-p'])

    @unittest.skipIf(sys.platform == 'win32', 'POSIX launcher resolution')
    def test_posix_bare_config_resolves_from_path(self):
        from agy_task.backends.commandcode import _locate_commandcode_cmd
        folder = self.root / 'stub bin'
        folder.mkdir()
        stub = folder / 'command-code'
        stub.write_text('#!/bin/sh\nexit 3\n', encoding='utf-8')
        stub.chmod(0o755)
        config = self.runs / 'agents.json'
        baseline = Path(__file__).resolve().parents[1] / 'agents/agents.json'
        config_data = json.loads(baseline.read_text(encoding='utf-8'))
        config_data['agents']['commandcode']['command'] = 'command-code'
        config.write_text(json.dumps(config_data), encoding='utf-8')
        with mock.patch.dict(os.environ, {
                'COMMANDCODE_BIN': '',
                'AGY_TASK_AGENTS_CONFIG': str(config),
                'PATH': str(folder) + os.pathsep + os.environ.get('PATH', ''),
        }):
            self.assertEqual(_locate_commandcode_cmd(), [str(stub)])

    @unittest.skipIf(sys.platform == 'win32', 'POSIX launcher resolution')
    def test_posix_missing_launcher_error_names_command(self):
        import platform_ops
        with mock.patch.dict(os.environ, {'PATH': ''}), \
             mock.patch.object(platform_ops.Path, 'home',
                               return_value=Path(self.tmp.name) / 'no-home'):
            with self.assertRaises(FileNotFoundError) as caught:
                platform_ops.which_launcher('definitely-missing-command-code')
        self.assertIn('definitely-missing-command-code', str(caught.exception))

    @unittest.skipIf(sys.platform == 'win32', 'POSIX launcher resolution')
    def test_posix_missing_configured_launcher_error_names_command(self):
        from agy_task.backends.commandcode import _locate_commandcode_cmd
        import platform_ops
        config = self.runs / 'agents.json'
        baseline = Path(__file__).resolve().parents[1] / 'agents/agents.json'
        config_data = json.loads(baseline.read_text(encoding='utf-8'))
        config_data['agents']['commandcode']['command'] = 'command-code'
        config.write_text(json.dumps(config_data), encoding='utf-8')
        with mock.patch.dict(os.environ, {
                'COMMANDCODE_BIN': '',
                'AGY_TASK_AGENTS_CONFIG': str(config),
                'PATH': '',
        }), mock.patch.object(platform_ops.Path, 'home',
                              return_value=Path(self.tmp.name) / 'no-home'):
            with self.assertRaises(FileNotFoundError) as caught:
                _locate_commandcode_cmd()
        self.assertIn('command-code', str(caught.exception))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows install fallback')
    def test_windows_bare_config_falls_back_to_user_install(self):
        from agy_task.backends.commandcode import _locate_commandcode_cmd
        home = Path(self.tmp.name) / 'home with space'
        install = home / '.local' / 'bin'
        install.mkdir(parents=True)
        node, script = install / 'node.exe', install / 'index.mjs'
        node.touch()
        script.touch()
        launcher = install / 'command-code'
        launcher.write_text(f'@echo off\n"{node}" "{script}" %*\n', encoding='utf-8')
        config = self.runs / 'agents.json'
        baseline = Path(__file__).resolve().parents[1] / 'agents/agents.json'
        config_data = json.loads(baseline.read_text(encoding='utf-8'))
        config_data['agents']['commandcode']['command'] = 'command-code'
        config.write_text(json.dumps(config_data), encoding='utf-8')
        with mock.patch.dict(os.environ, {
                'COMMANDCODE_BIN': '',
                'AGY_TASK_AGENTS_CONFIG': str(config),
                'PATH': '',
        }), mock.patch.object(Path, 'home', return_value=home):
            self.assertEqual(_locate_commandcode_cmd(), [str(node), str(script)])
            launcher.unlink()
            with self.assertRaises(FileNotFoundError) as caught:
                _locate_commandcode_cmd()
        self.assertIn('command-code', str(caught.exception))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows .cmd launcher resolution')
    def test_windows_bare_config_resolves_cmd_through_path(self):
        from agy_task.backends.commandcode import _locate_commandcode_cmd
        folder = self.root / 'cmd bin'
        folder.mkdir()
        node, script = folder / 'node.exe', folder / 'index.mjs'
        launcher = folder / 'command-code.cmd'
        launcher.write_text(f'@echo off\n"{node}" "{script}" %*\n', encoding='utf-8')
        config = self.runs / 'agents.json'
        baseline = Path(__file__).resolve().parents[1] / 'agents/agents.json'
        config_data = json.loads(baseline.read_text(encoding='utf-8'))
        config_data['agents']['commandcode']['command'] = 'command-code'
        config.write_text(json.dumps(config_data), encoding='utf-8')
        with mock.patch.dict(os.environ, {
                'COMMANDCODE_BIN': '',
                'AGY_TASK_AGENTS_CONFIG': str(config),
                'PATH': str(folder) + os.pathsep + os.environ.get('PATH', ''),
        }):
            self.assertEqual(_locate_commandcode_cmd(), [str(node), str(script)])


if __name__ == '__main__':
    unittest.main()
