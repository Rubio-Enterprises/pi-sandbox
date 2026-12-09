import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from pi_sandbox.gateway import LABEL, Gate, Server, write_helper
from tests.support import executable, fake_core

LAUNCH = 'launch.abcdefgh'
HELPER = '/launch/hc-helper'


@pytest.fixture
def gate(tmp_path):
    work = tmp_path / 'work'
    work.mkdir()
    with fake_core() as (path, requests, core):
        session = core.add('session')
        other = core.add('other')
        folder = Path(tempfile.mkdtemp(prefix='gw.', dir='/tmp'))
        server = Server(
            folder / 'hc.sock', Gate(path, session, LAUNCH, HELPER, [str(work)], str(work))
        )
        try:
            yield SimpleNamespace(
                path=str(folder / 'hc.sock'),
                core=core,
                requests=requests,
                work=work,
                real=os.path.realpath(work),
                session=session,
                other=other,
                server=server,
                tmp=tmp_path,
            )
        finally:
            server.shutdown()
            server.server_close()
            shutil.rmtree(folder)


def send(path, line):
    with socket.socket(socket.AF_UNIX) as stream:
        stream.connect(path)
        stream.sendall(line + b'\n')
        return stream.makefile('rb').readline()


def rpc(path, method, params=None):
    request = {'jsonrpc': '2.0', 'id': 7, 'method': method, 'params': params or {}}
    return json.loads(send(path, json.dumps(request).encode()))


def kind(reply):
    return reply['error']['data']['kind']


def forwarded(g, method):
    return [r['params'] for r in g.requests if r['method'] == method]


def helper(g, **params):
    reply = rpc(g.path, 'terminal.run', {'argv': ['pi'], 'cwd': str(g.work), **params})
    return reply['result']['terminal']['address']


def test_a_helper_runs_wrapped_nested_and_ending_with_its_parent(gate):
    g = gate
    reply = rpc(
        g.path,
        'terminal.run',
        {
            'argv': ['pi', '-p', 'task'],
            'cwd': str(g.work),
            'name': 'pi-subagent-abc',
            'rm': True,
            'no_notify': True,
            'env': {'DYLD_INSERT_LIBRARIES': '/x.dylib', 'PATH': '/evil'},
            'labels': {
                'pi-subagent.handle': 'abc',
                'pi-sandbox.launch': 'forged',
                'herdr.space': 'elsewhere',
                'herdr.tab': 'x',
            },
            'outlive_parent': True,
            'no_parent': True,
            'caller': g.other,
        },
    )
    assert reply['jsonrpc'] == '2.0' and reply['id'] == 7
    assert reply['result']['terminal']['address'] == 't3'
    assert forwarded(g, 'terminal.run') == [
        {
            'argv': [HELPER, 'pi', '-p', 'task'],
            'cwd': g.real,
            'name': 'pi-subagent-abc',
            'rm': True,
            'no_notify': True,
            'parent': g.session,
            'caller': g.session,
            'labels': {'pi-subagent.handle': 'abc', LABEL: LAUNCH},
            'outlive_parent': False,
        }
    ]


def test_a_line_or_no_program_runs_inside_the_helper_too(gate):
    rpc(gate.path, 'terminal.run', {'line': 'touch ~/x', 'cwd': str(gate.work)})
    rpc(gate.path, 'terminal.run', {})
    runs = forwarded(gate, 'terminal.run')
    assert runs[0]['argv'] == [HELPER, '/bin/sh', '-c', 'touch ~/x']
    assert runs[1]['argv'] == [HELPER, os.environ.get('SHELL') or '/bin/sh', '-l']
    assert runs[1]['cwd'] == gate.real


def test_helpers_nest_under_helpers(gate):
    first = helper(gate, name='first')
    helper(gate, parent='first', caller=first)
    helper(gate, parent=gate.session)
    assert [(r['parent'], r['caller']) for r in forwarded(gate, 'terminal.run')] == [
        (gate.session, gate.session),
        (first, first),
        (gate.session, gate.session),
    ]


def outside_by_symlink(g):
    (g.tmp / 'outside').mkdir()
    (g.work / 'link').symlink_to(g.tmp / 'outside')
    return {'cwd': str(g.work / 'link')}


@pytest.mark.parametrize(
    'params,error',
    [
        (lambda g: {'keep': True}, 'refused'),
        (lambda g: {'on': 'box'}, 'refused'),
        (lambda g: {'cwd': str(Path.home())}, 'refused'),
        (lambda g: {'cwd': str(g.tmp)}, 'refused'),
        (outside_by_symlink, 'refused'),
        (lambda g: {'parent': g.other}, 'not_found'),
        (lambda g: {'parent': 'other'}, 'not_found'),
        (lambda g: {'parent': 'box/t1'}, 'not_found'),
        (lambda g: {'parent': 'gone'}, 'not_found'),
        (lambda g: {'argv': ['pi', 7]}, 'invalid_params'),
        (lambda g: {'argv': 'pi'}, 'invalid_params'),
        (lambda g: {'cwd': 7}, 'invalid_params'),
    ],
)
def test_a_run_outside_the_launch_is_refused(gate, params, error):
    reply = rpc(gate.path, 'terminal.run', {'argv': ['pi'], 'cwd': str(gate.work), **params(gate)})
    assert kind(reply) == error, reply
    assert not forwarded(gate, 'terminal.run')


def test_the_list_holds_only_this_launch_s_helpers(gate):
    mine = helper(gate)
    gate.core.add('theirs', {LABEL: 'launch.other'})
    reply = rpc(gate.path, 'terminal.list', {'all': 1, 'labels': {LABEL: 'launch.other', 'k': 'v'}})
    assert forwarded(gate, 'terminal.list') == [{'all': True, 'labels': {LABEL: LAUNCH, 'k': 'v'}}]
    assert reply['result']['terminals'] == []
    reply = rpc(gate.path, 'terminal.list', {})
    assert [t['address'] for t in reply['result']['terminals']] == [mine]


def test_only_its_own_terminals_can_be_read_or_driven(gate):
    mine = helper(gate, name='mine')
    assert rpc(gate.path, 'terminal.read', {'terminal': gate.session, 'lines': 9})['result']
    assert rpc(gate.path, 'terminal.get', {'terminal': 'session'})['result']['address'] == 't1'
    assert rpc(gate.path, 'terminal.send', {'terminal': 'mine', 'text': 'hi'})['result']
    assert rpc(gate.path, 'terminal.wait', {'children': 'all', 'caller': mine})['result']
    assert rpc(gate.path, 'terminal.interrupt', {'terminal': mine})['result']
    for method in ('terminal.kill', 'terminal.send', 'terminal.keys', 'terminal.rm'):
        assert kind(rpc(gate.path, method, {'terminal': gate.session})) == 'not_found'
    for method in ('terminal.get', 'terminal.read', 'terminal.wait', 'terminal.kill'):
        assert kind(rpc(gate.path, method, {'terminal': gate.other})) == 'not_found'
        assert kind(rpc(gate.path, method, {'terminal': 'box/t1'})) == 'not_found'
    assert rpc(gate.path, 'terminal.kill', {'terminal': 'mine', 'caller': gate.other})['result']
    driven = [(r['method'], r['params']) for r in gate.requests if r['method'] != 'terminal.get']
    assert driven[1:] == [
        ('terminal.read', {'terminal': 't1', 'lines': 9, 'caller': 't1'}),
        ('terminal.send', {'terminal': mine, 'text': 'hi', 'caller': 't1'}),
        ('terminal.wait', {'children': 'all', 'caller': mine}),
        ('terminal.interrupt', {'terminal': mine}),
        ('terminal.kill', {'terminal': mine, 'caller': 't1'}),
    ]


@pytest.mark.parametrize(
    'method',
    [
        'hello',
        'server.stop',
        'server.restart',
        'machine.exec',
        'machine.add',
        'file.write',
        'terminal.keep',
        'terminal.label',
        'terminal.attach',
        'terminal.put',
        'templates.list',
        'doc.set',
        None,
    ],
)
def test_every_other_method_is_refused(gate, method):
    reply = rpc(gate.path, method, {'terminal': gate.session, 'framed': True})
    assert kind(reply) == 'refused'
    assert 'not available inside the sandbox' in reply['error']['message']
    assert gate.requests == []


def test_bad_requests_leave_it_serving(gate):
    assert kind(json.loads(send(gate.path, b'not json'))) == 'unavailable'
    assert kind(json.loads(send(gate.path, b'[]'))) == 'invalid_request'
    bad = {'jsonrpc': '2.0', 'id': 1, 'method': 'terminal.run', 'params': []}
    assert kind(json.loads(send(gate.path, json.dumps(bad).encode()))) == 'invalid_params'
    # A line over 1 MiB ends its connection, which can stop the write itself
    try:
        assert send(gate.path, b'x' * (2 << 20)) == b''
    except BrokenPipeError, ConnectionResetError:
        pass
    assert rpc(gate.path, 'terminal.list')['result'] == {'terminals': []}


def test_the_socket_is_private(gate):
    assert os.stat(gate.path).st_mode & 0o777 == 0o600


def test_closing_ends_and_removes_every_helper_and_refuses_what_follows(gate):
    first = helper(gate)
    helper(gate, parent=first)
    gate.core.terminals[helper(gate)]['state'] = 'finished'
    theirs = gate.core.add('theirs', {LABEL: 'launch.other'})
    request = json.dumps({'id': 1, 'method': 'terminal.list'}).encode() + b'\n'
    with socket.socket(socket.AF_UNIX) as stream:
        stream.connect(gate.path)
        replies = stream.makefile('rb')
        stream.sendall(request)
        assert 'result' in json.loads(replies.readline())
        gate.server.close()
        assert sorted(gate.core.terminals) == sorted([gate.session, gate.other, theirs])
        assert len(forwarded(gate, 'terminal.kill')) == 2
        stream.sendall(request)
        assert kind(json.loads(replies.readline())) == 'unavailable'
    with pytest.raises(OSError):
        rpc(gate.path, 'terminal.list')


def test_the_helper_program_takes_nothing_from_herdr_core_but_its_terminal(tmp_path):
    nono = executable(
        tmp_path / 'nono',
        f'#!{sys.executable}\nimport json, os, sys\n'
        "print(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ), 'cwd': os.getcwd()}))\n",
    )
    launch_env = {
        'HOME': '/fixture home',
        'PATH': '/launch/bin:/usr/bin:/bin',
        'LANG': 'C',
        'PWD': '/launch pwd',
        'TERM': 'launch-term',
        'GH_TOKEN': 'secret',
        'OSC7577_TOKEN': 'launch-key',
    }
    path = write_helper(tmp_path, launch_env, str(nono))
    assert os.stat(path).st_mode & 0o777 == 0o755
    terminal_env = {
        'PATH': '/usr/bin:/bin',
        'HC_TERMINAL_ID': 't9',
        'HC_TERMINAL_SOCKET': '/core.sock',
        'HC_SCOPE': 'scope',
        'OSC7577_TOKEN': 'terminal-key',
        'NONO_PROFILE': 'permissive',
        'TERM': 'xterm-ghostty',
        'HOME': '/elsewhere',
    }
    result = subprocess.run(
        [path, '/bin/echo', 'two words'],
        env=terminal_env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    seen = json.loads(result.stdout)
    assert seen['argv'] == [
        'wrap',
        '--profile',
        str(tmp_path / 'profile.json'),
        '--',
        '/bin/echo',
        'two words',
    ]
    # Python adds LC_CTYPE under a C locale, and macOS __CF_USER_TEXT_ENCODING
    env = {k: v for k, v in seen['env'].items() if k != 'LC_CTYPE' and not k.startswith('__CF')}
    assert env == {
        'HOME': '/fixture home',
        'PATH': '/launch/bin:/usr/bin:/bin',
        'LANG': 'C',
        'HC_TERMINAL_ID': 't9',
        'TERM': 'xterm-ghostty',
    }
    assert seen['cwd'] == os.path.realpath(tmp_path)
