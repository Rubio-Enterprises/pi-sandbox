import json
import sys
from pathlib import Path

import pytest

from pi_sandbox.gateway import LABEL
from tests.support import executable, fake_core

# A Pi that starts one helper through whatever HC_SOCKET names, and keeps what it saw
PI = """
import json, os, socket
from pathlib import Path

def rpc(method, params):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.connect(os.environ['HC_SOCKET'])
        stream.sendall(json.dumps({'id': 3, 'method': method, 'params': params}).encode() + b'\\n')
        return json.loads(stream.makefile('rb').readline())

launch = Path(os.environ['GIT_CONFIG_GLOBAL']).parent
Path(os.environ['TEST_OUT'], 'gateway.json').write_text(json.dumps({
    'run': rpc('terminal.run', {'argv': ['pi'], 'cwd': os.getcwd(), 'name': 'helper'}),
    'hello': rpc('hello', {}),
    'helper': (launch / 'hc-helper').read_text(),
}))
"""


def reply(keep):
    return {'result': {'address': 't7', 'keep': keep}}


@pytest.mark.parametrize('os_name', ['macos', 'linux'])
def test_a_kept_terminal_refuses_before_anything_is_made(fixture, os_name):
    with fake_core(reply(True)) as (core, _, _):
        result = fixture.run(os_name, extra={'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': 't7'})
    assert result.returncode == 2
    assert 'refusing to run in kept herdr-core terminal t7' in result.stderr
    assert not (fixture.out / 'capture.json').exists()
    assert not fixture.paths.launch_state.exists() or not any(fixture.paths.launch_state.iterdir())


def test_a_terminal_that_is_not_kept_launches_without_the_resume_key(fixture):
    with fake_core(reply(False)) as (core, requests, _):
        result = fixture.run(
            'linux',
            extra={'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': 't7', 'OSC7577_TOKEN': 'key'},
        )
    assert result.returncode == 0, result.stderr
    assert [r['method'] for r in requests] == ['terminal.get']
    assert 'OSC7577_TOKEN' not in fixture.capture()['env']


def test_on_macos_its_helpers_are_terminals_started_through_its_gateway(fixture):
    executable(fixture.bins / 'pi', f'#!{sys.executable}\n{PI}')
    with fake_core() as (core, requests, terminals):
        session = terminals.add('session')
        result = fixture.run(
            extra={
                'HC_TERMINAL_SOCKET': core,
                'HC_TERMINAL_ID': session,
                'HC_SOCKET': core,
                'OSC7577_TOKEN': 'key',
            }
        )
        assert result.returncode == 0, result.stderr
        assert list(terminals.terminals) == [session]
    env, notice = fixture.capture()['env'], fixture.capture()['notice']
    gate = str(Path(env['TMUX_TMPDIR']) / 'hc.sock')
    assert env['HC_SOCKET'] == env['HC_TERMINAL_SOCKET'] == env['PI_SANDBOX_HC_GATEWAY'] == gate
    assert env['HC_TERMINAL_ID'] == session and 'OSC7577_TOKEN' not in env
    assert 'starts workers as herdr-core terminals nested' in notice
    assert not Path(env['TMUX_TMPDIR']).exists()
    seen = json.loads((fixture.out / 'gateway.json').read_text())
    assert seen['hello']['error']['data']['kind'] == 'refused'
    helper = seen['run']['result']['terminal']['address']
    run = next(r['params'] for r in requests if r['method'] == 'terminal.run')
    launch = Path(env['GIT_CONFIG_GLOBAL']).parent
    assert run['argv'] == [str(launch / 'hc-helper'), 'pi']
    assert (run['parent'], run['labels'], run['outlive_parent']) == (
        session,
        {LABEL: launch.name},
        False,
    )
    assert run['cwd'] == str(fixture.repo.resolve())
    assert [(r['method'], r['params'].get('terminal')) for r in requests[-3:]] == [
        ('terminal.list', None),
        ('terminal.kill', helper),
        ('terminal.rm', helper),
    ]
    assert '/usr/bin/env -i' in seen['helper']
    assert f'wrap --profile {launch / "profile.json"} --' in seen['helper']
    assert 'OSC7577_TOKEN' not in seen['helper'] and '_fixture' not in seen['helper']


@pytest.mark.parametrize('os_name,known', [('linux', True), ('macos', False)])
def test_elsewhere_its_helpers_stay_on_its_private_tmux(fixture, os_name, known):
    answer = reply(False) if known else {'error': {'code': -32000, 'message': 'no terminal'}}
    with fake_core(answer) as (core, requests, _):
        result = fixture.run(os_name, extra={'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': 't7'})
    assert result.returncode == 0, result.stderr
    assert [r['method'] for r in requests] == ['terminal.get']
    capture = fixture.capture()
    assert not {'HC_SOCKET', 'HC_TERMINAL_SOCKET', 'HC_TERMINAL_ID'} & capture['env'].keys()
    assert "starts workers in this launch's private tmux server" in capture['notice']
