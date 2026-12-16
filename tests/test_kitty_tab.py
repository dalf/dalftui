"""Open picked SSH hosts in a new tab of the kitty window where Ctrl+B F2 was pressed."""
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import test_install as install_tests
from dalftui.linux import ssh_picker

KITTY = {'KITTY_LISTEN_ON': 'unix:/run/user/1000/kitty-42', 'KITTY_WINDOW_ID': '7', 'TERM': 'xterm-kitty'}


@unittest.skipUnless(sys.platform.startswith('linux'), 'The picker reads the tmux client through /proc')
class KittyTabTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='dalftui-kitty-')
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.record = self.directory / 'kitten.json'
        kitten = self.directory / 'kitten'
        kitten.write_text(f'#!{sys.executable}\nimport json, os, sys\n'
                          f'open({str(self.record)!r}, "w").write(json.dumps(sys.argv[1:]))\n'
                          'sys.stderr.write(os.environ.get("TEST_KITTEN_ERROR", ""))\n'
                          'sys.exit(int(os.environ.get("TEST_KITTEN_STATUS", "0")))\n', encoding='utf-8')
        kitten.chmod(0o755)
        path = patch.dict(os.environ, {'PATH': f'{self.directory}{os.pathsep}{os.environ["PATH"]}'})
        path.start()
        self.addCleanup(path.stop)

    def client(self, env):
        """A stand-in tmux client; the picker reads its environment through /proc."""
        process = subprocess.Popen(['sleep', '30'], env=env)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        return process.pid

    def test_clients_outside_kitty_or_without_a_socket_get_an_error(self):
        plain = {name: value for name, value in os.environ.items() if not name.startswith('KITTY_')}
        for env in (plain, dict(plain, KITTY_WINDOW_ID='7'), {**plain, **KITTY, 'TERM': 'xterm-256color'}):
            pid = self.client(env)
            with self.assertRaisesRegex(RuntimeError, 'no kitty remote control socket'):
                ssh_picker.open_window('prod', client_pid=pid)
        with self.assertRaisesRegex(RuntimeError, 'no kitty remote control socket'):
            ssh_picker.open_window('prod')
        self.assertFalse(self.record.exists())

    def test_launch_failures_are_reported(self):
        pid = self.client(dict(os.environ, **KITTY))
        for env, expected in (({'TEST_KITTEN_STATUS': '1', 'TEST_KITTEN_ERROR': 'Error: No matching windows'},
                               'No matching windows'),
                              ({'TEST_KITTEN_STATUS': '1'}, 'Could not open a kitty tab')):
            with self.subTest(expected=expected), patch.dict(os.environ, env):
                with self.assertRaisesRegex(RuntimeError, expected):
                    ssh_picker.open_window('prod', client_pid=pid)
        with patch.object(ssh_picker.shutil, 'which', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'kitten was not found in PATH'):
                ssh_picker.open_window('prod', client_pid=pid)

    def own_window(self, env):
        """Run open_window as kitty's SSH-tab overlay would, with env as its own environment."""
        plain = {name: value for name, value in os.environ.items()
                 if not name.startswith('KITTY_') and name != 'TMUX'}
        with patch.dict(os.environ, {**plain, **env}, clear=True):
            ssh_picker.open_window('prod', own_window=True)
        return json.loads(self.record.read_text())

    def test_an_overlay_opens_the_tab_next_to_its_own_kitty_window(self):
        self.assertEqual(self.own_window(KITTY),
                         ['@', '--to', KITTY['KITTY_LISTEN_ON'], 'launch', '--type=tab',
                          '--match', 'window_id:7', '--', *connect_command('prod')])

    def test_an_overlay_uses_its_own_window_even_when_kitty_inherited_tmux(self):
        self.assertIn('window_id:7', self.own_window({**KITTY, 'TMUX': '/tmp/tmux-1000/default,1,0'}))

    def test_an_overlay_without_kitty_gets_an_error(self):
        for env, expected in (({}, 'this window has no kitty remote control socket'),
                              ({**KITTY, 'TERM': 'xterm-256color'}, 'this window has no kitty')):
            with self.subTest(env=env), self.assertRaisesRegex(RuntimeError, expected):
                self.own_window(env)
        self.assertFalse(self.record.exists())

    def test_the_overlay_flag_excludes_a_tmux_client(self):
        from dalftui import ssh  # pylint: disable=import-outside-toplevel
        with (patch.object(sys, 'argv', ['ssh_picker.py', '--kitty-window-from-env', '--client-pid', '1']),
              patch('sys.stderr'), self.assertRaises(SystemExit) as raised):
            ssh.main()
        self.assertEqual(raised.exception.code, 2)
        with (patch.object(sys, 'argv', ['ssh_picker.py', '--kitty-window-from-env']),
              patch.object(ssh_picker, 'run_picker', return_value=0) as picker):
            self.assertEqual(ssh.main(), 0)
        self.assertEqual(picker.call_args.kwargs['own_window'], True)

    def test_a_failed_pick_waits_so_kitty_keeps_the_tab(self):
        from dalftui import ssh  # pylint: disable=import-outside-toplevel
        for platform, waits in (('linux', True), ('win32', False)):
            with (self.subTest(platform=platform), patch.object(sys, 'platform', platform),
                  patch.object(sys, 'argv', ['ssh_picker.py', '--pick']),
                  patch.object(ssh, 'pick_host', side_effect=RuntimeError('bad config')),
                  patch('sys.stderr'), patch('builtins.input', return_value='') as wait):
                self.assertEqual(ssh.main(), 1)
            self.assertEqual(wait.called, waits)


def connect_command(host):
    from dalftui import ssh  # pylint: disable=import-outside-toplevel
    return [sys.executable, str(ssh.CHECKOUT_ROOT / 'bin/ssh_picker.py'), '--connect', host]


def kitty_maps():
    """kitty.conf's picker maps: {key sequence: (map options, launch arguments)}."""
    maps = {}
    for line in (ROOT / 'config/kitty.conf').read_text(encoding='utf-8').splitlines():
        if line.startswith('map ') and 'ssh_picker.py' in line:
            # kitty splits map options and actions like a POSIX shell, then reads $$ as $.
            words = [word.replace('$$', '$') for word in shlex.split(line[len('map '):])]
            launch = words.index('launch')
            maps[words[launch - 1]] = (words[:launch - 1], words[launch + 1:])
    return maps


def matches(expression, argv):
    """Evaluate kitty's "cmdline:A and (cmdline:B or cmdline:C)": each regex searches every argument."""
    first, second, third = re.fullmatch(r'cmdline:(\S+) and \(cmdline:(\S+) or cmdline:(\S+)\)',
                                        expression).groups()
    found = [any(re.search(pattern, word) for word in argv) for pattern in (first, second, third)]
    return found[0] and (found[1] or found[2])


class KittyPickerMapTests(unittest.TestCase):
    """kitty takes Ctrl+B F2 only in tabs without local tmux, and Ctrl+Shift+F2 everywhere."""

    def run_map(self, arguments):
        """Run a map's sh -c command with a stand-in uv; return the argv uv received."""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='dalftui-kitty-map-')))
        record = directory / 'uv.json'
        (directory / 'bin').mkdir()
        uv = directory / 'bin/uv'
        uv.write_text(f'#!{sys.executable}\nimport json, sys\n'
                      f'open({str(record)!r}, "w").write(json.dumps(sys.argv[1:]))\n', encoding='utf-8')
        uv.chmod(0o755)
        self.assertEqual(arguments[:2], ['sh', '-c'])
        for config in ({'XDG_CONFIG_HOME': str(directory / 'xdg')}, {}):
            with self.subTest(config=config):
                env = {'HOME': str(directory), 'PATH': f'{directory / "bin"}:/usr/bin:/bin', **config}
                subprocess.run(arguments, env=env, check=True, timeout=10)
                expected = Path(config.get('XDG_CONFIG_HOME', directory / '.config'))
                argv = json.loads(record.read_text())
                self.assertEqual(argv[:4], ['run', '--no-project', '--python', '>=3.11'])
                self.assertEqual(argv[4], str(expected / 'dalftui/bin/ssh_picker.py'))
        return ['uv', *argv]

    def test_ctrl_b_f2_shows_the_picker_over_ssh_and_picker_tabs_only(self):
        options, arguments = kitty_maps()['ctrl+b>f2']
        # --when-focus-on is kitty 0.32; other map options, such as --timeout (0.46), would
        # make the kitty 0.41 that ./install accepts drop the whole map.
        self.assertEqual(len(options), 2)
        self.assertEqual(options[0], '--when-focus-on')
        expression = options[1]
        self.assertEqual(arguments[:3], ['--type=overlay', '--title', 'SSH hosts'])
        overlay = self.run_map(arguments[3:])
        self.assertEqual(overlay[-1], '--kitty-window-from-env')
        picker = self.run_map(kitty_maps()['ctrl+shift+f2'][1][1:])
        for argv, expected in ((connect_command('prod'), True),
                               ([*connect_command('prod'), '--plain'], True),
                               (picker, True),
                               (overlay, False),
                               (['tmux', 'new-session', '-A'], False),
                               (['sh', '-c', 'exec sh ~/.config/dalftui/bin/tmux-start.sh'], False)):
            with self.subTest(argv=argv):
                self.assertEqual(matches(expression, argv), expected)

    def test_ctrl_shift_f2_opens_a_new_tab_with_the_picker(self):
        options, arguments = kitty_maps()['ctrl+shift+f2']
        self.assertEqual(options, [])
        self.assertEqual(arguments[0], '--type=tab')
        self.assertEqual(self.run_map(arguments[1:])[-1], '--pick')

    @unittest.skipUnless(shutil.which('kitty'), 'kitty is not installed')
    def test_kitty_loads_the_maps_and_evaluates_the_match_itself(self):
        program = (
            'import json, re, sys\n'
            'from kitty.config import load_config\n'
            'from kitty.search_query_parser import search\n'
            'opts = load_config(sys.argv[1])\n'
            'found = {}\n'
            'for mode in opts.keyboard_modes.values():\n'
            '    for definitions in mode.keymap.values():\n'
            '        for d in definitions:\n'
            '            if "ssh_picker.py" in d.definition:\n'
            '                found[d.options.when_focus_on] = d.options.timeout\n'
            'windows = dict(enumerate(json.loads(sys.argv[2])))\n'
            'def get(location, query, candidates):\n'
            '    pattern = re.compile(query)\n'
            '    return {w for w in candidates if any(pattern.search(a) for a in windows[w])}\n'
            'expression = next(e for e in found if e)\n'
            'print(json.dumps([found[expression], sorted(search(expression, ("cmdline",), set(windows), get))]))\n')
        argvs = [connect_command('prod'), ['uv', 'run', 'x/bin/ssh_picker.py', '--pick'],
                 ['uv', 'run', 'x/bin/ssh_picker.py', '--kitty-window-from-env'], ['tmux']]
        script = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='dalftui-kitty-'))) / 'check.py'
        script.write_text(program, encoding='utf-8')
        result = subprocess.run(['kitty', '+launch', str(script), str(ROOT / 'config/kitty.conf'),
                                 json.dumps(argvs)], capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout.splitlines()[-1]), [None, [0, 1]])


@unittest.skipUnless(sys.platform.startswith('linux'), 'The picker reads the tmux client through /proc')
class KittyPickerKeyTests(install_tests.TmuxFixture):
    profile = 'desktop'

    def test_prefix_f2_passes_the_pressing_clients_pid_to_the_picker(self):
        import pty  # pylint: disable=import-outside-toplevel
        self.start()
        self.do_reload()
        record, recorder = self.directory / 'picker.json', self.directory / 'record.py'
        recorder.write_text('import json, os, sys\n'
                            'open(sys.argv[1], "w").write(json.dumps([os.getcwd(), *sys.argv[2:]]))\n')
        # The popup runs this instead of uv and the picker.
        self.tmux('set-environment', '-gh', 'DALFTUI_PYTHON',
                  shlex.join([sys.executable, str(recorder), str(record)]))
        pid, client = pty.fork()
        if not pid:
            os.execvpe('tmux', [*self.command, 'attach', '-t', 'verify'],
                       {**self.env, **KITTY, 'TERM': 'xterm-256color'})
        self.addCleanup(os.waitpid, pid, 0)
        self.addCleanup(os.close, client)

        def answer(seconds, keys=b''):
            os.write(client, keys)
            until = time.monotonic() + seconds
            while time.monotonic() < until and not record.exists():
                if select.select([client], [], [], 0.1)[0]:
                    os.read(client, 65536)
        answer(2)
        answer(0.3, b'\x02')
        answer(10, b'\x1bOQ')  # F2
        self.assertEqual(json.loads(record.read_text()),
                         [str(self.repo), 'bin/ssh_picker.py', '--client-pid', str(pid)])


if __name__ == '__main__':
    unittest.main()
