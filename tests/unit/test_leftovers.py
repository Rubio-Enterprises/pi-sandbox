import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from pi_sandbox import leftovers
from pi_sandbox.gateway import LABEL
from pi_sandbox.paths import temporary_dir
from tests.support import fake_core

SLEEP = [sys.executable, '-c', 'import time; time.sleep(60)']


class Launch:
    """A launch as the launcher leaves it: its launch directory, marked, and its /tmp roots."""

    def __init__(self, tmp_path, core=None):
        self.state, self.tmp = tmp_path / 'state', tmp_path / 'tmp'
        self.dir = temporary_dir(self.state, 'launch.')
        self.fd = leftovers.own(self.dir)
        self.roots = [temporary_dir(self.tmp, 'sab.'), temporary_dir(self.tmp, 'pst.')]
        leftovers.record(self.dir, self.roots, core)
        (self.dir / 'bin').mkdir()
        (self.roots[1] / 'hc.sock').write_text('')

    def end(self, **owner):
        """The launcher is gone: its lock is free."""
        os.close(self.fd)
        if owner:
            value = json.loads((self.dir / leftovers.OWNER).read_text())
            (self.dir / leftovers.OWNER).write_text(json.dumps(value | owner))
        return self

    def sweep(self):
        leftovers.sweep(self.state, self.tmp)

    def left(self):
        return [path.exists() for path in (self.dir, *self.roots)]


@pytest.fixture
def child():
    started = []

    def start(env=None):
        process = subprocess.Popen(SLEEP, env=env, start_new_session=True)
        started.append(process)
        return process

    yield start
    for process in started:
        process.kill()
        process.wait()


def test_an_ended_launch_that_nothing_uses_is_removed(tmp_path, capsys):
    launch = Launch(tmp_path).end()
    launch.sweep()
    assert launch.left() == [False, False, False]
    assert f'removed what a killed launch left behind: {launch.dir.name}' in capsys.readouterr().err


def test_a_running_launch_stays(tmp_path):
    launch = Launch(tmp_path)
    try:
        launch.sweep()
        assert launch.left() == [True, True, True]
    finally:
        os.close(launch.fd)


def test_a_launch_without_the_mark_stays(tmp_path):
    # An older pi-sandbox made it, or a launch is still making it
    launch = Launch(tmp_path).end()
    (launch.dir / leftovers.LOCK).unlink()
    launch.sweep()
    assert launch.left() == [True, True, True]


def test_only_launch_directories_are_looked_at(tmp_path):
    launch = Launch(tmp_path).end()
    preview = launch.state / 'launch.preview'
    launch.dir.rename(preview)
    launch.sweep()
    assert preview.exists()


def test_a_launch_whose_process_group_runs_stays(tmp_path, child):
    process = child()
    launch = Launch(tmp_path).end(group=process.pid)
    launch.sweep()
    assert launch.left() == [True, True, True]
    process.kill()
    process.wait()
    launch.sweep()
    assert launch.left() == [False, False, False]


@pytest.mark.parametrize('which', [0, 1, 2])
def test_a_launch_a_process_still_names_stays(tmp_path, child, capsys, which):
    launch = Launch(tmp_path).end()
    process = child({**os.environ, 'NAMED': str([launch.dir, *launch.roots][which] / 'x')})
    launch.sweep()
    assert launch.left() == [True, True, True]
    assert f'process {process.pid} still uses it' in capsys.readouterr().err


def test_a_name_that_only_starts_with_the_folder_s_does_not_count(tmp_path, child):
    launch = Launch(tmp_path).end()
    child({**os.environ, 'NAMED': str(launch.roots[1]) + 'X'})
    launch.sweep()
    assert launch.left() == [False, False, False]


def test_roots_outside_the_tmp_folder_or_not_its_own_stay(tmp_path):
    launch = Launch(tmp_path)
    other = temporary_dir(tmp_path / 'elsewhere', 'pst.')
    odd = temporary_dir(launch.tmp, 'other.')
    launch.end(roots=[str(other), str(odd), str(launch.tmp)])
    launch.sweep()
    assert (other.exists(), odd.exists(), launch.tmp.exists()) == (True, True, True)
    assert not launch.dir.exists()


def test_finished_helper_terminals_go_with_the_folders(tmp_path):
    with fake_core() as (path, requests, core):
        launch = Launch(tmp_path, path).end()
        mine = core.add(
            'helper',
            {LABEL: launch.dir.name},
        )
        theirs = core.add('other', {LABEL: 'launch.Other123'})
        for address in (mine, theirs):
            core.terminals[address]['state'] = 'finished'
        launch.sweep()
        assert list(core.terminals) == [theirs]
        assert [r['method'] for r in requests] == ['terminal.list', 'terminal.rm']
        assert requests[0]['params'] == {'all': True, 'labels': {LABEL: launch.dir.name}}
    assert launch.left() == [False, False, False]


def test_a_live_helper_keeps_everything(tmp_path, capsys):
    with fake_core() as (path, requests, core):
        launch = Launch(tmp_path, path).end()
        live = core.add('helper', {LABEL: launch.dir.name})
        launch.sweep()
        assert list(core.terminals) == [live]
        assert [r['method'] for r in requests] == ['terminal.list']
    assert launch.left() == [True, True, True]
    assert f'helper {live} is still live' in capsys.readouterr().err


def test_with_its_core_gone_the_folders_go(tmp_path):
    # Short, so the socket path fits macOS's limit too
    launch = Launch(tmp_path, f'/tmp/pi-sandbox-gone-{os.getpid()}/s').end()
    launch.sweep()
    assert launch.left() == [False, False, False]


def test_a_core_that_will_not_list_keeps_everything(tmp_path, capsys):
    error = {'error': {'code': -32000, 'message': 'busy'}}
    with fake_core(error) as (path, _, _):
        launch = Launch(tmp_path, path).end()
        launch.sweep()
    assert launch.left() == [True, True, True]
    assert 'cannot remove what a killed launch left' in capsys.readouterr().err


def test_an_unreadable_owner_file_still_removes_the_launch_directory(tmp_path):
    launch = Launch(tmp_path).end()
    (launch.dir / leftovers.OWNER).write_text('{')
    launch.sweep()
    assert launch.left() == [False, True, True]


def test_a_missing_state_folder_is_nothing_to_do(tmp_path):
    leftovers.sweep(tmp_path / 'absent', tmp_path)


def test_the_lock_is_taken_before_it_appears(tmp_path):
    state = tmp_path / 'state'
    launch = temporary_dir(state, 'launch.')
    fd = leftovers.own(launch)
    try:
        assert leftovers.claim(launch, Path('/tmp')) is None
        assert sorted(p.name for p in launch.iterdir()) == [leftovers.OWNER, leftovers.LOCK]
    finally:
        os.close(fd)
