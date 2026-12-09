import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pi_sandbox.gateway import LABEL
from tests.support import executable, fake_core, file

# A Pi that starts one helper through the gateway when there is one, then waits to be killed
PI = """
import json, os, socket, time
from pathlib import Path

if os.environ.get('PI_SANDBOX_HC_GATEWAY'):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.connect(os.environ['HC_SOCKET'])
        request = {'id': 1, 'method': 'terminal.run', 'params': {'argv': ['pi'], 'name': 'helper'}}
        stream.sendall(json.dumps(request).encode() + b'\\n')
        stream.makefile('rb').readline()
Path(os.environ['TEST_OUT'], 'held').write_text(json.dumps(dict(os.environ)))
time.sleep(120)
"""


def killed(fixture, os_name, extra):
    """Start a launch, wait until its Pi runs, and kill its process group outright."""
    held = fixture.out / 'held'
    process = subprocess.Popen(
        fixture.command(os_name),
        env=fixture.env | {'TEST_OS': os_name, 'TEST_SOCKETS': '1'} | extra,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 15
        while not held.exists():
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline, 'Pi never started'
            time.sleep(0.02)
        time.sleep(0.1)
        env = json.loads(held.read_text())
    finally:
        os.killpg(process.pid, signal.SIGKILL)
        process.wait()
    launch = Path(env['GIT_CONFIG_GLOBAL']).parent
    return launch, [launch, Path(env['TMUX_TMPDIR']), Path(env['AGENT_BROWSER_SOCKET_DIR'])]


@pytest.mark.parametrize('os_name', ['macos', 'linux'])
def test_the_next_launch_removes_what_a_killed_one_left(fixture, os_name):
    executable(fixture.bins / 'pi', f'#!{sys.executable}\n{PI}')
    older = file(fixture.paths.launch_state / 'launch.Older123' / 'profile.json').parent
    with fake_core() as (core, requests, terminals):
        session = terminals.add('session')
        extra = {'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': session, 'HC_SOCKET': core}
        launch, folders = killed(fixture, os_name, extra)
        assert all(folder.exists() for folder in folders)
        assert sorted(p.name for p in launch.iterdir() if p.name.startswith('owner.')) == [
            'owner.json',
            'owner.lock',
        ]
        helpers = [a for a, t in terminals.terminals.items() if t['labels'].get(LABEL)]
        assert len(helpers) == (1 if os_name == 'macos' else 0)
        # herdr-core ends each helper with its parent, the session's terminal
        for address in [session, *helpers]:
            terminals.terminals[address]['state'] = 'finished'
        executable(fixture.bins / 'pi', '#!/bin/sh\nexit 0\n')
        before = len(requests)
        result = fixture.run(os_name, extra=extra)
        assert result.returncode == 0, result.stderr
        assert f'removed what a killed launch left behind: {launch.name}' in result.stderr
        assert not any(folder.exists() for folder in folders)
        assert list(terminals.terminals) == [session]
        removed = [
            r['params']['terminal'] for r in requests[before:] if r['method'] == 'terminal.rm'
        ]
        assert removed == helpers
    assert older.exists()
    assert [p.name for p in fixture.paths.launch_state.iterdir()] == ['launch.Older123']


def test_a_launch_records_its_roots_and_core_while_it_runs(fixture):
    executable(fixture.bins / 'pi', f'#!{sys.executable}\n{PI}')
    with fake_core() as (core, _, terminals):
        session = terminals.add('session')
        extra = {'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': session, 'HC_SOCKET': core}
        launch, folders = killed(fixture, 'macos', extra)
    owner = json.loads((launch / 'owner.json').read_text())
    assert owner == {
        'group': owner['group'],
        'roots': [str(folders[2]), str(folders[1])],
        'core': core,
    }
    assert owner['group'] > 1
