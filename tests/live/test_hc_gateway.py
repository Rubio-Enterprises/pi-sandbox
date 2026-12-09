"""The gateway against a real herdr-core and real nono: a private core in the fixture HOME."""

import ctypes
import errno
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from pi_sandbox.gateway import LABEL
from tests.support import HOST_PATH, REPO, executable

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(sys.platform != 'darwin', reason='the gateway is macOS only'),
]
HC = shutil.which('hc', path=HOST_PATH)
PYTHON = str(Path(sys.executable).resolve())
LAUNCH = [sys.executable, '-c', 'from pi_sandbox.cli import main; raise SystemExit(main())']
# The probe and its Python, which live outside the fixture's grants
READ = '--add-dirs-ro=' + ':'.join(dict.fromkeys([sys.prefix, sys.base_prefix]))


def wait_for(check, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.2)
    raise AssertionError(f'timed out after {seconds}s')


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def sandboxed(pid):
    library = ctypes.CDLL('/usr/lib/system/libsystem_sandbox.dylib')
    library.sandbox_check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    return library.sandbox_check(pid, None, 0) == 1


@pytest.fixture
def core(live):
    if HC is None:
        pytest.skip('hc is absent')
    runtime = tempfile.mkdtemp(prefix='hcr.', dir='/tmp')  # short, for the socket path
    env = live.env | {'XDG_RUNTIME_DIR': runtime, 'PATH': f'{live.bins}:{HOST_PATH}'}

    def hc(*args, check=True):
        result = subprocess.run(
            [HC, *args], env=env, cwd=live.repo, capture_output=True, text=True, timeout=60
        )
        assert not check or result.returncode == 0, result.stderr
        return json.loads(result.stdout) if '--json' in args else result

    probe = live.repo / '.hc-probe'
    probe.mkdir()
    shutil.copyfile(REPO / 'tests/live/hc_probe.py', live.bins / 'hc_probe.py')
    executable(
        live.bins / 'pi',
        '#!/bin/sh\nexec '
        + shlex.join([PYTHON, str(live.bins / 'hc_probe.py'), 'session', str(live.repo)])
        + '\n',
    )
    hc('ls', '--json')  # starts the core
    try:
        yield hc, probe, f'{runtime}/herdr-core/default.sock'
    finally:
        hc('server', 'stop', '--json', check=False)
        shutil.rmtree(runtime, ignore_errors=True)


@pytest.mark.parametrize('ending', ['hc kill', 'SIGTERM to the launcher', 'SIGKILL to the launch'])
def test_helpers_are_sandboxed_nested_terminals_that_end_with_the_session(live, core, ending):
    hc, probe, socket_path = core
    other = hc('run', '--bg', '--json', '--name', 'other', '--', 'sleep', '600')['address']
    session = hc(
        'run',
        '--bg',
        '--json',
        '--name',
        'session',
        '--',
        *LAUNCH,
        f'--workdir={live.repo}',
        READ,
        f'--add-dirs-ro={live.bins}',
    )['address']
    config = {'other': other, 'session': session, 'core': socket_path}
    (probe / 'config.json').write_text(json.dumps(config))
    try:
        for role in ('session', 'helper', 'nested'):
            wait_for((probe / f'{role}.json').is_file)
    except AssertionError:
        terminals = hc('ls', '--all', '--json')['terminals']
        raise AssertionError(
            '\n'.join(hc('read', t['address']).stdout for t in terminals)
        ) from None
    reports = {
        role: json.loads((probe / f'{role}.json').read_text())
        for role in ('session', 'helper', 'nested')
    }
    helper, nested = (hc('get', name, '--json') for name in ('probe-helper', 'probe-nested'))
    assert helper['parent'] == session and nested['parent'] == helper['address']
    assert helper['labels'][LABEL] == nested['labels'][LABEL]
    assert helper['labels'][LABEL].startswith('launch.')
    assert (reports['helper']['terminal'], reports['nested']['terminal']) == (
        helper['address'],
        nested['address'],
    )
    for role, report in reports.items():
        assert not report['token'], role
        assert report['env']['NONO_CAP_FILE'], role
        assert report['env']['HC_SOCKET'] == report['env']['HC_TERMINAL_SOCKET'], role
        assert report['env']['HC_SOCKET'].endswith('/hc.sock'), role
        assert (report['home_write'], report['folder_write']) == (errno.EPERM, 0), role
        assert sandboxed(report['pid']), role
        listed = subprocess.run(
            ['ps', '-E', '-o', 'command=', '-p', str(report['pid'])], capture_output=True, text=True
        )
        assert 'OSC7577_TOKEN' not in listed.stdout and 'NONO_CAP_FILE' in listed.stdout, role
        if role != 'nested':
            escapes = report['escapes']
            assert escapes.pop('core') == {'errno': errno.EPERM}, role
            refused = {name: reply.get('error', reply) for name, reply in escapes.items()}
            assert all('data' in e for e in refused.values()), (role, refused)
    assert not list(live.paths.home.glob('escaped-*'))
    assert hc('get', other, '--json')['state'] == 'live'
    pids = [reports['helper']['pid'], reports['nested']['pid']]
    launcher = hc('get', session, '--json')['pid']
    if ending == 'hc kill':
        hc('kill', session, '--json')
    elif ending == 'SIGTERM to the launcher':
        os.kill(launcher, signal.SIGTERM)
    else:
        # As `hc kill` ends, when the launcher's cleanup takes longer than its grace period
        os.killpg(os.getpgid(launcher), signal.SIGKILL)
    wait_for(lambda: all(gone(pid) for pid in pids), seconds=20)
    wait_for(lambda: hc('get', session, '--json')['state'] == 'finished')
    states = {t['name']: t['state'] for t in hc('ls', '--all', '--json')['terminals']}
    assert states['other'] == 'live'
    launch = live.paths.launch_state / helper['labels'][LABEL]
    roots = [
        Path(reports['session']['env']['HC_SOCKET']).parent,
        Path(reports['session']['env']['AGENT_BROWSER_SOCKET_DIR']),
    ]
    if ending == 'SIGTERM to the launcher':
        assert 'probe-helper' not in states and 'probe-nested' not in states
        assert not any(live.paths.launch_state.glob('launch.*'))
        return
    # herdr-core ends a helper with its parent; a killed launcher leaves its folders and helpers
    assert {states.get(name, 'finished') for name in ('probe-helper', 'probe-nested')} == {
        'finished'
    }
    if ending == 'SIGKILL to the launch':
        assert [folder.exists() for folder in (launch, *roots)] == [True] * 3
    next_launch_removes_what_the_killed_one_left(live, hc, launch, roots, ending)


def next_launch_removes_what_the_killed_one_left(live, hc, launch, roots, ending):
    """A launch in a kept terminal runs, and first removes what the killed launch left."""
    executable(live.bins / 'pi', '#!/bin/sh\nexit 0\n')
    hc(
        'run',
        '--bg',
        '--json',
        '--keep',
        '--name',
        'next',
        '--',
        *LAUNCH,
        f'--workdir={live.repo}',
        READ,
        f'--add-dirs-ro={live.bins}',
    )
    assert hc('get', 'next', '--json')['keep']
    wait_for(lambda: hc('get', 'next', '--json')['state'] == 'finished')
    output = hc('read', 'next').stdout
    assert hc('get', 'next', '--json')['exit_code'] == 0, output
    if ending == 'SIGKILL to the launch':
        assert f'removed what a killed launch left behind: {launch.name}' in output
    assert not any(folder.exists() for folder in (launch, *roots))
    names = {t['name'] for t in hc('ls', '--all', '--json')['terminals']}
    assert not names & {'probe-helper', 'probe-nested'}
    assert not any(live.paths.launch_state.glob('launch.*'))
